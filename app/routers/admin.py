import json
import re
from datetime import date, datetime, timezone

import psycopg
from fastapi import APIRouter, File, Request, UploadFile
from fastapi.responses import JSONResponse, HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from app.config import TEMPLATES_DIR, ZOHO_CLIENT_ID, ZOHO_CLIENT_SECRET, ZOHO_REFRESH_TOKEN, get_entity_country
from app.deps import get_current_user
from app.services.db import get_db
from app.services.bank_files import BANK_NAMES_BY_COUNTRY, NP_BANKS, bank_name_to_code, np_bank_lookup
from app.services import bank_details_upload, nepal_employee_upload
from app.services.consultant_master_import import (
    fetch_missing_fav_code_rows, set_fav_code_for_consultant,
    upsert_consultant_master, _parse_date,
)

router = APIRouter()
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))


@router.get("/api/admin/status")
async def admin_status(request: Request):
    configured = bool(ZOHO_CLIENT_ID and ZOHO_CLIENT_SECRET and ZOHO_REFRESH_TOKEN)
    return JSONResponse({"configured": configured})


@router.get("/settings")
async def settings_page(request: Request):
    """Settings: a page in the app shell (was a modal, /admin/panel)."""
    user = get_current_user(request)
    db = get_db()
    users_list = []
    if db and user.get("role") == "admin":
        resp = db.from_("users").select("*").order("created_at", desc=True).execute()
        users_list = [{k: u.get(k) for k in ("id", "email", "name", "role", "status", "created_at", "last_login",
                                              "country_scope")}
                      for u in resp.data or [] if u.get("status") != "deleted"]
    ctx = {"user": user, "users": users_list, "section": "settings",
           "zoho_configured": bool(ZOHO_CLIENT_ID and ZOHO_CLIENT_SECRET and ZOHO_REFRESH_TOKEN)}
    name = "settings/index.html" if request.headers.get("HX-Request") else "settings/page.html"
    return templates.TemplateResponse(request, name, ctx)


@router.get("/admin/panel")
async def admin_panel(request: Request):
    """Old Settings modal URL: the page replaced it."""
    get_current_user(request)
    if request.headers.get("HX-Request"):
        return HTMLResponse("", headers={"HX-Redirect": "/settings"})
    return RedirectResponse("/settings", status_code=303)


# ─── Client document profiles (per-client required-document matrix) ──────────

_PROFILE_BOOLS = [
    "work_order_required", "timesheet_required", "payroll_report_required",
    "po_required", "hiring_note_required", "letter_to_hire_required",
    "wcn_required", "approved_costing_required", "payment_blocked_without_docs",
]


_client_type_column_ready = False


def _ensure_client_type_column() -> None:
    """Idempotently add client_document_profiles.client_type (see
    db/add_client_type_to_client_document_profiles.sql) — same self-provisioning
    pattern as bank_files.next_rcgen_run_number's app_counters table, so the
    APC/CC setting works on first deploy without a manual migration."""
    global _client_type_column_ready
    if _client_type_column_ready:
        return
    from app.config import DATABASE_URL
    if not DATABASE_URL:
        return
    try:
        with psycopg.connect(DATABASE_URL, autocommit=True) as conn:
            conn.prepare_threshold = None   # PgBouncer transaction-pool safe
            conn.execute(
                "ALTER TABLE client_document_profiles ADD COLUMN IF NOT EXISTS client_type varchar(3) "
                "CHECK (client_type IS NULL OR client_type IN ('APC', 'CC'))")
        _client_type_column_ready = True
    except Exception:
        pass


def _profile_form_to_dict(form) -> dict:
    """Map the add/edit form into a client_document_profiles row. Checkboxes are
    present ('on') only when ticked; absent → false. client_type: APC / CC, or
    blank (= not set; the accrual falls back to HexaFlow's value)."""
    ctype = (form.get("client_type") or "").strip().upper()
    d = {
        "client_type":        ctype if ctype in ("APC", "CC") else None,
        "client_name_csi":    (form.get("client_name_csi") or "").strip(),
        "client_name_zoho":   (form.get("client_name_zoho") or "").strip() or None,
        "entity":             (form.get("entity") or "HSSB").strip() or "HSSB",
        "invoicing_from":     (form.get("invoicing_from") or "").strip() or None,
        "invoicing_currency": (form.get("invoicing_currency") or "").strip() or None,
    }
    for b in _PROFILE_BOOLS:
        d[b] = form.get(b) is not None
    return d


