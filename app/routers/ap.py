"""AP (vendor bills): request → approval route → Open Bill in Zoho.

The route (app/services/ap_route.py): Reviewer → 1st Approver → Finance
Approval, picked by the preparer from the lists admins keep in AP → Approvers;
a bill finance raises against an approved PR's PO needs Finance Approval only.

Rules live in app/services/ap.py; this module is the pages, the approval
links and the Zoho posting. AP data is in its own tables (db/ap_bills.sql),
never in payroll_cases.

Approval links work like the payroll check emails (one-time token per
approver), except that opening a link only shows the request: the approver
then presses Approve or Reject, so an email scanner that follows links can't
approve anything.
"""
import base64
import hashlib
import html
import json
import logging
import secrets
from datetime import date, datetime, timezone

from fastapi import APIRouter, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.templating import Jinja2Templates

from app.config import APP_URL, APPROVERS, AP_FUND_TYPES, ORGS, TEMPLATES_DIR, get_entity_currency
from app.deps import get_current_user
from app.services import ap as rules
from app.services import ap_pr as pr_rules
from app.services import ap_route as route_rules
from app.services import invoice_reader
from app.services.db import get_db
from app.services.email import email_ap_approval, email_ap_outcome
from app.services.zoho import (attach_bill_document, create_bill, delete_bill, fetch_accounts, fetch_tags_with_options,
                               fetch_taxes, fetch_vendors)

logger = logging.getLogger("hexa.ap")
router = APIRouter()
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

# Roles that may raise AP requests. ap_preparer sees only AP (main.py) and
# only their own requests.
AP_CREATE_ROLES = {"admin", "preparer", "approver", "reviewer", "ap_preparer"}
# Finance: raises bills against a PO, retries Zoho, issues POs.
FINANCE_ROLES = {"admin", "preparer", "approver"}

STATUS_LABELS = {
    rules.PENDING_REVIEW: ("Pending reviewer", "warning"),
    rules.PENDING_APPROVAL: ("Pending 1st approver", "warning"),
    rules.PENDING_FINAL: ("Pending finance approval", "warning"),
    rules.BILL_CREATED: ("Bill in Zoho", "success"),
    rules.BILL_FAILED: ("Approved — Zoho bill failed", "danger"),
    rules.REJECTED: ("Rejected", "danger"),
    rules.CANCELLED: ("Cancelled", "neutral"),
    rules.PAID: ("Paid", "success"),
    rules.ADVANCE_APPROVED: ("Advance approved — to pay", "info"),
    rules.DELETED: ("Deleted", "neutral"),
}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for")
    return fwd.split(",")[0].strip() if fwd else (request.client.host if request.client else "")


def _audit(db, request_id: str | None, event: str, by: str, user_id=None, ip=None, meta=None,
           batch_id: str | None = None) -> None:
    try:
        db.from_("ap_audit_log").insert({
            "request_id": request_id, "batch_id": batch_id, "event_type": event, "performed_by": by,
            "user_id": str(user_id) if user_id else None, "ip_address": ip, "metadata": meta,
        }).execute()
    except Exception:
        logger.exception("AP audit log write failed (%s, %s)", request_id, event)


def _db():
    db = get_db()
    if not db:
        raise HTTPException(503, "Database is not configured")
    return db


def _get_request(db, request_id: str) -> dict:
    rows = db.from_("ap_requests").select("*").eq("id", request_id).limit(1).execute().data or []
    if not rows:
        raise HTTPException(404, "AP request not found")
    return rows[0]


def _can_see(user: dict, req: dict) -> bool:
    return user.get("role") != "ap_preparer" or str(req.get("prepared_by_id")) == str(user.get("id"))


def _render(request: Request, name: str, ctx: dict):
    ctx = {"request": request, "section": "ap", "fund_types": AP_FUND_TYPES,
           "status_labels": STATUS_LABELS, **ctx}
    if request.headers.get("HX-Request"):
        return templates.TemplateResponse(request, f"ap/{name}.html", ctx)
    return templates.TemplateResponse(request, f"ap/{name}_page.html", ctx)


# ─── Pages ────────────────────────────────────────────────────────────────────

def list_rows(db, user: dict, status: str = "") -> list:
    q = db.from_("ap_requests").select(
        "id,reference,entity,vendor_name,currency,total_amount,invoice_number,due_date,status,"
        "prepared_by_id,prepared_by_name,created_at,zoho_bill_number")
    if status:
        q = q.eq("status", status)
    rows = q.order("created_at", desc=True).limit(300).execute().data or []
    return [r for r in rows if _can_see(user, r) and (status or r["status"] != rules.DELETED)]


def live_stamp(*parts) -> str:
    """A short fingerprint of what a page shows: the page polls it and reloads
    when it changes (an approval from an email link, another user's action)."""
    import hashlib
    return hashlib.sha1(json.dumps(parts, default=str, sort_keys=True).encode()).hexdigest()[:16]


def list_stamp(rows: list) -> str:
    return live_stamp([(r["id"], r["status"], r.get("zoho_bill_number") or r.get("zoho_po_number")) for r in rows])


def detail_stamp(db, req: dict) -> str:
    events = db.from_("ap_audit_log").select("id").eq("request_id", req["id"]).execute().data or []
    return live_stamp(req["status"], len(events))


@router.get("/ap")
async def ap_list(request: Request, status: str = ""):
    user = get_current_user(request)
    db = _db()
    rows = list_rows(db, user, status)
    from app.routers import ap_drafts
    return _render(request, "list", {"user": user, "rows": rows, "status": status, "live_stamp": list_stamp(rows),
                                     "drafts": ap_drafts.my_drafts(db, user, "bill"), "draft_kind": "bill",
                                     "live_url": f"/api/ap/live?what=bills&status={status}",
                                     "live_page": f"/ap?status={status}" if status else "/ap"})


@router.get("/api/ap/live")
async def ap_live(request: Request, what: str, id: str = "", status: str = ""):
    """The fingerprint of a bill / PR list or page (see live_stamp)."""
    user = get_current_user(request)
    db = _db()
    if what == "bills":
        return JSONResponse({"stamp": list_stamp(list_rows(db, user, status))})
    if what == "bill":
        req = _get_request(db, id)
        if not _can_see(user, req):
            raise HTTPException(404, "AP request not found")
        return JSONResponse({"stamp": detail_stamp(db, req)})
    from app.routers import ap_pr
    if what == "prs":
        return JSONResponse({"stamp": list_stamp(ap_pr.list_rows(db, user, status))})
    if what == "pr":
        pr = ap_pr._get_pr(db, id)
        if not ap_pr._can_see(user, pr):
            raise HTTPException(404, "Purchase request not found")
        return JSONResponse({"stamp": ap_pr.detail_stamp(db, pr)})
    raise HTTPException(400, "Unknown page")