@router.get("/admin/client-profiles")
async def client_profiles(request: Request):
    # Open to every signed-in user (not admin-only): finance staff maintain
    # client document rules and the APC/CC type. get_current_user still
    # rejects anyone not logged in.
    user = get_current_user(request)
    db = get_db()
    profiles = []
    _ensure_client_type_column()
    if db:
        resp = db.from_("client_document_profiles").select("*").order(
            "client_name_csi").order("invoicing_currency").execute()
        # Active profiles only (the shim can't express "effective_to IS NULL").
        profiles = [p for p in (resp.data or []) if p.get("effective_to") is None]
    return templates.TemplateResponse(request, "admin/client_profiles.html",
                                      {"user": user, "section": "client_profiles", "profiles": profiles})


@router.post("/admin/client-profiles/new")
async def client_profiles_new(request: Request):
    user = get_current_user(request)   # any signed-in user
    db = get_db()
    _ensure_client_type_column()
    if db:
        row = _profile_form_to_dict(await request.form())
        if row["client_name_csi"]:
            try:
                db.from_("client_document_profiles").insert(row).execute()
            except Exception:
                # e.g. an active (client, currency) already exists (unique index),
                # or the client_type column couldn't be provisioned — keep the
                # document-gate settings working without it.
                try:
                    if not _client_type_column_ready:
                        row.pop("client_type", None)
                        db.from_("client_document_profiles").insert(row).execute()
                except Exception:
                    pass
    return RedirectResponse("/admin/client-profiles", status_code=303)


@router.post("/admin/client-profiles/{profile_id}/edit")
async def client_profiles_edit(profile_id: str, request: Request):
    user = get_current_user(request)   # any signed-in user
    db = get_db()
    _ensure_client_type_column()
    if db:
        row = _profile_form_to_dict(await request.form())
        try:
            db.from_("client_document_profiles").update(row).eq("id", profile_id).execute()
        except Exception:
            try:
                if not _client_type_column_ready:
                    row.pop("client_type", None)
                    db.from_("client_document_profiles").update(row).eq("id", profile_id).execute()
            except Exception:
                pass
    return RedirectResponse("/admin/client-profiles", status_code=303)


@router.post("/admin/client-profiles/{profile_id}/deactivate")
async def client_profiles_deactivate(profile_id: str, request: Request):
    user = get_current_user(request)   # any signed-in user
    db = get_db()
    if db:
        db.from_("client_document_profiles").update(
            {"effective_to": date.today().isoformat()}).eq("id", profile_id).execute()
    return RedirectResponse("/admin/client-profiles", status_code=303)


# ─── Consultant bank overrides (replaces Airtable now that business no longer
#     maintains it — takes priority over Airtable for the same employee_id,
#     see build_consultant_list in app/services/bank_files.py) ───────────────

def _override_form_to_row(form, updated_by: str) -> dict:
    bank_name = (form.get("bank_name") or "").strip()
    return {
        "employee_id":                (form.get("employee_id") or "").strip(),
        "consultant_name":            (form.get("consultant_name") or "").strip(),
        "bank_account_name":          (form.get("bank_account_name") or "").strip() or None,
        "id_number":                  (form.get("id_number") or "").strip() or None,
        "id_type":                    (form.get("id_type") or "").strip() or None,
        "bank_name":                  bank_name or None,
        "bank_code":                  bank_name_to_code(bank_name) or None,
        "bank_account_number":        (form.get("bank_account_number") or "").strip() or None,
        "favourite_beneficiary_code": (form.get("favourite_beneficiary_code") or "").strip() or None,
        "source":                     "MANUAL_OVERRIDE",
        "updated_by":                 updated_by,
        "updated_at":                 datetime.now(timezone.utc).isoformat(),
    }


# Add/edit is open to the roles that actually do run-preparation work
# (preparer/arranger), not just admin — deletion stays admin-only since
# removing an override is rarer and more consequential.
_BANK_OVERRIDE_EDIT_ROLES = {"admin", "preparer", "arranger"}


@router.get("/admin/bank-overrides")
async def bank_overrides(request: Request):
    user = get_current_user(request)
    if user.get("role") not in _BANK_OVERRIDE_EDIT_ROLES:
        return RedirectResponse("/", status_code=302)
    db = get_db()
    overrides = []
    if db:
        resp = db.from_("consultant_bank_overrides").select("*").order("employee_id").execute()
        overrides = resp.data or []
    return templates.TemplateResponse(request, "admin/bank_overrides.html", {
        "user": user, "section": "admin", "overrides": overrides,
        "bank_groups": BANK_NAME_GROUPS,
    })


@router.post("/admin/bank-overrides/new")
async def bank_overrides_new(request: Request):
    user = get_current_user(request)
    if user.get("role") not in _BANK_OVERRIDE_EDIT_ROLES:
        return RedirectResponse("/", status_code=302)
    db = get_db()
    if db:
        row = _override_form_to_row(await request.form(), user.get("name") or user.get("email", ""))
        if row["employee_id"] and row["consultant_name"]:
            try:
                db.from_("consultant_bank_overrides").insert(row).execute()
            except psycopg.errors.UniqueViolation:
                db.from_("consultant_bank_overrides").update(row).eq(
                    "employee_id", row["employee_id"]).execute()
    return RedirectResponse("/admin/bank-overrides", status_code=303)


@router.post("/admin/bank-overrides/{employee_id}/edit")
async def bank_overrides_edit(employee_id: str, request: Request):
    user = get_current_user(request)
    if user.get("role") not in _BANK_OVERRIDE_EDIT_ROLES:
        return RedirectResponse("/", status_code=302)
    db = get_db()
    if db:
        row = _override_form_to_row(await request.form(), user.get("name") or user.get("email", ""))
        row["employee_id"] = employee_id   # path is authoritative; ignore any form tampering
        db.from_("consultant_bank_overrides").update(row).eq("employee_id", employee_id).execute()
    return RedirectResponse("/admin/bank-overrides", status_code=303)


@router.post("/admin/bank-overrides/{employee_id}/delete")
async def bank_overrides_delete(employee_id: str, request: Request):
    user = get_current_user(request)
    if user.get("role") != "admin":
        return RedirectResponse("/", status_code=302)
    db = get_db()
    if db:
        db.from_("consultant_bank_overrides").delete().eq("employee_id", employee_id).execute()
    return RedirectResponse("/admin/bank-overrides", status_code=303)


@router.get("/admin/missing-fav-codes")
async def missing_fav_codes(request: Request):
    """Standing list of every consultant_master consultant resolved to an APEX
    id that doesn't have a Favourite Beneficiary Code yet -- the definitive
    "still needs Maybank CMS registration" list, always current (unlike a
    one-off CSV export)."""
    user = get_current_user(request)
    if user.get("role") not in _BANK_OVERRIDE_EDIT_ROLES:
        return RedirectResponse("/", status_code=302)
    db = get_db()
    rows = fetch_missing_fav_code_rows(db) if db else []
    return templates.TemplateResponse(request, "admin/missing_fav_codes.html", {
        "user": user, "section": "admin", "rows": rows,
    })


@router.post("/admin/missing-fav-codes/{apex_employee_id}/set")
async def missing_fav_codes_set(apex_employee_id: str, request: Request):
    user = get_current_user(request)
    if user.get("role") not in _BANK_OVERRIDE_EDIT_ROLES:
        return RedirectResponse("/", status_code=302)
    form = await request.form()
    fav_code = (form.get("favourite_beneficiary_code") or "").strip()
    if fav_code:
        set_fav_code_for_consultant(apex_employee_id, fav_code, user.get("name") or user.get("email", ""))
    return RedirectResponse("/admin/missing-fav-codes", status_code=303)