@router.get("/ap/new")
async def ap_new(request: Request, from_: str = Query("", alias="from"), pr: str = "", inbox: str = "",
                 draft: str = ""):
    user = get_current_user(request)
    if user.get("role") not in AP_CREATE_ROLES:
        raise HTTPException(403, "Your role can't raise AP requests")
    prefill, inbox_ctx, draft_ctx = None, None, None
    if draft:
        from app.routers import ap_drafts
        d = ap_drafts.get_draft(_db(), draft, user, "bill")
        prefill = ap_drafts.bill_prefill(d)
        draft_ctx = {"id": d["id"], "label": d.get("label") or "", "files": ap_drafts.files_meta(d),
                     "updated_at": d.get("updated_at") or d.get("created_at")}
        inbox = prefill.get("inbox_id") or ""
        if prefill.get("resubmit_of"):
            try:
                src = _resubmittable(_db(), prefill["resubmit_of"], user)
                prefill.update(id=src["id"], reference=src["reference"], document_name=src.get("document_name"))
            except HTTPException:
                prefill.pop("resubmit_of", None)
    if inbox:
        from app.routers import ap_inbox
        try:
            item = ap_inbox.for_form(_db(), inbox)
        except HTTPException:
            if not draft_ctx:
                raise
            item = None          # the email was dismissed or raised meanwhile: the draft stands on its own
        if item:
            sug = item.get("suggestion") or {}
            prefill = prefill or sug.get("draft") or {"kind": rules.KIND_BILL, "entity": item.get("entity") or "", "lines": []}
            inbox_ctx = {"id": item["id"], "subject": item.get("subject") or "", "from": item.get("from_name")
                         or item.get("from_address") or "", "document_name": item.get("document_name") or "",
                         "notes": ([item["reason"]] if item.get("reason") else []) + list(sug.get("notes") or [])}
    elif from_ and not draft_ctx:
        src = _resubmittable(_db(), from_, user)
        prefill = {k: v for k, v in src.items() if k not in ("document_data", "invoice_read")}
    pr_pick = None
    if pr and not prefill:
        rows = _db().from_("ap_purchase_requests").select("id,entity,vendor_id").eq("id", pr).limit(1).execute().data or []
        pr_pick = rows[0] if rows else None
    from app.config import AP_PO_TOLERANCE_PCT, AP_PR_REQUIRED_ABOVE
    return _render(request, "new", {"user": user, "orgs": ORGS, "prefill": prefill, "pr_pick": pr_pick, "inbox": inbox_ctx,
                                    "draft": draft_ctx, "resubmit": bool(prefill and prefill.get("id") and not inbox_ctx),
                                    "pr_limits": AP_PR_REQUIRED_ABOVE, "po_tol": AP_PO_TOLERANCE_PCT})


@router.get("/ap/claims/new")
async def ap_claim_new(request: Request, pr: str = "", draft: str = ""):
    """A staff claim: business spend an employee paid to several vendors,
    raised against its approved PR and repaid by bank transfer. draft: the
    user's saved claim draft to finish."""
    user = get_current_user(request)
    if user.get("role") not in AP_CREATE_ROLES:
        raise HTTPException(403, "Your role can't raise AP requests")
    draft_ctx = None
    if draft:
        from app.routers import ap_drafts
        d = ap_drafts.get_draft(_db(), draft, user, "claim")
        draft_ctx = {"id": d["id"], "label": d.get("label") or "", "fields": ap_drafts.fields_of(d),
                     "files": ap_drafts.files_meta(d), "updated_at": d.get("updated_at") or d.get("created_at")}
        pr = ""
    pr_pick = None
    if pr:
        rows = _db().from_("ap_purchase_requests").select("id,entity").eq("id", pr).limit(1).execute().data or []
        pr_pick = rows[0] if rows else None
    from app.config import AP_PO_TOLERANCE_PCT
    return _render(request, "claim_new", {"user": user, "orgs": ORGS, "pr_pick": pr_pick, "po_tol": AP_PO_TOLERANCE_PCT,
                                          "draft": draft_ctx})


def _resubmittable(db, request_id: str, user: dict) -> dict:
    """A rejected or cancelled request the user may raise again."""
    src = _get_request(db, request_id)
    if not _can_see(user, src) or (user.get("role") != "admin" and str(src.get("prepared_by_id")) != str(user.get("id"))):
        raise HTTPException(403, "Only the preparer or an admin can resubmit it")
    if src["status"] not in (rules.REJECTED, rules.CANCELLED) or src.get("resubmitted_as"):
        raise HTTPException(409, "Only a rejected or cancelled request can be resubmitted, once")
    return src


@router.get("/ap/{request_id}")
async def ap_detail(request: Request, request_id: str):
    user = get_current_user(request)
    db = _db()
    req = _get_request(db, request_id)
    if not _can_see(user, req):
        raise HTTPException(404, "AP request not found")
    log = db.from_("ap_audit_log").select("*").eq("request_id", request_id).order("created_at").execute().data or []
    req = {k: v for k, v in req.items() if k != "document_data"}
    attach = [e["event_type"] for e in log if e["event_type"] in ("AP_ZOHO_INVOICE_ATTACHED", "AP_ZOHO_INVOICE_ATTACH_FAILED")]
    return _render(request, "detail", {"user": user, "req": req, "log": log, "balance": rules.payable_balance(req),
                                       "attach_failed": bool(attach) and attach[-1] == "AP_ZOHO_INVOICE_ATTACH_FAILED"
                                                        and bool(req.get("zoho_bill_id")),
                                       "delete_block": delete_block(db, req),
                                       "live_stamp": detail_stamp(db, req), "live_url": f"/api/ap/live?what=bill&id={req['id']}",
                                       "live_page": f"/ap/{req['id']}",
                                       "base_currency": get_entity_currency(req["entity"]),
                                       "route": route_rules.progress(req, route_pools(db, req))})


# ─── Zoho lookups for the form ────────────────────────────────────────────────

def _org_id(entity: str) -> str:
    org = ORGS.get((entity or "").upper())
    if not org:
        raise HTTPException(400, "Unknown entity")
    return org["id"]


@router.get("/api/ap/vendors")
async def ap_vendors(request: Request, entity: str):
    get_current_user(request)
    try:
        return JSONResponse({"vendors": await fetch_vendors(_org_id(entity))})
    except HTTPException:
        raise
    except Exception as e:
        return JSONResponse({"error": f"Could not read vendors from Zoho: {e}"}, status_code=502)


@router.get("/api/ap/accounts")
async def ap_accounts(request: Request, entity: str):
    get_current_user(request)
    try:
        accounts = await fetch_accounts(_org_id(entity))
    except HTTPException:
        raise
    except Exception as e:
        return JSONResponse({"error": f"Could not read the chart of accounts from Zoho: {e}"}, status_code=502)
    usable = [a for a in accounts if a.get("type") in rules.BILL_ACCOUNT_TYPES]
    return JSONResponse({"accounts": sorted(usable, key=lambda a: a["name"].lower()),
                         "baseCurrency": get_entity_currency(entity)})


async def _taxes_and_tags(org_id: str) -> tuple[list, list, list]:
    """Live Zoho taxes and reporting tags; either may be unavailable (warning)."""
    warnings, taxes, tags = [], [], []
    try:
        taxes = await fetch_taxes(org_id)
    except Exception as e:
        warnings.append(f"Zoho taxes unavailable: {e}")
    try:
        tags = await fetch_tags_with_options(org_id)
    except Exception as e:
        warnings.append(f"Zoho reporting tags unavailable: {e}")
    return taxes, tags, warnings