# ─── Bulk uploads: Malaysian consultant bank details / Favourite Beneficiary
#     Codes (app/services/bank_details_upload.py) and Nepal employees
#     (app/services/nepal_employee_upload.py). Preview first, write on confirm;
#     both share one page template and these handlers. ─────────────────────────

_UPLOAD_MAX_BYTES = 5 * 1024 * 1024
_XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

_MY_UPLOAD = {
    "page": {
        "title": "Upload Bank Details", "base": "/admin/bank-details-upload",
        "intro": "Add or update Malaysian consultants' bank details and Favourite Beneficiary Codes in bulk. "
                 "Upload the APEX template, or the Maybank Beneficiary Code Tracker as it is.",
        "back_url": "/admin/bank-overrides", "back_label": "Bank Overrides",
        "template_name": "APEX template", "id_header": "HEX ID",
        "template_help": "one row per consultant: HEX Employee ID, name, ID, bank, account number, favourite code.",
    },
    "template": bank_details_upload.build_template,
    "template_file": "APEX Bank Details Upload.xlsx",
    "parse": bank_details_upload.parse_upload,                  # -> (fmt, rows)
    "plan": lambda fmt, rows, db: bank_details_upload.plan_changes(fmt, rows, db),
    "apply": bank_details_upload.apply_plan,
}
_NP_UPLOAD = {
    "page": {
        "title": "Upload Nepal Employees", "base": "/admin/nepal-employees/upload",
        "intro": "Add or update HNPL employees and their bank details in bulk. Upload the Nepal template, "
                 "or a file with the same columns as the Nepal Employee Master.",
        "back_url": "/admin/nepal-employees", "back_label": "Nepal Employees",
        "template_name": "Nepal template", "id_header": "Ledger / HEX ID",
        "template_help": "one row per employee: name, ledger code, PAN, IPS bank, account number, SSF, CIT.",
    },
    "template": nepal_employee_upload.build_template,
    "template_file": "APEX Nepal Employees Upload.xlsx",
    "parse": lambda name, content: ("template", nepal_employee_upload.parse_upload(name, content)),
    "plan": lambda fmt, rows, db: nepal_employee_upload.plan_changes(rows, db),
    "apply": lambda plan, db, _by: nepal_employee_upload.apply_plan(plan, db),
}


def _upload_page(request: Request, user: dict, cfg: dict, **ctx):
    return templates.TemplateResponse(request, "admin/bank_details_upload.html", {
        "user": user, "section": "admin", "page": cfg["page"], **ctx,
    })


def _upload_user(request: Request):
    user = get_current_user(request)
    return user if user.get("role") in _BANK_OVERRIDE_EDIT_ROLES else None


async def _upload_preview(request: Request, cfg: dict, file: UploadFile):
    if not (user := _upload_user(request)):
        return RedirectResponse("/", status_code=302)
    content = await file.read()
    if len(content) > _UPLOAD_MAX_BYTES:
        return _upload_page(request, user, cfg, error="File is larger than 5 MB.")
    try:
        fmt, rows = cfg["parse"](file.filename or "", content)
    except bank_details_upload.UploadError as exc:
        return _upload_page(request, user, cfg, error=str(exc))
    if not rows:
        return _upload_page(request, user, cfg, error="The file has a header row but no data rows.")
    plan = cfg["plan"](fmt, rows, get_db())
    return _upload_page(request, user, cfg, plan=plan, fmt=fmt, filename=file.filename,
                        rows_json=json.dumps({"fmt": fmt, "rows": rows}))


async def _upload_apply(request: Request, cfg: dict):
    if not (user := _upload_user(request)):
        return RedirectResponse("/", status_code=302)
    db = get_db()
    form = await request.form()
    try:
        data = json.loads(form.get("rows_json") or "")
        fmt, rows = data["fmt"], data["rows"]
    except (ValueError, KeyError, TypeError):
        return _upload_page(request, user, cfg, error="Upload expired — please upload the file again.")
    # Re-plan against the live DB: never trust the preview the browser sends back,
    # and pick up anything another user changed in between.
    plan = cfg["plan"](fmt, rows, db)
    done = cfg["apply"](plan, db, user.get("name") or user.get("email", ""))
    return _upload_page(request, user, cfg, result=done)


def _upload_template(request: Request, cfg: dict):
    if not _upload_user(request):
        return RedirectResponse("/", status_code=302)
    return Response(cfg["template"](), media_type=_XLSX_MIME,
                    headers={"Content-Disposition": f'attachment; filename="{cfg["template_file"]}"'})


@router.get("/admin/bank-details-upload")
async def bank_details_upload_page(request: Request):
    if not (user := _upload_user(request)):
        return RedirectResponse("/", status_code=302)
    return _upload_page(request, user, _MY_UPLOAD)


@router.get("/admin/bank-details-upload/template")
async def bank_details_upload_template(request: Request):
    return _upload_template(request, _MY_UPLOAD)


@router.post("/admin/bank-details-upload/preview")
async def bank_details_upload_preview(request: Request, file: UploadFile = File(...)):
    return await _upload_preview(request, _MY_UPLOAD, file)


@router.post("/admin/bank-details-upload/apply")
async def bank_details_upload_apply(request: Request):
    return await _upload_apply(request, _MY_UPLOAD)


@router.get("/admin/nepal-employees/upload")
async def nepal_employees_upload_page(request: Request):
    if not (user := _upload_user(request)):
        return RedirectResponse("/", status_code=302)
    return _upload_page(request, user, _NP_UPLOAD)


@router.get("/admin/nepal-employees/upload/template")
async def nepal_employees_upload_template(request: Request):
    return _upload_template(request, _NP_UPLOAD)


@router.post("/admin/nepal-employees/upload/preview")
async def nepal_employees_upload_preview(request: Request, file: UploadFile = File(...)):
    return await _upload_preview(request, _NP_UPLOAD, file)


@router.post("/admin/nepal-employees/upload/apply")
async def nepal_employees_upload_apply(request: Request):
    return await _upload_apply(request, _NP_UPLOAD)


# ─── Manual consultant_master entry (add someone the Talenox export doesn't
#     have, or fix one row, without a full re-import) ─────────────────────────

CONSULTANT_ENTITIES = ("HSSB", "HCSSB", "HEDU", "DATACRATS", "HMCL")
_COUNTRY_LABELS = {"MY": "Malaysia", "MM": "Myanmar", "NP": "Nepal"}
# [(country, label, bank names)] for the Bank Name <optgroup>s; the consultant
# form shows only the group matching the chosen entity's country.
BANK_NAME_GROUPS = [(c, _COUNTRY_LABELS[c], names) for c, names in BANK_NAMES_BY_COUNTRY.items()]
_HEX_ID_RE = re.compile(r"^HEX-\d+$", re.IGNORECASE)


def _consultant_form_to_row(form) -> dict:
    bank_name = (form.get("bank_name") or "").strip()
    apex_id = (form.get("apex_employee_id") or "").strip().upper() or None
    if apex_id and not _HEX_ID_RE.match(apex_id):
        # Never store a malformed APEX id -- match_consultant requires an
        # exact HEX-xxxx match, so a typo here would just silently never match.
        apex_id = None
    return {
        "entity":               (form.get("entity") or "").strip().upper(),
        "employee_id":          (form.get("employee_id") or "").strip(),
        "apex_employee_id":     apex_id,
        "consultant_name":      (form.get("consultant_name") or "").strip(),
        "ic_number":            (form.get("ic_number") or "").strip(),
        "ic_type":              (form.get("ic_type") or "").strip(),
        "nationality":          (form.get("nationality") or "").strip(),
        "bank_name":            bank_name,
        "bank_code":            bank_name_to_code(bank_name),
        "bank_account_name":    (form.get("bank_account_name") or "").strip(),
        "bank_account_number":  (form.get("bank_account_number") or "").strip().replace(" ", ""),
        "epf_number":           (form.get("epf_number") or "").strip(),
        "tin_number":           (form.get("tin_number") or "").strip(),
        "resign_date":          _parse_date(form.get("resign_date")),
    }