@router.get("/api/ap/setup")
async def ap_setup(request: Request, entity: str):
    """Taxes, reporting tags and withholding-tax types for the entity's form."""
    user = get_current_user(request)
    taxes, tags, warnings = await _taxes_and_tags(_org_id(entity))
    return JSONResponse({"taxes": taxes, "tags": tags, "wht": rules.wht_types(entity), "warnings": warnings,
                         "approvers": route_rules.options(approver_rows(_db()), entity, user.get("email", ""))})


@router.post("/api/ap/read-invoice")
async def ap_read_invoice(request: Request, entity: str = Form(""), document: UploadFile | None = File(None)):
    """Read the invoice so the form can be prefilled. An aid only."""
    user = get_current_user(request)
    if user.get("role") not in AP_CREATE_ROLES:
        raise HTTPException(403)
    if not invoice_reader.enabled():
        return JSONResponse({"enabled": False})
    if document is None or not document.filename:
        return JSONResponse({"error": "Attach the invoice first"}, status_code=422)
    data, mime = await document.read(), (document.content_type or "").lower()
    if mime not in rules.DOC_TYPES or len(data) > rules.MAX_DOC_BYTES:
        return JSONResponse({"error": "The invoice must be a PDF, JPG or PNG up to 10 MB"}, status_code=422)
    try:
        fields = await invoice_reader.read_invoice(data, mime)
    except RuntimeError as e:
        return JSONResponse({"enabled": True, "error": str(e)}, status_code=502)
    match = None
    org = ORGS.get((entity or "").upper())
    if org:
        try:
            match = invoice_reader.match_vendor(fields.get("vendor_name", ""), await fetch_vendors(org["id"]))
        except Exception:
            logger.warning("Vendor list unavailable for invoice match (%s)", entity)
    return JSONResponse({"enabled": True, "fields": fields, "vendor": match})


# ─── Create ───────────────────────────────────────────────────────────────────

@router.post("/api/ap/requests")
async def ap_create(
    request: Request,
    entity: str = Form(""), vendor_id: str = Form(""), invoice_number: str = Form(""),
    invoice_date: str = Form(""), due_date: str = Form(""), fund_type: str = Form(""),
    business_purpose: str = Form(""), contract_on_file: str = Form(""),
    vendor_registration: str = Form(""), exchange_rate: str = Form(""), lines: str = Form("[]"),
    wht_code: str = Form(""), tags: str = Form("[]"), resubmit_of: str = Form(""),
    kind: str = Form("bill"), amount: str = Form(""), pr_id: str = Form(""),
    reviewer_id: str = Form(""), approver_id: str = Form(""), inbox_id: str = Form(""),
    draft_id: str = Form(""), document: UploadFile | None = File(None),
    receipts: list[UploadFile] | None = File(None),
):
    user = get_current_user(request)
    if user.get("role") not in AP_CREATE_ROLES:
        return JSONResponse({"errors": ["Your role can't raise AP requests"]}, status_code=403)
    db = _db()
    try:
        line_list = json.loads(lines or "[]")
        tag_list = json.loads(tags or "[]")
        assert isinstance(line_list, list) and isinstance(tag_list, list)
    except (ValueError, AssertionError):
        return JSONResponse({"errors": ["Bill lines could not be read"]}, status_code=422)

    doc, src = None, None
    if document is not None and document.filename:
        doc = {"data": await document.read(), "name": document.filename,
               "mime": (document.content_type or "").lower()}
    inbox_item, known_read = None, None
    if inbox_id and not resubmit_of:
        from app.routers import ap_inbox
        try:
            inbox_item = ap_inbox.for_form(db, inbox_id)
        except HTTPException as e:
            return JSONResponse({"errors": [e.detail]}, status_code=e.status_code)
        if doc is None:
            doc, known_read = ap_inbox.document(inbox_item), inbox_item.get("invoice_read")
    if resubmit_of:
        src = _resubmittable(db, resubmit_of, user)
        if doc is None and src.get("document_data"):
            doc = {"data": base64.b64decode(src["document_data"]), "name": src.get("document_name") or "invoice",
                   "mime": src.get("document_mime") or "application/pdf"}

    org = ORGS.get((entity or "").upper())
    vendors, accounts, taxes, tag_defs = [], [], [], []
    if org:
        try:
            vendors = await fetch_vendors(org["id"])
            accounts = await fetch_accounts(org["id"])
        except Exception as e:
            return JSONResponse({"errors": [f"Could not check the vendor and accounts in Zoho: {e}"]},
                                status_code=502)
        if kind == rules.KIND_BILL and (any(l.get("tax_id") for l in line_list if isinstance(l, dict)) or tag_list):
            taxes, tag_defs, warn = await _taxes_and_tags(org["id"])
            if warn:
                return JSONResponse({"errors": warn}, status_code=502)

    receipt_files = []
    if kind == rules.KIND_CLAIM:
        for f in receipts or []:
            if f is not None and f.filename:
                receipt_files.append({"data": await f.read(), "name": f.filename, "mime": (f.content_type or "").lower()})
        clean, errors = rules.validate_claim(
            {"entity": entity, "vendor_id": vendor_id, "business_purpose": business_purpose, "fund_type": fund_type,
             "exchange_rate": exchange_rate, "lines": line_list},
            vendors=vendors, accounts=accounts, today=date.today(), receipts=receipt_files)
        if not errors and not pr_id.strip():
            errors = ["A staff claim is raised against the approved purchase request for the spend: choose it"]
    elif kind == rules.KIND_ADVANCE:
        clean, errors = rules.validate_advance(
            {"entity": entity, "vendor_id": vendor_id, "invoice_number": invoice_number, "due_date": due_date,
             "amount": amount, "fund_type": fund_type, "business_purpose": business_purpose,
             "contract_on_file": contract_on_file, "vendor_registration": vendor_registration,
             "exchange_rate": exchange_rate}, vendors=vendors, today=date.today(), document=doc)
    else:
        clean, errors = rules.validate_request(
            {"entity": entity, "vendor_id": vendor_id, "invoice_number": invoice_number,
             "invoice_date": invoice_date, "due_date": due_date, "fund_type": fund_type,
             "business_purpose": business_purpose, "contract_on_file": contract_on_file,
             "vendor_registration": vendor_registration, "exchange_rate": exchange_rate,
             "lines": line_list, "wht_code": wht_code, "tags": tag_list},
            vendors=vendors, accounts=accounts, today=date.today(), document=doc, taxes=taxes, tags=tag_defs)
    if errors:
        return JSONResponse({"errors": errors}, status_code=422)
    if kind == rules.KIND_CLAIM:
        errors = _link_claim(db, clean, pr_id.strip())
        if not errors:
            from app.services.claim_pdf import build_claim_pdf
            try:
                pdf = build_claim_pdf({**clean, "prepared_by_name": user.get("name") or user.get("email", "")},
                                      receipt_files)
            except ValueError as e:
                errors = [str(e)]
            else:
                if len(pdf) > rules.MAX_DOC_BYTES:
                    errors = [f"The receipts come to {len(pdf) / 1024 / 1024:.1f} MB together; the Zoho bill takes up to "
                              "10 MB: attach smaller scans or photos"]
                doc = {"data": pdf, "name": f"Claim receipts {clean['invoice_number']}.pdf", "mime": "application/pdf"}
        if errors:
            return JSONResponse({"errors": errors}, status_code=422)
    elif pr_id.strip() and not route_rules.may_bill_po(approver_rows(db), entity, user):
        return JSONResponse({"errors": [f"Bills against a purchase order are raised by {(entity or '').upper()}'s "
                                        "Finance Executive: send them the invoice"]}, status_code=403)
    errors = [] if kind == rules.KIND_CLAIM else _link_po(db, clean, pr_id.strip())
    if errors:
        return JSONResponse({"errors": errors}, status_code=422)
    matched = bool(clean.get("pr_id")) and (clean.get("po_match") or {}).get("status") == "matched"
    route, errors = route_rules.build(approver_rows(db), clean["entity"], user.get("email", ""),
                                      approver_id=approver_id, reviewer_id=reviewer_id, finance_only=matched)
    if errors:
        return JSONResponse({"errors": errors}, status_code=422)
    clean.update(approval_route=route, needs_final=True)

    preparer = {"id": str(user.get("id") or ""), "email": user.get("email", ""),
                "name": user.get("name") or user.get("email", "")}
    req, err = await store_request(db, clean, doc, preparer, src=src, ip=_ip(request), known_read=known_read)
    if err:
        return JSONResponse({"errors": [err[0]]}, status_code=err[1])
    if inbox_item:
        from app.routers import ap_inbox
        ap_inbox.mark_raised(db, inbox_item, req, user)
        _audit(db, req["id"], "AP_FROM_EMAIL", preparer["name"], preparer["id"] or None, _ip(request),
               {"from": inbox_item.get("from_address"), "subject": inbox_item.get("subject"),
                "receivedAt": str(inbox_item.get("received_at") or ""), "file": inbox_item.get("document_name"),
                "sameFile": known_read is not None or doc.get("data") == ap_inbox.document(inbox_item)["data"]})
    from app.routers import ap_drafts
    ap_drafts.consume(db, draft_id, user)
    return JSONResponse({"ok": True, "id": req["id"], "reference": req["reference"]})