def _save_consultant(form, updated_by: str) -> None:
    row = _consultant_form_to_row(form)
    if not (row["entity"] and row["employee_id"] and row["consultant_name"]):
        return
    upsert_consultant_master([row])
    fav_code = (form.get("favourite_beneficiary_code") or "").strip()
    if fav_code and row["apex_employee_id"]:
        set_fav_code_for_consultant(row["apex_employee_id"], fav_code, updated_by)


@router.get("/admin/consultants")
async def consultants_list(request: Request, q: str = ""):
    """Manual view onto consultant_master -- the same table the bulk Talenox
    import writes to, so an add/edit here behaves exactly like a 1-row import.
    Defaults to the 30 most-recently-touched rows; search (name/employee id/
    APEX id) to find anyone else, since the table can hold 300+ rows."""
    user = get_current_user(request)
    if user.get("role") not in _BANK_OVERRIDE_EDIT_ROLES:
        return RedirectResponse("/", status_code=302)
    db = get_db()
    rows, total = [], 0
    fav_by_apex_id: dict = {}
    if db:
        all_rows = db.from_("consultant_master").select("*").execute().data or []
        total = len(all_rows)
        if q.strip():
            ql = q.strip().lower()
            rows = [r for r in all_rows if
                    ql in (r.get("consultant_name") or "").lower()
                    or ql in (r.get("employee_id") or "").lower()
                    or ql in (r.get("apex_employee_id") or "").lower()]
            rows.sort(key=lambda r: (r.get("consultant_name") or "").lower())
        else:
            rows = sorted(all_rows, key=lambda r: r.get("imported_at") or "", reverse=True)[:30]
        overrides = db.from_("consultant_bank_overrides").select(
            "employee_id,favourite_beneficiary_code").execute().data or []
        fav_by_apex_id = {
            o["employee_id"]: o.get("favourite_beneficiary_code")
            for o in overrides if o.get("favourite_beneficiary_code")
        }
    return templates.TemplateResponse(request, "admin/consultants.html", {
        "user": user, "section": "admin", "consultants": rows, "q": q, "total": total,
        "entities": CONSULTANT_ENTITIES,
        "entity_country": {e: get_entity_country(e) for e in CONSULTANT_ENTITIES},
        "bank_groups": BANK_NAME_GROUPS,
        "fav_by_apex_id": fav_by_apex_id,
    })


@router.post("/admin/consultants/new")
async def consultants_new(request: Request):
    user = get_current_user(request)
    if user.get("role") not in _BANK_OVERRIDE_EDIT_ROLES:
        return RedirectResponse("/", status_code=302)
    if get_db():
        _save_consultant(await request.form(), user.get("name") or user.get("email", ""))
    return RedirectResponse("/admin/consultants", status_code=303)


@router.post("/admin/consultants/{entity}/{employee_id}/edit")
async def consultants_edit(entity: str, employee_id: str, request: Request):
    user = get_current_user(request)
    if user.get("role") not in _BANK_OVERRIDE_EDIT_ROLES:
        return RedirectResponse("/", status_code=302)
    if get_db():
        form = dict(await request.form())
        form["entity"], form["employee_id"] = entity, employee_id  # path is authoritative
        _save_consultant(form, user.get("name") or user.get("email", ""))
    return RedirectResponse("/admin/consultants", status_code=303)


@router.post("/admin/consultants/{entity}/{employee_id}/delete")
async def consultants_delete(entity: str, employee_id: str, request: Request):
    user = get_current_user(request)
    if user.get("role") != "admin":
        return RedirectResponse("/", status_code=302)
    db = get_db()
    if db:
        db.from_("consultant_master").delete().eq("entity", entity).eq("employee_id", employee_id).execute()
    return RedirectResponse("/admin/consultants", status_code=303)


# ─── Nepal employee master (nepal_employee_master -- separate from
#     consultant_master; see db/nepal_employee_master.sql for why) ────────────