def _link_po(db, clean: dict, pr_id: str) -> list:
    """Raise the bill (or advance) against a PO: check it against what is
    left and set the lighter approval when it matches. Without a PO, refuse a
    bill above the entity's PR-required amount."""
    if not pr_id:
        if clean.get("kind", rules.KIND_BILL) == rules.KIND_BILL and pr_rules.pr_required(clean["entity"], clean["total_base"]):
            return ["A bill of this size must be raised against an approved purchase request: choose its PO, "
                    "or raise a purchase request first"]
        return []
    rows = db.from_("ap_purchase_requests").select("*").eq("id", pr_id).limit(1).execute().data or []
    if not rows:
        return ["That purchase order is not in APEX"]
    pr = rows[0]
    linked = db.from_("ap_requests").select("pr_id,status,gross_amount,total_amount").eq("pr_id", pr_id).execute().data or []
    match, errors = pr_rules.match_bill(pr, entity=clean["entity"], vendor_id=clean["vendor_id"],
                                        currency=clean["currency"], gross=float(clean["gross_amount"]),
                                        billed=pr_rules.billed_against(pr_id, linked))
    if errors:
        return errors
    clean.update(pr_id=pr["id"], pr_reference=pr["reference"], zoho_po_id=pr.get("zoho_po_id"), po_match=match,
                 needs_final=pr_rules.bill_needs_final(clean["entity"], clean["total_base"], match))
    return []


def _link_claim(db, clean: dict, pr_id: str) -> list:
    """Raise a staff claim against its approved PR: it counts against what is
    left on the PR (finance approval only when within it). The PR's vendor and
    PO don't apply, so the Zoho bill is not linked to the PO."""
    rows = db.from_("ap_purchase_requests").select("*").eq("id", pr_id).limit(1).execute().data or []
    if not rows:
        return ["That purchase request is not in APEX"]
    pr = rows[0]
    linked = db.from_("ap_requests").select("pr_id,status,gross_amount,total_amount").eq("pr_id", pr_id).execute().data or []
    match, errors = pr_rules.match_claim(pr, entity=clean["entity"], currency=clean["currency"],
                                         gross=float(clean["gross_amount"]), billed=pr_rules.billed_against(pr_id, linked))
    if errors:
        return errors
    clean.update(pr_id=pr["id"], pr_reference=pr["reference"], po_match=match,
                 needs_final=pr_rules.bill_needs_final(clean["entity"], clean["total_base"], match))
    return []


async def store_request(db, clean: dict, doc: dict, preparer: dict, *, src: dict | None = None, ip=None,
                        recurring: dict | None = None, known_read: dict | None = None) -> tuple[dict | None, tuple[str, int] | None]:
    """Save a validated request and send it for approval. Shared by the form
    and the recurring-bill job. Returns (request, None) or (None, (error, status))."""
    same_entity = db.from_("ap_requests").select(
        "reference,entity,vendor_id,invoice_number_key,status").eq("entity", clean["entity"]).execute().data or []
    dup = rules.duplicate_of(same_entity, clean["entity"], clean["vendor_id"], clean["invoice_number_key"])
    if dup:
        return None, (f"This vendor invoice is already in APEX as {dup['reference']}", 409)

    invoice_read, check = None, None
    if clean.get("kind") == rules.KIND_ADVANCE:
        pass                                   # a quotation / PO, not an invoice to check
    elif clean.get("kind") == rules.KIND_CLAIM:
        check = {"status": "claim", "message": f"Staff claim: {len(clean['lines'])} receipt line(s), receipts in the attached PDF"}
    elif recurring:
        check = {"status": "recurring",
                 "message": f"Raised by recurring template from {recurring['source_reference']}; "
                            "the invoice file is the template's — attach this month's in Zoho if it differs"}
    elif known_read or invoice_reader.enabled():
        try:                                   # known_read: already read when the invoice was emailed in
            invoice_read = known_read or await invoice_reader.read_invoice(doc["data"], doc["mime"])
            check = invoice_reader.amount_check(clean["gross_amount"], invoice_read.get("total_amount"),
                                                invoice_read.get("currency", ""), clean["currency"])
            if invoice_read.get("is_invoice") is False:
                check = {"status": "mismatch", "message": "The attached file does not look like a vendor invoice"}
            elif (invoice_read.get("invoice_number") and rules.invoice_key(invoice_read["invoice_number"])
                  != clean["invoice_number_key"]):
                check = {**check, "status": "mismatch",
                         "message": f"{check['message']}; invoice number on the document is {invoice_read['invoice_number']}"}
        except RuntimeError as e:
            check = {"status": "unread", "message": str(e)}

    route = clean.get("approval_route")
    if route:
        role = route_rules.first_step(route)
        status = route_rules.STEP_STATUS[role]
    else:                                      # old flow (a recurring bill from before routes)
        role, first = rules.first_approver(clean["entity"])
        status = rules.PENDING_REVIEW if role == "reviewer" else rules.PENDING_FINAL
    row = {
        **clean, "kind": clean.get("kind") or rules.KIND_BILL,
        "invoice_read": invoice_read, "amount_check": check,
        "reference": rules.next_reference([r["reference"] for r in same_entity], clean["entity"], date.today().year),
        "status": status,
        "document_data": base64.b64encode(doc["data"]).decode(), "document_name": doc["name"],
        "document_mime": doc["mime"], "document_hash": hashlib.sha256(doc["data"]).hexdigest(),
        "prepared_by_id": preparer["id"], "prepared_by_email": preparer["email"],
        "prepared_by_name": preparer["name"],
        "resubmitted_from": src["id"] if src else None,
        "recurring_id": recurring["id"] if recurring else None,
    }
    created = db.from_("ap_requests").insert(row).execute().data or []
    if not created:
        return None, ("The request could not be saved — try again", 500)
    req = created[0]
    if src:
        db.from_("ap_requests").update({"resubmitted_as": req["id"]}).eq("id", src["id"]).execute()
        _audit(db, src["id"], "AP_RESUBMITTED", preparer["name"], preparer["id"] or None, ip,
               {"newReference": req["reference"]})
    _audit(db, req["id"], "AP_RECURRING_RAISED" if recurring else "AP_SUBMITTED",
           "Recurring bills job" if recurring else preparer["name"], None if recurring else (preparer["id"] or None), ip,
           {"total": clean["total_amount"], "currency": clean["currency"], "needsFinal": clean["needs_final"],
            "route": route_rules.describe(route) if route else "Reviewer / final approver (old flow)",
            "invoiceCheck": check, **({"po": clean["pr_reference"], "poMatch": clean["po_match"]} if clean.get("pr_id") else {}), **({"template": recurring["id"], "preparer": preparer["name"]} if recurring else {})})
    if route:
        await _start_step(db, req, role, row["prepared_by_name"])
    else:
        await _send_for_approval(db, req, role, first, row["prepared_by_name"])
    return req, None


def approver_rows(db) -> list:
    """The approver lists (AP → Approvers)."""
    return db.from_("ap_approvers").select("*").eq("active", True).execute().data or []


def step_people(db, req: dict, step: str) -> list:
    """Who gets the link for a step of the request's route. 1st Approver: the
    person picked. Reviewer and Finance: everyone on that list for the entity
    not already on the request (a route that named its reviewer keeps them);
    if an admin has since emptied the list, the configured final approver, so
    nothing is stuck."""
    route = req["approval_route"]
    if route.get(step):
        return [route[step]]
    pool = route_rules.step_pool(approver_rows(db), req["entity"], route, step, req.get("prepared_by_email") or "")
    return pool or [APPROVERS["final"]]


def route_pools(db, req: dict) -> dict:
    """Names for the tracker's steps nobody has taken yet."""
    route = req.get("approval_route")
    if not route:
        return {}
    try:
        rows = approver_rows(db)
    except Exception:
        return {}
    return {s: " / ".join(p["name"] for p in route_rules.step_pool(rows, req["entity"], route, s,
                                                                    req.get("prepared_by_email") or ""))
            for s in (route_rules.REVIEWER, route_rules.FINANCE) if s in route["steps"] and not route.get(s)}


async def _start_step(db, req: dict, step: str, by: str) -> list:
    people = step_people(db, req, step)
    for who in people:
        await _send_for_approval(db, req, step, who, by)
    return people


def _withdraw_links(db, request_id: str, keep_id=None) -> None:
    """Other pending links of the request (the rest of the finance pool)."""
    for t in db.from_("ap_approval_tokens").select("id,status").eq("request_id", request_id).execute().data or []:
        if t["status"] == "pending" and str(t["id"]) != str(keep_id):
            db.from_("ap_approval_tokens").update({"status": "superseded", "action_at": _now()}).eq("id", t["id"]).execute()


async def _send_for_approval(db, req: dict, role: str, who: dict, by: str) -> None:
    token = secrets.token_hex(32)
    db.from_("ap_approval_tokens").insert({
        "request_id": req["id"], "token": token, "approver_email": who["email"],
        "approver_name": who["name"], "approver_role": role, "status": "pending",
    }).execute()
    try:
        email_ap_approval(who["email"], who["name"], route_rules.STEP_LABELS.get(role, role),
                          req, f"{APP_URL}/ap/approve/{token}")
        _audit(db, req["id"], "AP_APPROVAL_EMAIL_SENT", by, meta={"to": who["email"], "role": role})
    except Exception as e:
        logger.exception("AP approval email to %s failed for %s", who["email"], req["id"])
        _audit(db, req["id"], "AP_APPROVAL_EMAIL_FAILED", by, meta={"to": who["email"], "role": role, "error": str(e)})


# ─── Approval links ───────────────────────────────────────────────────────────

def _page(title: str, color: str, body: str) -> HTMLResponse:
    return HTMLResponse(f"""<!DOCTYPE html><html><head><meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>{html.escape(title)}</title>
<style>body{{font-family:Inter,sans-serif;padding:32px 16px;background:#f8fafc;color:#111}}
.box{{max-width:620px;margin:0 auto;background:#fff;border-radius:12px;padding:32px;box-shadow:0 4px 24px rgba(0,0,0,.08)}}
h2{{color:{color};margin:0 0 12px}}table{{width:100%;border-collapse:collapse;font-size:14px;margin:12px 0}}
td,th{{padding:6px 4px;border-bottom:1px solid #eef2f7;text-align:left;vertical-align:top}}td.k{{color:#64748b;width:170px}}
.r{{text-align:right}}textarea{{width:100%;box-sizing:border-box;min-height:70px;padding:8px;border:1px solid #cbd5e1;border-radius:8px}}
button{{padding:11px 26px;border:0;border-radius:8px;font-weight:600;font-size:14px;cursor:pointer;margin-right:8px}}
.ok{{background:#16a34a;color:#fff}}.no{{background:#fff;color:#b91c1c;border:1.5px solid #fca5a5}}
p{{color:#475569}}</style></head><body><div class="box"><h2>{html.escape(title)}</h2>{body}</div></body></html>""")


def _token_row(db, token: str) -> dict | None:
    """A bill-approval token (payment-batch tokens are handled in ap_payments)."""
    rows = db.from_("ap_approval_tokens").select("*").eq("token", token).limit(1).execute().data or []
    return rows[0] if rows and rows[0].get("approver_role") != "payment" else None


def _check_html(check: dict | None) -> str:
    if not check:
        return ""
    color = {"match": "#16a34a", "mismatch": "#b91c1c", "claim": "#475569"}.get(check.get("status"), "#b45309")
    return (f"<tr><td class='k'>{'Receipts' if check.get('status') == 'claim' else 'Invoice check'}</td><td style='color:{color};font-weight:600'>"
            f"{html.escape(check.get('message') or '')}</td></tr>")


def _po_html(req: dict) -> str:
    m = req.get("po_match")
    if not req.get("pr_id") or not m:
        return ""
    color = "#16a34a" if m.get("status") == "matched" else "#b91c1c"
    label = "Purchase request" if req.get("kind") == rules.KIND_CLAIM else "Purchase order"
    return (f"<tr><td class='k'>{label}</td><td><b>{html.escape(req.get('pr_reference') or '')}</b> · "
            f"<span style='color:{color};font-weight:600'>{html.escape(m.get('message') or '')}</span></td></tr>")