def _nepal_employee_form_to_row(form) -> dict:
    return {
        "entity":               "HNPL",
        "employee_ledger_code": (form.get("employee_ledger_code") or "").strip() or None,
        "apex_employee_id":     (form.get("apex_employee_id") or "").strip().upper() or None,
        "employee_name":        (form.get("employee_name") or "").strip(),
        "citizenship_number":   (form.get("citizenship_number") or "").strip() or None,
        "pan_number":           (form.get("pan_number") or "").strip() or None,
        "nationality":          (form.get("nationality") or "").strip() or "Nepali",
        "bank_name":            (form.get("bank_name") or "").strip() or None,
        "bank_code":            bank_name_to_code(form.get("bank_name") or "", "NP") or None,
        "bank_account_name":    (form.get("bank_account_name") or "").strip() or None,
        "bank_account_number":  (form.get("bank_account_number") or "").strip().replace(" ", "") or None,
        "ssf_number":           (form.get("ssf_number") or "").strip() or None,
        "cit_number":           (form.get("cit_number") or "").strip() or None,
        "resign_date":          _parse_date(form.get("resign_date")),
    }


def _save_nepal_employee(form, row_id: str | None) -> None:
    row = _nepal_employee_form_to_row(form)
    if not row["employee_name"]:
        return
    db = get_db()
    if row_id:
        db.from_("nepal_employee_master").update(row).eq("id", row_id).execute()
    else:
        db.from_("nepal_employee_master").insert(row).execute()


@router.get("/admin/nepal-employees")
async def nepal_employees_list(request: Request, q: str = ""):
    """Manual view onto nepal_employee_master (see db/nepal_employee_master.sql
    -- kept separate from consultant_master; Malaysia's Talenox-specific
    assumptions don't apply to RigoHR's data shape)."""
    user = get_current_user(request)
    if user.get("role") not in _BANK_OVERRIDE_EDIT_ROLES:
        return RedirectResponse("/", status_code=302)
    db = get_db()
    rows, total = [], 0
    if db:
        all_rows = db.from_("nepal_employee_master").select("*").execute().data or []
        total = len(all_rows)
        if q.strip():
            ql = q.strip().lower()
            rows = [r for r in all_rows if
                    ql in (r.get("employee_name") or "").lower()
                    or ql in (r.get("employee_ledger_code") or "").lower()
                    or ql in (r.get("apex_employee_id") or "").lower()
                    or ql in (r.get("pan_number") or "").lower()]
            rows.sort(key=lambda r: (r.get("employee_name") or "").lower())
        else:
            rows = sorted(all_rows, key=lambda r: (r.get("employee_name") or "").lower())
    return templates.TemplateResponse(request, "admin/nepal_employees.html", {
        "user": user, "section": "admin", "q": q, "total": total, "np_banks": NP_BANKS,
        "employees": [{**r, "ips_bank": np_bank_lookup(r.get("bank_name") or "", r.get("bank_code") or "")}
                      for r in rows],
    })


@router.post("/admin/nepal-employees/new")
async def nepal_employees_new(request: Request):
    user = get_current_user(request)
    if user.get("role") not in _BANK_OVERRIDE_EDIT_ROLES:
        return RedirectResponse("/", status_code=302)
    if get_db():
        _save_nepal_employee(await request.form(), None)
    return RedirectResponse("/admin/nepal-employees", status_code=303)


@router.post("/admin/nepal-employees/{employee_id}/edit")
async def nepal_employees_edit(employee_id: str, request: Request):
    user = get_current_user(request)
    if user.get("role") not in _BANK_OVERRIDE_EDIT_ROLES:
        return RedirectResponse("/", status_code=302)
    if get_db():
        _save_nepal_employee(await request.form(), employee_id)
    return RedirectResponse("/admin/nepal-employees", status_code=303)


@router.post("/admin/nepal-employees/{employee_id}/delete")
async def nepal_employees_delete(employee_id: str, request: Request):
    user = get_current_user(request)
    if user.get("role") != "admin":
        return RedirectResponse("/", status_code=302)
    db = get_db()
    if db:
        db.from_("nepal_employee_master").delete().eq("id", employee_id).execute()
    return RedirectResponse("/admin/nepal-employees", status_code=303)