def _route_html(req: dict) -> str:
    """Approval so far, for the approval pages."""
    e = html.escape
    steps = route_rules.progress(req)
    if not steps:
        return (f"<tr><td class='k'>Reviewed by</td><td>{e(req['reviewer_name'])}</td></tr>"
                if req.get("reviewer_name") else "")
    mark = {"done": "✓", "current": "●", "waiting": "○", "rejected": "✕", "cancelled": "–"}
    cells = " → ".join(f"{mark.get(s['state'], '○')} {e(s['label'])}: {e(s['who'])}" for s in steps)
    return f"<tr><td class='k'>Approval route</td><td>{cells}</td></tr>"


def _summary_html(req: dict) -> str:
    e = html.escape
    ccy = req["currency"]
    lines = "".join(f"<tr><td>{e(l['account_name'])}</td><td>{e(l.get('description') or '')}"
                    + (f" <i>({e(l['tax_name'])})</i>" if l.get("tax_name") else "")
                    + f"</td><td class='r'>{ccy} {float(l['amount']):,.2f}</td></tr>" for l in req["lines"])
    rate = (f"<tr><td class='k'>Exchange rate</td><td>{float(req['exchange_rate']):,.6f} → "
            f"{get_entity_currency(req['entity'])} {float(req['total_base']):,.2f}</td></tr>"
            if req.get("exchange_rate") else "")
    claim = req.get("kind") == rules.KIND_CLAIM
    return (f"<table>"
            f"<tr><td class='k'>Reference</td><td><b>{e(req['reference'])}</b></td></tr>"
            f"<tr><td class='k'>Entity</td><td>{e(req.get('entity_name') or req['entity'])}</td></tr>"
            + (f"<tr><td class='k'>Staff claim</td><td>Repaid to <b>{e(req['vendor_name'])}</b> by bank transfer "
               f"({e(req['invoice_number'])})</td></tr>" if claim else
               f"<tr><td class='k'>Vendor</td><td>{e(req['vendor_name'])}</td></tr>"
               f"<tr><td class='k'>Invoice</td><td>{e(req['invoice_number'])} dated {str(req['invoice_date'])[:10]}, "
               f"due {str(req['due_date'])[:10]}</td></tr>")
            + (f"<tr><td class='k'>Invoice total</td><td>{ccy} {float(req.get('gross_amount') or 0):,.2f} "
               f"(tax {ccy} {float(req.get('tax_total') or 0):,.2f})</td></tr>" if req.get("tax_total") else "")
            + (f"<tr><td class='k'>Withholding tax</td><td>{e(req.get('wht_label') or '')} − {ccy} "
               f"{float(req['wht_amount']):,.2f}</td></tr>" if req.get("wht_amount") else "")
            + f"<tr><td class='k'>{'To repay' if claim else 'Due to vendor'}</td><td><b>{ccy} {float(req['total_amount']):,.2f}</b></td></tr>{rate}"
            + _check_html(req.get("amount_check")) + _po_html(req) +
            f"<tr><td class='k'>Fund type</td><td>{e(AP_FUND_TYPES.get(req['fund_type'], req['fund_type']))}</td></tr>"
            f"<tr><td class='k'>Purpose</td><td>{e(req['business_purpose'])}</td></tr>"
            + ("" if claim else
               f"<tr><td class='k'>Contract on file</td><td>{e(req.get('contract_on_file') or '')}</td></tr>"
               f"<tr><td class='k'>Registration form</td><td>{e(req.get('vendor_registration') or '')}</td></tr>")
            + f"<tr><td class='k'>Prepared by</td><td>{e(req.get('prepared_by_name') or '')}</td></tr>"
            + (f"<tr><td class='k'>Reporting tags</td><td>{e(' · '.join(t['tag_name'] + ': ' + t['option_name'] for t in req['tags']))}</td></tr>"
               if req.get("tags") else "")
            + _route_html(req)
            + f"</table><table><tr><th>Account</th><th>Description</th><th class='r'>Amount</th></tr>{lines}</table>")


@router.get("/ap/approve/{token}")
async def ap_approval_page(token: str):
    db = _db()
    tok = _token_row(db, token)
    if not tok:
        return _page("Link not valid", "#b91c1c", "<p>This approval link is invalid.</p>")
    if tok["status"] != "pending":
        return _page("Already actioned", "#6366f1", f"<p>This link was already used ({html.escape(tok['status'])}).</p>")
    req = _get_request(db, tok["request_id"])
    doc = f"<p><a href='{APP_URL}/ap/approve/{token}/invoice' target='_blank'>Open the vendor invoice</a></p>"
    form = (f"<form method='post' action='/ap/approve/{token}'>"
            f"<p>Comment (required to reject):</p><textarea name='comment'></textarea><p>"
            f"<button class='ok' name='action' value='approve'>Approve</button>"
            f"<button class='no' name='action' value='reject'>Reject</button></p></form>")
    role = route_rules.STEP_LABELS.get(tok["approver_role"], tok["approver_role"])
    return _page(f"AP approval — {role}", "#111", _summary_html(req) + doc + form)


@router.get("/ap/approve/{token}/invoice")
async def ap_approval_invoice(token: str):
    db = _db()
    tok = _token_row(db, token)
    if not tok:
        raise HTTPException(404)
    req = _get_request(db, tok["request_id"])
    return _document_response(req)


def _document_response(req: dict) -> Response:
    if not req.get("document_data"):
        raise HTTPException(404, "No invoice attached")
    name = (req.get("document_name") or "invoice").replace('"', "")
    return Response(base64.b64decode(req["document_data"]), media_type=req.get("document_mime") or "application/pdf",
                    headers={"Content-Disposition": f'inline; filename="{name}"'})


@router.get("/api/ap/requests/{request_id}/invoice")
async def ap_invoice(request: Request, request_id: str):
    user = get_current_user(request)
    req = _get_request(_db(), request_id)
    if not _can_see(user, req):
        raise HTTPException(404)
    return _document_response(req)


@router.get("/api/ap/requests/{request_id}/audit.pdf")
async def ap_audit_pdf(request: Request, request_id: str):
    from app.services.pdf import build_ap_request_pdf
    user = get_current_user(request)
    db = _db()
    req = _get_request(db, request_id)
    if not _can_see(user, req):
        raise HTTPException(404)
    logs = sorted(db.from_("ap_audit_log").select("*").eq("request_id", request_id).execute().data or [],
                  key=lambda e: str(e.get("created_at")))
    batch = None
    if req.get("payment_batch_id"):
        batch = (db.from_("ap_payment_batches").select("*").eq("id", req["payment_batch_id"]).execute().data or [None])[0]
    pdf = build_ap_request_pdf(req, logs, batch)
    return Response(pdf, media_type="application/pdf",
                    headers={"Content-Disposition": f'inline; filename="{req["reference"]}_audit.pdf"'})


@router.post("/ap/approve/{token}")
async def ap_approval_action(request: Request, token: str, action: str = Form(""), comment: str = Form("")):
    db = _db()
    tok = _token_row(db, token)
    if not tok:
        return _page("Link not valid", "#b91c1c", "<p>This approval link is invalid.</p>")
    if tok["status"] != "pending":
        return _page("Already actioned", "#6366f1", f"<p>This link was already used ({html.escape(tok['status'])}).</p>")
    req = _get_request(db, tok["request_id"])
    expected = route_rules.STEP_STATUS.get(tok["approver_role"])
    if req["status"] != expected:
        return _page("Not awaiting you", "#6366f1",
                     f"<p>{html.escape(req['reference'])} is no longer waiting for this approval "
                     f"({html.escape(STATUS_LABELS.get(req['status'], (req['status'],))[0])}).</p>")
    who, role, now, ip = tok["approver_name"], tok["approver_role"], _now(), _ip(request)
    comment = " ".join((comment or "").split())

    if action == "reject":
        if not comment:
            return _page("Comment needed", "#b91c1c", "<p>Go back and say why you are rejecting it.</p>")
        db.from_("ap_approval_tokens").update({"status": "rejected", "action_at": now}).eq("id", tok["id"]).execute()
        _withdraw_links(db, req["id"], keep_id=tok["id"])
        db.from_("ap_requests").update({"status": rules.REJECTED, "rejected_at": now,
                                        "rejection_reason": f"{who}: {comment}"}).eq("id", req["id"]).execute()
        _audit(db, req["id"], "AP_REJECTED", who, ip=ip, meta={"role": role, "comment": comment})
        _notify_preparer(db, req, f"Rejected by {who}", f"Reason: {comment}")
        return _page("Rejected", "#b91c1c", f"<p>{html.escape(req['reference'])} was rejected. The preparer has been told.</p>")
    if action != "approve":
        return _page("Choose an action", "#b91c1c", "<p>Press Approve or Reject.</p>")

    db.from_("ap_approval_tokens").update({"status": "approved", "action_at": now}).eq("id", tok["id"]).execute()
    _audit(db, req["id"], f"AP_{role.upper()}_APPROVED", who, ip=ip, meta={"comment": comment} if comment else None)

    route = req.get("approval_route")
    if route:
        name_f, at_f = route_rules.STEP_FIELDS[role]
        upd = {name_f: who, at_f: now}
        if role == route_rules.REVIEWER:       # who reviewed: kept off the later steps
            route = {**route, role: {"name": who, "email": tok["approver_email"]}}
            upd["approval_route"] = route
            _withdraw_links(db, req["id"], keep_id=tok["id"])
        nxt = route_rules.next_step(route, role)
        if nxt:
            db.from_("ap_requests").update({**upd, "status": route_rules.STEP_STATUS[nxt]}).eq("id", req["id"]).execute()
            people = await _start_step(db, {**req, **upd}, nxt, who)
            names = " / ".join(p["name"] for p in people)
            return _page("Approved", "#16a34a", f"<p>Thank you. {html.escape(req['reference'])} has gone to "
                                                f"{html.escape(names)} for {route_rules.STEP_LABELS[nxt].lower()}.</p>")
        _withdraw_links(db, req["id"], keep_id=tok["id"])
    elif role == "reviewer":
        upd = {"reviewer_name": who, "reviewed_at": now}
        if req.get("needs_final"):
            db.from_("ap_requests").update({**upd, "status": rules.PENDING_FINAL}).eq("id", req["id"]).execute()
            await _send_for_approval(db, {**req, **upd}, "final", APPROVERS["final"], who)
            return _page("Approved", "#16a34a", f"<p>Thank you. {html.escape(req['reference'])} has gone to "
                                                f"{html.escape(APPROVERS['final']['name'])} for final approval.</p>")
        upd["approved_at"] = now            # within the limit: the reviewer's approval is final
    else:
        upd = {"final_approver_name": who, "approved_at": now}
    db.from_("ap_requests").update(upd).eq("id", req["id"]).execute()
    req = {**req, **upd}
    if req.get("kind") == rules.KIND_ADVANCE:
        db.from_("ap_requests").update({"status": rules.ADVANCE_APPROVED}).eq("id", req["id"]).execute()
        _audit(db, req["id"], "AP_ADVANCE_APPROVED", who)
        _notify_preparer(db, req, "Advance approved", "Finance can now schedule the advance for payment.")
        return _page("Approved", "#16a34a", f"<p>{html.escape(req['reference'])} is approved. Finance will "
                                            f"schedule the advance for payment.</p>")
    result = await post_bill(db, req, who)
    if result["ok"]:
        return _page("Approved", "#16a34a", f"<p>{html.escape(req['reference'])} is approved and Bill "
                                            f"{html.escape(result['bill_number'] or '')} was created in Zoho.</p>")
    return _page("Approved — Zoho bill not created", "#b45309",
                 f"<p>Your approval is recorded, but Zoho refused the bill: {html.escape(result['error'])}. "
                 f"Finance can retry it from the request in APEX.</p>")


# ─── Zoho bill ────────────────────────────────────────────────────────────────

async def post_bill(db, req: dict, by: str) -> dict:
    """Create the Open Bill for an approved request and attach the invoice.
    Never creates a second bill for a request that already has one."""
    if req.get("zoho_bill_id"):
        return {"ok": True, "bill_id": req["zoho_bill_id"], "bill_number": req.get("zoho_bill_number")}
    now = _now()
    try:
        payload = rules.bill_payload(req)
        try:
            bill = await create_bill(req["zoho_org_id"], payload)
        except Exception as e:
            if "purchaseorder_ids" not in payload:
                raise
            # Zoho refused the link to the PO: create the bill without it, and say so.
            _audit(db, req["id"], "AP_ZOHO_PO_LINK_FAILED", by, meta={"error": str(e), "po": req.get("pr_reference")})
            payload.pop("purchaseorder_ids")
            bill = await create_bill(req["zoho_org_id"], payload)
    except Exception as e:
        db.from_("ap_requests").update({"status": rules.BILL_FAILED, "zoho_bill_error": str(e),
                                        "zoho_bill_at": now}).eq("id", req["id"]).execute()
        _audit(db, req["id"], "AP_ZOHO_BILL_FAILED", by, meta={"error": str(e)})
        return {"ok": False, "error": str(e)}
    bill_id, number = bill.get("bill_id", ""), bill.get("bill_number", "")
    zoho_total = float(bill["total"]) if bill.get("total") not in (None, "") else float(req["total_amount"])
    db.from_("ap_requests").update({"status": rules.BILL_CREATED, "zoho_bill_id": bill_id,
                                    "zoho_bill_number": number, "zoho_bill_error": None,
                                    "zoho_bill_total": zoho_total, "zoho_bill_at": now}).eq("id", req["id"]).execute()
    if abs(zoho_total - float(req["total_amount"])) > 0.05:
        _audit(db, req["id"], "AP_ZOHO_TOTAL_DIFFERS", by,
               meta={"apex": float(req["total_amount"]), "zoho": zoho_total,
                     "note": "Payments use Zoho's total (tax rounding)"})
    _audit(db, req["id"], "AP_ZOHO_BILL_CREATED", by, meta={"billId": bill_id, "billNumber": number,
                                                           "status": bill.get("status")})
    await attach_invoice(db, req, bill_id, by)
    if req.get("pr_id"):
        from app.routers.ap_pr import close_if_fully_billed
        close_if_fully_billed(db, req["pr_id"], by)
    _notify_preparer(db, req, f"Approved — Zoho Bill {number} created",
                     f"Bill {number} is open in Zoho for {req['vendor_name']}.")
    return {"ok": True, "bill_id": bill_id, "bill_number": number}


async def attach_invoice(db, req: dict, bill_id: str, by: str) -> str:
    """Attach the vendor's invoice to the Zoho bill → "" or the error. A
    failure doesn't undo the bill: finance can retry from the request page."""
    try:
        full = req if req.get("document_data") else _get_request(db, req["id"])
        if not full.get("document_data"):
            raise RuntimeError("APEX has no invoice file for this request")
        await attach_bill_document(req["zoho_org_id"], bill_id, base64.b64decode(full["document_data"]),
                                   full.get("document_name") or "invoice.pdf", full.get("document_mime") or "application/pdf")
        _audit(db, req["id"], "AP_ZOHO_INVOICE_ATTACHED", by, meta={"billId": bill_id})
        return ""
    except Exception as e:
        logger.exception("Attaching the invoice to bill %s failed", bill_id)
        _audit(db, req["id"], "AP_ZOHO_INVOICE_ATTACH_FAILED", by, meta={"billId": bill_id, "error": str(e)})
        return str(e)


def _notify_preparer(db, req: dict, title: str, body: str) -> None:
    to = req.get("prepared_by_email")
    if not to:
        return
    try:
        email_ap_outcome(to, req, title, body)
    except Exception as e:
        logger.exception("AP outcome email failed for %s", req["id"])
        _audit(db, req["id"], "AP_OUTCOME_EMAIL_FAILED", "System", meta={"to": to, "error": str(e)})


@router.post("/api/ap/requests/{request_id}/retry-bill")
async def ap_retry_bill(request: Request, request_id: str):
    user = get_current_user(request)
    if user.get("role") not in FINANCE_ROLES:
        raise HTTPException(403, "Only finance can retry a Zoho bill")
    db = _db()
    req = _get_request(db, request_id)
    if req["status"] != rules.BILL_FAILED:
        return JSONResponse({"error": "Only an approved request whose Zoho bill failed can be retried"}, status_code=409)
    result = await post_bill(db, req, user.get("name") or user.get("email", ""))
    return JSONResponse(result, status_code=200 if result["ok"] else 502)


@router.post("/api/ap/requests/{request_id}/attach-invoice")
async def ap_attach_invoice(request: Request, request_id: str):
    """Finance: attach the invoice to the Zoho bill again (after Zoho refused it)."""
    user = get_current_user(request)
    if user.get("role") not in FINANCE_ROLES:
        raise HTTPException(403, "Only finance can attach the invoice in Zoho")
    db = _db()
    req = _get_request(db, request_id)
    if not req.get("zoho_bill_id") or req["status"] == rules.DELETED:
        return JSONResponse({"error": "This request has no bill in Zoho"}, status_code=409)
    err = await attach_invoice(db, req, req["zoho_bill_id"], user.get("name") or user.get("email", ""))
    return JSONResponse({"ok": True} if not err else {"error": f"Zoho refused the invoice: {err}"},
                        status_code=200 if not err else 502)


def delete_block(db, req: dict) -> str:
    """Why an admin can't delete this request ("" when they can)."""
    if req["status"] == rules.DELETED:
        return "It is already deleted"
    if req["status"] == rules.PAID or float(req.get("amount_paid") or 0) > 0:
        return "It has been paid: reverse the payment in Zoho first"
    if req.get("payment_batch_id"):
        return "It is in a payment batch: take it out of the batch first"
    return ""


@router.post("/api/ap/requests/{request_id}/delete")
async def ap_delete(request: Request, request_id: str):
    """Admin: remove a dummy / trial request. Its Zoho bill is deleted first;
    if Zoho refuses, nothing changes in APEX. The record stays (status Deleted)
    with its audit trail."""
    user = get_current_user(request)
    if user.get("role") != "admin":
        raise HTTPException(403, "Only an admin can delete a request")
    db = _db()
    req = _get_request(db, request_id)
    block = delete_block(db, req)
    if block:
        return JSONResponse({"error": f"{req['reference']} can't be deleted: {block}"}, status_code=409)
    by = user.get("name") or user.get("email", "")
    zoho = {}
    if req.get("zoho_bill_id"):
        try:
            zoho = await delete_bill(req["zoho_org_id"], req["zoho_bill_id"])
        except Exception as e:
            return JSONResponse({"error": f"Zoho refused to delete bill {req.get('zoho_bill_number') or ''}: {e}. "
                                          "Nothing was changed in APEX."}, status_code=502)
    db.from_("ap_requests").update({"status": rules.DELETED}).eq("id", request_id).execute()
    for t in db.from_("ap_approval_tokens").select("id,status").eq("request_id", request_id).execute().data or []:
        if t["status"] == "pending":
            db.from_("ap_approval_tokens").update({"status": "superseded", "action_at": _now()}).eq("id", t["id"]).execute()
    for t in db.from_("ap_recurring").select("id,active").eq("source_request_id", request_id).execute().data or []:
        if t.get("active"):
            db.from_("ap_recurring").update({"active": False, "deactivated_by": by,
                                             "deactivated_at": _now()}).eq("id", t["id"]).execute()
    _audit(db, request_id, "AP_DELETED", by, user.get("id"), _ip(request),
           meta={"was": req["status"], "zohoBillId": req.get("zoho_bill_id"),
                 "zohoBillNumber": req.get("zoho_bill_number"), "zohoMissing": bool(zoho.get("missing"))})
    if req.get("pr_id"):
        from app.routers.ap_pr import reopen_if_underbilled
        reopen_if_underbilled(db, req["pr_id"], by)
    return JSONResponse({"ok": True})


@router.post("/api/ap/requests/{request_id}/cancel")
async def ap_cancel(request: Request, request_id: str):
    user = get_current_user(request)
    db = _db()
    req = _get_request(db, request_id)
    if not _can_see(user, req) or (str(req.get("prepared_by_id")) != str(user.get("id")) and user.get("role") != "admin"):
        raise HTTPException(403, "Only the preparer or an admin can cancel it")
    if req["status"] not in rules.PENDING_STATUSES:
        return JSONResponse({"error": "Only a request still waiting for approval can be cancelled"}, status_code=409)
    db.from_("ap_requests").update({"status": rules.CANCELLED}).eq("id", request_id).execute()
    for t in db.from_("ap_approval_tokens").select("id,status").eq("request_id", request_id).execute().data or []:
        if t["status"] == "pending":
            db.from_("ap_approval_tokens").update({"status": "superseded", "action_at": _now()}).eq("id", t["id"]).execute()
    _audit(db, request_id, "AP_CANCELLED", user.get("name") or user.get("email", ""), user.get("id"), _ip(request))
    return JSONResponse({"ok": True})
