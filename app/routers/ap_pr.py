"""Purchase requests: PR → approval route → Purchase Order in Zoho.

The requester picks the Reviewer and the 1st Approver; then Finance Approval
(app/services/ap_route.py).

Rules live in app/services/ap_pr.py. Approval works like vendor bills
(app/routers/ap.py): a one-time link per approver that only shows the PR, and
an Approve / Reject button press. On final approval APEX creates the PO in
Zoho (issued: marked Open, quotations attached); with no vendor on the PR,
finance chooses one and issues the PO from the PR page.

Bills are raised against the PO from the normal bill form (pr_id); the
check against the PO and the lighter approval are in ap.py / ap_pr rules.
"""
import base64
import hashlib
import html
import json
import logging
import secrets
from datetime import date, datetime, timezone

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.templating import Jinja2Templates

from app.config import (APP_URL, APPROVERS, AP_FUND_TYPES, AP_PR_DEPARTMENTS, AP_PR_QUOTE_BANDS, COUNTRY_TIMEZONES, ORGS,
                        TEMPLATES_DIR, get_entity_country, get_entity_currency)
from app.deps import get_current_user
from app.routers.ap import (AP_CREATE_ROLES, FINANCE_ROLES, _db, _ip, _org_id, _page, _taxes_and_tags,
                            approver_rows, route_pools, step_people)
from app.services import ap as bills
from app.services import ap_pr as rules
from app.services import ap_route as route_rules
from app.services.email import email_pr_approval, email_pr_outcome
from app.services.zoho import (attach_purchase_order_document, create_purchase_order, delete_purchase_order,
                               fetch_accounts, fetch_vendors, mark_purchase_order_open)

logger = logging.getLogger("hexa.ap_pr")
router = APIRouter()
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

LIST_COLS = ("id,reference,entity,title,vendor_name,currency,total_amount,needed_by,status,"
             "prepared_by_id,prepared_by_name,created_at,zoho_po_number,department")


def local_today(entity: str) -> date:
    """Today where the entity is (the MMDD in its PR number)."""
    from zoneinfo import ZoneInfo
    tz = COUNTRY_TIMEZONES.get(get_entity_country(entity))
    return datetime.now(ZoneInfo(tz)).date() if tz else date.today()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _who(user: dict) -> str:
    return user.get("name") or user.get("email", "")


def _audit(db, pr_id: str, event: str, by: str, user_id=None, ip=None, meta=None) -> None:
    try:
        db.from_("ap_audit_log").insert({
            "request_id": None, "pr_id": pr_id, "event_type": event, "performed_by": by,
            "user_id": str(user_id) if user_id else None, "ip_address": ip, "metadata": meta,
        }).execute()
    except Exception:
        logger.exception("PR audit log write failed (%s, %s)", pr_id, event)


def _get_pr(db, pr_id: str) -> dict:
    rows = db.from_("ap_purchase_requests").select("*").eq("id", pr_id).limit(1).execute().data or []
    if not rows:
        raise HTTPException(404, "Purchase request not found")
    return rows[0]


def _can_see(user: dict, pr: dict) -> bool:
    return user.get("role") != "ap_preparer" or str(pr.get("prepared_by_id")) == str(user.get("id"))


def _public(pr: dict) -> dict:
    """The PR without file contents (for pages and JSON)."""
    out = {k: v for k, v in pr.items() if k != "documents"}
    out["documents"] = [{k: v for k, v in d.items() if k != "data"} for d in pr.get("documents") or []]
    return out


def _bills_for(db, pr_id: str) -> list:
    return db.from_("ap_requests").select(
        "id,reference,kind,vendor_name,invoice_number,status,gross_amount,total_amount,currency,zoho_bill_number,pr_id,"
        "po_match,created_at").eq("pr_id", pr_id).order("created_at").execute().data or []


def _render(request: Request, name: str, ctx: dict):
    ctx = {"request": request, "section": "ap_pr", "fund_types": AP_FUND_TYPES, "departments": AP_PR_DEPARTMENTS,
           "pr_labels": rules.STATUS_LABELS, **ctx}
    if request.headers.get("HX-Request"):
        return templates.TemplateResponse(request, f"ap/{name}.html", ctx)
    return templates.TemplateResponse(request, f"ap/{name}_page.html", ctx)


# ─── Pages ────────────────────────────────────────────────────────────────────

def _select_prs(db, cols: str, status: str = "", order: bool = False) -> list:
    """PR rows with payment_mode when the column exists (db/ap_pr_claims.sql),
    so the list keeps working on a database where it hasn't been added yet."""
    for extra in (",payment_mode", ""):
        q = db.from_("ap_purchase_requests").select(cols + extra)
        if status:
            q = q.eq("status", status)
        if order:
            q = q.order("created_at", desc=True).limit(300)
        try:
            return q.execute().data or []
        except Exception as e:
            if not extra or "payment_mode" not in str(e):
                raise
    return []


def list_rows(db, user: dict, status: str = "") -> list:
    return [{**r, "label": rules.status_label(r)} for r in _select_prs(db, LIST_COLS, status, order=True)
            if _can_see(user, r) and (status or r["status"] != rules.DELETED)]


def detail_stamp(db, pr: dict) -> str:
    from app.routers.ap import live_stamp
    events = db.from_("ap_audit_log").select("id").eq("pr_id", pr["id"]).execute().data or []
    linked = [(b["id"], b["status"]) for b in _bills_for(db, pr["id"])]
    return live_stamp(pr["status"], len(events), linked)


@router.get("/ap/pr")
async def pr_list(request: Request, status: str = ""):
    from app.routers.ap import list_stamp
    user = get_current_user(request)
    db = _db()
    rows = list_rows(db, user, status)
    from app.routers import ap_drafts
    return _render(request, "pr_list", {"user": user, "rows": rows, "status": status, "live_stamp": list_stamp(rows),
                                        "drafts": ap_drafts.my_drafts(db, user, "pr"), "draft_kind": "pr",
                                     "others_drafts": ap_drafts.others_drafts(db, user, "pr"),
                                        "live_url": f"/api/ap/live?what=prs&status={status}",
                                        "live_page": f"/ap/pr?status={status}" if status else "/ap/pr"})


COUNTRY_NAMES = {"MY": "Malaysia", "SG": "Singapore", "PH": "Philippines", "ID": "Indonesia", "NP": "Nepal",
                 "MM": "Myanmar"}
EXPORT_HEADERS = ["No.", "Tracking Number", "Date Submitted", "Entity", "Country", "Requestor Name", "Department",
                  "Item / Description", "Quantity", "Currency", "Estimated Cost", "Status", "Notes", "Vendor", "Zoho PO"]


def export_rows(rows: list) -> list:
    """PRs as rows in the old Google Sheet tracker's columns (oldest first)."""
    out = []
    for r in sorted(rows, key=lambda r: str(r.get("created_at") or "")):
        m = rules._TRACKING_RE.match(str(r["reference"]))
        out.append([int(m.group(1)) if m else None, r["reference"], str(r.get("created_at") or "")[:10], r["entity"],
                    COUNTRY_NAMES.get(get_entity_country(r["entity"]), ""), r.get("prepared_by_name") or "",
                    r.get("department") or "", r.get("title") or "",
                    sum(float(l.get("quantity") or 0) for l in r.get("lines") or []) or None,
                    r.get("currency") or "", float(r.get("total_amount") or 0),
                    rules.STATUS_LABELS.get(r["status"], (r["status"],))[0], r.get("business_purpose") or "",
                    r.get("vendor_name") or "", r.get("zoho_po_number") or ""])
    return out


@router.get("/api/ap/pr/export.xlsx")
async def pr_export(request: Request, status: str = ""):
    """The PR list as Excel, in the columns of the Google Sheet APEX replaced."""
    import io
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    user = get_current_user(request)
    db = _db()
    rows = [r for r in _select_prs(db, LIST_COLS + ",lines,business_purpose", status)
            if _can_see(user, r) and (status or r["status"] != rules.DELETED)]
    wb = Workbook()
    ws = wb.active
    ws.title = "PR Tracker"
    ws.append(EXPORT_HEADERS)
    for c in ws[1]:
        c.font, c.fill = Font(bold=True), PatternFill("solid", fgColor="EDE9FE")
    for row in export_rows(rows):
        ws.append(row)
    for cell in ws["K"][1:]:
        cell.number_format = "#,##0.00"
    for col, width in zip("ABCDEFGHIJKLMNO", (6, 22, 13, 11, 12, 20, 16, 40, 9, 9, 15, 24, 50, 28, 14)):
        ws.column_dimensions[col].width = width
    ws.freeze_panes = "A2"
    buf = io.BytesIO()
    wb.save(buf)
    name = f"PR Tracker {date.today():%Y-%m-%d}.xlsx"
    return Response(buf.getvalue(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


@router.get("/ap/pr/new")
async def pr_new(request: Request, draft: str = ""):
    user = get_current_user(request)
    if user.get("role") not in AP_CREATE_ROLES:
        raise HTTPException(403, "Your role can't raise purchase requests")
    draft_ctx = None
    if draft:
        from app.routers import ap_drafts
        d = ap_drafts.get_draft(_db(), draft, user, "pr")
        draft_ctx = {"id": d["id"], "label": d.get("label") or "", "fields": ap_drafts.fields_of(d),
                     "files": ap_drafts.files_meta(d), "updated_at": d.get("updated_at") or d.get("created_at")}
    bands = sorted(((float(a), int(n)) for a, n in AP_PR_QUOTE_BANDS), key=lambda b: b[0])
    currencies = sorted({get_entity_currency(c) for c in ORGS} | {"USD", "EUR", "GBP", "SGD", "MYR", "AUD"})
    return _render(request, "pr_new", {"user": user, "orgs": ORGS, "quote_bands": bands,
                                       "base_by_entity": {c: get_entity_currency(c) for c in ORGS},
                                       "currencies": currencies, "draft": draft_ctx})


@router.get("/ap/pr/{pr_id}")
async def pr_detail(request: Request, pr_id: str):
    user = get_current_user(request)
    db = _db()
    pr = _get_pr(db, pr_id)
    if not _can_see(user, pr):
        raise HTTPException(404, "Purchase request not found")
    log = db.from_("ap_audit_log").select("*").eq("pr_id", pr_id).order("created_at").execute().data or []
    linked = _bills_for(db, pr_id)
    billed = rules.billed_against(pr_id, linked)
    return _render(request, "pr_detail", {
        "user": user, "pr": _public(pr), "log": log, "bills": linked, "billed": billed,
        "pr_lab": rules.status_label(pr), "claim_pr": rules.is_claim_pr(pr),
        "left": rules.remaining(pr, billed), "base_currency": get_entity_currency(pr["entity"]),
        "is_finance": user.get("role") in FINANCE_ROLES, "bill_labels": _bill_labels(),
        "route": route_rules.progress(pr, route_pools(db, pr)),
        "delete_block": delete_block(pr, linked),
        "live_stamp": detail_stamp(db, pr), "live_url": f"/api/ap/live?what=pr&id={pr['id']}",
        "live_page": f"/ap/pr/{pr['id']}",
        "can_bill": route_rules.may_bill_po(approver_rows(db), pr["entity"], user)})


@router.get("/api/ap/pr/{pr_id}/pdf")
async def pr_pdf(request: Request, pr_id: str):
    """The PR as a PDF: request, items, approvals, PO, bills and audit trail."""
    from app.services.pr_pdf import build_pr_pdf
    user = get_current_user(request)
    db = _db()
    pr = _get_pr(db, pr_id)
    if not _can_see(user, pr):
        raise HTTPException(404, "Purchase request not found")
    log = db.from_("ap_audit_log").select("*").eq("pr_id", pr_id).order("created_at").execute().data or []
    log.sort(key=lambda e: str(e.get("created_at") or ""))
    linked = _bills_for(db, pr_id)
    billed = rules.billed_against(pr_id, linked)
    pdf = build_pr_pdf(_public(pr), route_rules.progress(pr, route_pools(db, pr)), linked, billed,
                       rules.remaining(pr, billed), log,
                       fund_label=AP_FUND_TYPES.get(pr.get("fund_type"), pr.get("fund_type") or ""),
                       base_currency=get_entity_currency(pr["entity"]), bill_labels=_bill_labels(),
                       tz_name=COUNTRY_TIMEZONES.get(get_entity_country(pr["entity"])))
    name = "".join(c for c in str(pr.get("reference") or "PR") if c.isalnum() or c in "-_")
    return Response(pdf, media_type="application/pdf", headers={"Content-Disposition": f'attachment; filename="{name}.pdf"'})


def _bill_labels() -> dict:
    from app.routers.ap import STATUS_LABELS
    return STATUS_LABELS


# ─── Create ───────────────────────────────────────────────────────────────────

@router.post("/api/ap/pr")
async def pr_create(request: Request):
    user = get_current_user(request)
    if user.get("role") not in AP_CREATE_ROLES:
        return JSONResponse({"errors": ["Your role can't raise purchase requests"]}, status_code=403)
    form = await request.form()
    try:
        lines = json.loads(form.get("lines") or "[]")
        tags = json.loads(form.get("tags") or "[]")
        assert isinstance(lines, list) and isinstance(tags, list)
    except (ValueError, AssertionError):
        return JSONResponse({"errors": ["The items could not be read"]}, status_code=422)
    docs = []
    if str(form.get("files_from_draft") or "") == "1" and form.get("draft_id"):
        # The page kept the files on the user's own draft one by one (over
        # Vercel's 4.5 MB request limit together); take them from there.
        from app.routers import ap_drafts
        d = ap_drafts.get_draft(_db(), str(form.get("draft_id")), user, "pr")
        docs = [{"data": base64.b64decode(x["data"]), "name": x.get("name") or "quotation.pdf",
                 "mime": (x.get("mime") or "").lower()} for x in d.get("documents") or []]
    for f in form.getlist("documents"):
        if getattr(f, "filename", None):
            docs.append({"data": await f.read(), "name": f.filename, "mime": (f.content_type or "").lower()})

    entity = str(form.get("entity") or "").upper()
    org = ORGS.get(entity)
    vendors, accounts, taxes, tag_defs = [], [], [], []
    if org:
        try:
            vendors = (await fetch_vendors(org["id"])
                       if form.get("vendor_id") and form.get("payment_mode") != rules.PAY_CLAIM else [])
            accounts = await fetch_accounts(org["id"])
        except Exception as e:
            return JSONResponse({"errors": [f"Could not check the vendor and accounts in Zoho: {e}"]}, status_code=502)
        if any(isinstance(l, dict) and l.get("tax_id") for l in lines) or tags:
            taxes, tag_defs, warn = await _taxes_and_tags(org["id"])
            if warn:
                return JSONResponse({"errors": warn}, status_code=502)

    clean, errors = rules.validate_pr(
        {k: form.get(k) for k in ("entity", "title", "vendor_id", "payment_mode", "currency", "needed_by", "fund_type",
                                  "department", "business_purpose", "exchange_rate", "single_source_reason")}
        | {"lines": lines, "tags": tags},
        vendors=vendors, accounts=accounts, today=date.today(), documents=docs, taxes=taxes, tags=tag_defs)
    if errors:
        return JSONResponse({"errors": errors}, status_code=422)

    db = _db()
    route, errors = route_rules.build(approver_rows(db), clean["entity"], user.get("email", ""),
                                      approver_id=str(form.get("approver_id") or ""),
                                      reviewer_id=str(form.get("reviewer_id") or ""))
    if errors:
        return JSONResponse({"errors": errors}, status_code=422)
    role = route_rules.first_step(route)
    row = {
        **clean, "approval_route": route, "needs_final": True,
        "status": route_rules.STEP_STATUS[role],
        "documents": [{"name": d["name"], "mime": d["mime"], "size": len(d["data"]),
                       "hash": hashlib.sha256(d["data"]).hexdigest(),
                       "data": base64.b64encode(d["data"]).decode()} for d in docs],
        "prepared_by_id": str(user.get("id") or ""), "prepared_by_email": user.get("email", ""),
        "prepared_by_name": _who(user),
    }
    if not rules.is_claim_pr(row):
        row.pop("payment_mode", None)          # a PO purchase needs no column (works before db/ap_pr_claims.sql)
    created = []
    for attempt in range(3):          # two PRs submitted at once may draw the same number: take the next
        refs = [r["reference"] for r in db.from_("ap_purchase_requests").select("reference").execute().data or []]
        row["reference"] = rules.next_reference(refs, clean["entity"], local_today(clean["entity"]))
        try:
            created = db.from_("ap_purchase_requests").insert(row).execute().data or []
            break
        except Exception as e:
            if "payment_mode" in str(e):
                return JSONResponse({"errors": ["Purchase requests for staff claims are not set up yet: "
                                                "run db/ap_pr_claims.sql on the database"]}, status_code=503)
            if attempt == 2:
                raise
            logger.warning("PR number %s was taken, trying the next one", row["reference"])
    if not created:
        return JSONResponse({"errors": ["The request could not be saved — try again"]}, status_code=500)
    pr = created[0]
    _audit(db, pr["id"], "PR_SUBMITTED", _who(user), user.get("id"), _ip(request),
           {"total": clean["total_amount"], "currency": clean["currency"], "needsFinal": clean["needs_final"],
            "quotes": len(docs), "quotesRequired": clean["quotes_required"], "route": route_rules.describe(route)})
    await _start_step(db, pr, role, _who(user))
    from app.routers import ap_drafts
    ap_drafts.consume(db, str(form.get("draft_id") or ""), user)
    return JSONResponse({"ok": True, "id": pr["id"], "reference": pr["reference"]})


async def _start_step(db, pr: dict, step: str, by: str) -> list:
    people = step_people(db, pr, step)
    for who in people:
        await _send_for_approval(db, pr, step, who, by)
    return people


def _withdraw_links(db, pr_id: str, keep_id=None) -> None:
    for t in db.from_("ap_pr_approval_tokens").select("id,status").eq("pr_id", pr_id).execute().data or []:
        if t["status"] == "pending" and str(t["id"]) != str(keep_id):
            db.from_("ap_pr_approval_tokens").update({"status": "superseded", "action_at": _now()}).eq("id", t["id"]).execute()


async def _send_for_approval(db, pr: dict, role: str, who: dict, by: str) -> None:
    token = secrets.token_hex(32)
    db.from_("ap_pr_approval_tokens").insert({
        "pr_id": pr["id"], "token": token, "approver_email": who["email"], "approver_name": who["name"],
        "approver_role": role, "status": "pending"}).execute()
    try:
        email_pr_approval(who["email"], who["name"], route_rules.STEP_LABELS.get(role, role),
                          pr, f"{APP_URL}/ap/pr-approve/{token}")
        _audit(db, pr["id"], "PR_APPROVAL_EMAIL_SENT", by, meta={"to": who["email"], "role": role})
    except Exception as e:
        logger.exception("PR approval email to %s failed for %s", who["email"], pr["id"])
        _audit(db, pr["id"], "PR_APPROVAL_EMAIL_FAILED", by, meta={"to": who["email"], "role": role, "error": str(e)})


def _notify(db, pr: dict, title: str, body: str) -> None:
    if not pr.get("prepared_by_email"):
        return
    try:
        email_pr_outcome(pr["prepared_by_email"], pr, title, body)
    except Exception as e:
        logger.exception("PR outcome email failed for %s", pr["id"])
        _audit(db, pr["id"], "PR_OUTCOME_EMAIL_FAILED", "System", meta={"error": str(e)})


# ─── Documents ────────────────────────────────────────────────────────────────

def _doc_response(pr: dict, index: int) -> Response:
    docs = pr.get("documents") or []
    if not 0 <= index < len(docs):
        raise HTTPException(404, "No such file")
    d = docs[index]
    name = (d.get("name") or "quotation").replace('"', "")
    return Response(base64.b64decode(d["data"]), media_type=d.get("mime") or "application/pdf",
                    headers={"Content-Disposition": f'inline; filename="{name}"'})


@router.get("/api/ap/pr/{pr_id}/documents/{index}")
async def pr_document(request: Request, pr_id: str, index: int):
    user = get_current_user(request)
    pr = _get_pr(_db(), pr_id)
    if not _can_see(user, pr):
        raise HTTPException(404)
    return _doc_response(pr, index)


# ─── Approval links ───────────────────────────────────────────────────────────

def _token_row(db, token: str) -> dict | None:
    rows = db.from_("ap_pr_approval_tokens").select("*").eq("token", token).limit(1).execute().data or []
    return rows[0] if rows else None


def _summary_html(pr: dict, doc_base: str) -> str:
    e = html.escape
    ccy = pr["currency"]
    lines = "".join(
        f"<tr><td>{e(l['account_name'])}</td><td>{e(l['description'])}"
        + (f" <i>({e(l['tax_name'])})</i>" if l.get("tax_name") else "")
        + f"</td><td class='r'>{float(l['quantity']):g} × {float(l['rate']):,.2f}</td>"
          f"<td class='r'>{ccy} {float(l['amount']):,.2f}</td></tr>" for l in pr["lines"])
    rate = (f"<tr><td class='k'>Exchange rate</td><td>{float(pr['exchange_rate']):,.6f} → "
            f"{get_entity_currency(pr['entity'])} {float(pr['total_base']):,.2f}</td></tr>" if pr.get("exchange_rate") else "")
    docs = "".join(f"<li><a href='{doc_base}/{i}' target='_blank'>{e(d.get('name') or 'file')}</a></li>"
                   for i, d in enumerate(pr.get("documents") or []))
    quotes = (f"{len(pr.get('documents') or [])} attached"
              + (f" (policy: {pr['quotes_required']})" if pr.get("quotes_required") else ""))
    return (f"<table>"
            f"<tr><td class='k'>PR number</td><td><b>{e(pr['reference'])}</b></td></tr>"
            f"<tr><td class='k'>Entity</td><td>{e(pr.get('entity_name') or pr['entity'])}</td></tr>"
            f"<tr><td class='k'>What</td><td><b>{e(pr['title'])}</b></td></tr>"
            + (f"<tr><td class='k'>Paid by</td><td><b>The employee, repaid by staff claims</b> (no purchase order)</td></tr>"
               if rules.is_claim_pr(pr) else
               f"<tr><td class='k'>Vendor</td><td>{e(pr.get('vendor_name') or 'Not chosen yet — finance chooses when issuing the PO')}</td></tr>")
            + f"<tr><td class='k'>Needed by</td><td>{str(pr['needed_by'])[:10]}</td></tr>"
            + (f"<tr><td class='k'>Tax</td><td>{ccy} {float(pr['tax_total']):,.2f}</td></tr>" if pr.get("tax_total") else "")
            + f"<tr><td class='k'>Estimated total</td><td><b>{ccy} {float(pr['total_amount']):,.2f}</b></td></tr>{rate}"
            f"<tr><td class='k'>Fund type</td><td>{e(AP_FUND_TYPES.get(pr['fund_type'], pr['fund_type']))}</td></tr>"
            + (f"<tr><td class='k'>Department</td><td>{e(pr['department'])}</td></tr>" if pr.get("department") else "")
            + f"<tr><td class='k'>Requested by</td><td>{e(pr.get('prepared_by_name') or '')}</td></tr>"
            f"<tr><td class='k'>Justification</td><td>{e(pr['business_purpose'])}</td></tr>"
            f"<tr><td class='k'>Quotations</td><td>{quotes}<ul style='margin:4px 0 0 16px;padding:0'>{docs}</ul></td></tr>"
            + (f"<tr><td class='k'>Single-source reason</td><td style='color:#b45309'>{e(pr['single_source_reason'])}</td></tr>"
               if pr.get("single_source_reason") else "")
            + (f"<tr><td class='k'>Reporting tags</td><td>{e(' · '.join(t['tag_name'] + ': ' + t['option_name'] for t in pr['tags']))}</td></tr>"
               if pr.get("tags") else "")
            + f"<tr><td class='k'>Requested by</td><td>{e(pr.get('prepared_by_name') or '')}</td></tr>"
            + _route_html(pr)
            + f"</table><table><tr><th>Account</th><th>Item</th><th class='r'>Qty × price</th><th class='r'>Amount</th></tr>{lines}</table>")


def _route_html(pr: dict) -> str:
    from app.routers.ap import _route_html as bill_route_html
    return bill_route_html(pr)


@router.get("/ap/pr-approve/{token}")
async def pr_approval_page(token: str):
    db = _db()
    tok = _token_row(db, token)
    if not tok:
        return _page("Link not valid", "#b91c1c", "<p>This approval link is invalid.</p>")
    if tok["status"] != "pending":
        return _page("Already actioned", "#6366f1", f"<p>This link was already used ({html.escape(tok['status'])}).</p>")
    pr = _get_pr(db, tok["pr_id"])
    form = (f"<form method='post' action='/ap/pr-approve/{token}'>"
            f"<p>Comment (required to reject):</p><textarea name='comment'></textarea><p>"
            f"<button class='ok' name='action' value='approve'>Approve</button>"
            f"<button class='no' name='action' value='reject'>Reject</button></p></form>")
    role = route_rules.STEP_LABELS.get(tok["approver_role"], tok["approver_role"])
    return _page(f"Purchase request — {role}", "#111", _summary_html(pr, f"/ap/pr-approve/{token}/documents") + form)


@router.get("/ap/pr-approve/{token}/documents/{index}")
async def pr_approval_document(token: str, index: int):
    db = _db()
    tok = _token_row(db, token)
    if not tok:
        raise HTTPException(404)
    return _doc_response(_get_pr(db, tok["pr_id"]), index)


@router.post("/ap/pr-approve/{token}")
async def pr_approval_action(request: Request, token: str, action: str = Form(""), comment: str = Form("")):
    db = _db()
    tok = _token_row(db, token)
    if not tok:
        return _page("Link not valid", "#b91c1c", "<p>This approval link is invalid.</p>")
    if tok["status"] != "pending":
        return _page("Already actioned", "#6366f1", f"<p>This link was already used ({html.escape(tok['status'])}).</p>")
    pr = _get_pr(db, tok["pr_id"])
    expected = route_rules.STEP_STATUS.get(tok["approver_role"])
    if pr["status"] != expected:
        return _page("Not awaiting you", "#6366f1",
                     f"<p>{html.escape(pr['reference'])} is no longer waiting for this approval "
                     f"({html.escape(rules.STATUS_LABELS.get(pr['status'], (pr['status'],))[0])}).</p>")
    who, role, now, ip = tok["approver_name"], tok["approver_role"], _now(), _ip(request)
    comment = " ".join((comment or "").split())

    if action == "reject":
        if not comment:
            return _page("Comment needed", "#b91c1c", "<p>Go back and say why you are rejecting it.</p>")
        db.from_("ap_pr_approval_tokens").update({"status": "rejected", "action_at": now}).eq("id", tok["id"]).execute()
        _withdraw_links(db, pr["id"], keep_id=tok["id"])
        db.from_("ap_purchase_requests").update({"status": rules.REJECTED, "rejected_at": now,
                                                 "rejection_reason": f"{who}: {comment}"}).eq("id", pr["id"]).execute()
        _audit(db, pr["id"], "PR_REJECTED", who, ip=ip, meta={"role": role, "comment": comment})
        _notify(db, pr, f"Rejected by {who}", f"Reason: {comment}")
        return _page("Rejected", "#b91c1c", f"<p>{html.escape(pr['reference'])} was rejected. The requester has been told.</p>")
    if action != "approve":
        return _page("Choose an action", "#b91c1c", "<p>Press Approve or Reject.</p>")

    db.from_("ap_pr_approval_tokens").update({"status": "approved", "action_at": now}).eq("id", tok["id"]).execute()
    _audit(db, pr["id"], f"PR_{role.upper()}_APPROVED", who, ip=ip, meta={"comment": comment} if comment else None)
    route = pr.get("approval_route")
    if route:
        name_f, at_f = route_rules.STEP_FIELDS[role]
        upd = {name_f: who, at_f: now}
        if role == route_rules.REVIEWER:       # who reviewed: kept off the later steps
            route = {**route, role: {"name": who, "email": tok["approver_email"]}}
            upd["approval_route"] = route
            _withdraw_links(db, pr["id"], keep_id=tok["id"])
        nxt = route_rules.next_step(route, role)
        if nxt:
            db.from_("ap_purchase_requests").update({**upd, "status": route_rules.STEP_STATUS[nxt]}).eq("id", pr["id"]).execute()
            people = await _start_step(db, {**pr, **upd}, nxt, who)
            names = " / ".join(p["name"] for p in people)
            return _page("Approved", "#16a34a", f"<p>Thank you. {html.escape(pr['reference'])} has gone to "
                                                f"{html.escape(names)} for {route_rules.STEP_LABELS[nxt].lower()}.</p>")
        _withdraw_links(db, pr["id"], keep_id=tok["id"])
    elif role == "reviewer":
        upd = {"reviewer_name": who, "reviewed_at": now}
        if pr.get("needs_final"):
            db.from_("ap_purchase_requests").update({**upd, "status": rules.PENDING_FINAL}).eq("id", pr["id"]).execute()
            await _send_for_approval(db, {**pr, **upd}, "final", APPROVERS["final"], who)
            return _page("Approved", "#16a34a", f"<p>Thank you. {html.escape(pr['reference'])} has gone to "
                                                f"{html.escape(APPROVERS['final']['name'])} for final approval.</p>")
        upd["approved_at"] = now
    else:
        upd = {"final_approver_name": who, "approved_at": now}
    db.from_("ap_purchase_requests").update({**upd, "status": rules.APPROVED}).eq("id", pr["id"]).execute()
    pr = {**pr, **upd, "status": rules.APPROVED}
    if rules.is_claim_pr(pr):
        _notify(db, pr, "Approved — raise your staff claim",
                "The spend is approved. Pay the vendors, keep the receipts, then raise a staff claim against this "
                "PR in APEX to be repaid by bank transfer.")
        return _page("Approved", "#16a34a", f"<p>{html.escape(pr['reference'])} is approved for staff claims. "
                                            f"The requester pays and claims it back against this PR.</p>")
    if not pr.get("vendor_id"):
        _notify(db, pr, "Approved — PO to be issued",
                "The purchase is approved. Finance will choose the vendor and issue the purchase order.")
        return _page("Approved", "#16a34a", f"<p>{html.escape(pr['reference'])} is approved. Finance will choose "
                                            f"the vendor and issue the purchase order.</p>")
    result = await issue_po(db, pr, who)
    if result["ok"]:
        return _page("Approved", "#16a34a", f"<p>{html.escape(pr['reference'])} is approved and Purchase Order "
                                            f"{html.escape(result['po_number'] or '')} was created in Zoho.</p>")
    return _page("Approved — Zoho PO not created", "#b45309",
                 f"<p>Your approval is recorded, but Zoho refused the purchase order: {html.escape(result['error'])}. "
                 f"Finance can retry it from the request in APEX.</p>")


# ─── Purchase order ───────────────────────────────────────────────────────────

async def issue_po(db, pr: dict, by: str) -> dict:
    """Create the PO in Zoho for an approved PR, issue it (Open) and attach
    the quotations. Never creates a second PO for a PR that has one."""
    if pr.get("zoho_po_id"):
        return {"ok": True, "po_id": pr["zoho_po_id"], "po_number": pr.get("zoho_po_number")}
    now = _now()
    try:
        po = await create_purchase_order(pr["zoho_org_id"], rules.po_payload(pr, pr["vendor_id"], date.today()))
    except Exception as e:
        db.from_("ap_purchase_requests").update({"status": rules.PO_FAILED, "zoho_po_error": str(e)}).eq(
            "id", pr["id"]).execute()
        _audit(db, pr["id"], "PR_ZOHO_PO_FAILED", by, meta={"error": str(e)})
        return {"ok": False, "error": str(e)}
    po_id, number = po.get("purchaseorder_id", ""), po.get("purchaseorder_number", "")
    db.from_("ap_purchase_requests").update({
        "status": rules.PO_ISSUED, "zoho_po_id": po_id, "zoho_po_number": number, "zoho_po_error": None,
        "po_issued_at": now, "po_issued_by": by}).eq("id", pr["id"]).execute()
    _audit(db, pr["id"], "PR_ZOHO_PO_CREATED", by, meta={"poId": po_id, "poNumber": number})
    try:
        await mark_purchase_order_open(pr["zoho_org_id"], po_id)
        _audit(db, pr["id"], "PR_ZOHO_PO_ISSUED", by, meta={"poId": po_id})
    except Exception as e:
        logger.exception("Marking PO %s open failed", po_id)
        _audit(db, pr["id"], "PR_ZOHO_PO_OPEN_FAILED", by,
               meta={"poId": po_id, "error": str(e), "note": "PO is a draft in Zoho: mark it as issued there"})
    full = pr if pr.get("documents") and all(d.get("data") for d in pr["documents"]) else _get_pr(db, pr["id"])
    for d in full.get("documents") or []:
        try:
            await attach_purchase_order_document(pr["zoho_org_id"], po_id, base64.b64decode(d["data"]),
                                                 d.get("name") or "quotation.pdf", d.get("mime") or "application/pdf")
            _audit(db, pr["id"], "PR_ZOHO_QUOTE_ATTACHED", by, meta={"poId": po_id, "file": d.get("name")})
        except Exception as e:
            logger.exception("Attaching %s to PO %s failed", d.get("name"), po_id)
            _audit(db, pr["id"], "PR_ZOHO_QUOTE_ATTACH_FAILED", by, meta={"poId": po_id, "file": d.get("name"),
                                                                           "error": str(e)})
    _notify(db, pr, f"Approved — Purchase Order {number} issued",
            f"PO {number} is open in Zoho for {pr.get('vendor_name')}. Raise the vendor's invoice against it in APEX.")
    return {"ok": True, "po_id": po_id, "po_number": number}


@router.post("/api/ap/pr/{pr_id}/issue-po")
async def pr_issue_po(request: Request, pr_id: str, vendor_id: str = Form(""), exchange_rate: str = Form("")):
    """Finance: choose the vendor (if the PR has none) and issue the PO, or
    retry a PO Zoho refused."""
    user = get_current_user(request)
    if user.get("role") not in FINANCE_ROLES:
        raise HTTPException(403, "Only finance can issue purchase orders")
    db = _db()
    pr = _get_pr(db, pr_id)
    if pr["status"] not in (rules.APPROVED, rules.PO_FAILED):
        return JSONResponse({"error": "Only an approved PR without a PO can have one issued"}, status_code=409)
    if rules.is_claim_pr(pr):
        return JSONResponse({"error": "This PR is paid by staff claims: it has no purchase order"}, status_code=409)
    if not pr.get("vendor_id"):
        try:
            vendors = await fetch_vendors(pr["zoho_org_id"])
        except Exception as e:
            return JSONResponse({"error": f"Could not read vendors from Zoho: {e}"}, status_code=502)
        vendor = next((v for v in vendors if v["id"] == vendor_id), None)
        if not vendor:
            return JSONResponse({"error": "Choose a vendor from the entity's Zoho vendor list"}, status_code=422)
        vccy = vendor.get("currency") or get_entity_currency(pr["entity"])
        if vccy != pr["currency"]:
            return JSONResponse({"error": f"{vendor['name']} bills in {vccy}, but the PR was approved in "
                                          f"{pr['currency']}: choose a {pr['currency']} vendor, or raise a new PR"},
                                status_code=422)
        db.from_("ap_purchase_requests").update({"vendor_id": vendor["id"], "vendor_name": vendor["name"]}).eq(
            "id", pr_id).execute()
        _audit(db, pr_id, "PR_VENDOR_CHOSEN", _who(user), user.get("id"), _ip(request),
               {"vendorId": vendor["id"], "vendorName": vendor["name"]})
        pr = {**pr, "vendor_id": vendor["id"], "vendor_name": vendor["name"]}
    result = await issue_po(db, pr, _who(user))
    return JSONResponse(result, status_code=200 if result["ok"] else 502)


@router.post("/api/ap/pr/{pr_id}/cancel")
async def pr_cancel(request: Request, pr_id: str):
    user = get_current_user(request)
    db = _db()
    pr = _get_pr(db, pr_id)
    if not _can_see(user, pr) or (str(pr.get("prepared_by_id")) != str(user.get("id")) and user.get("role") != "admin"):
        raise HTTPException(403, "Only the requester or an admin can cancel it")
    if pr["status"] not in rules.PENDING | {rules.APPROVED, rules.PO_FAILED}:
        return JSONResponse({"error": "Only a PR without a purchase order can be cancelled; close the PO instead"},
                            status_code=409)
    db.from_("ap_purchase_requests").update({"status": rules.CANCELLED}).eq("id", pr_id).execute()
    for t in db.from_("ap_pr_approval_tokens").select("id,status").eq("pr_id", pr_id).execute().data or []:
        if t["status"] == "pending":
            db.from_("ap_pr_approval_tokens").update({"status": "superseded", "action_at": _now()}).eq("id", t["id"]).execute()
    _audit(db, pr_id, "PR_CANCELLED", _who(user), user.get("id"), _ip(request))
    return JSONResponse({"ok": True})


LIVE_BILL_STATUSES = bills.OPEN_STATUSES


def delete_block(pr: dict, linked: list) -> str:
    """Why an admin can't delete this PR ("" when they can)."""
    if pr["status"] == rules.DELETED:
        return "It is already deleted"
    live = [b["reference"] for b in linked if b["status"] in LIVE_BILL_STATUSES]
    if live:
        return f"Bills are raised against it ({', '.join(live)}): delete or cancel those first"
    return ""


@router.post("/api/ap/pr/{pr_id}/delete")
async def pr_delete(request: Request, pr_id: str):
    """Admin: remove a dummy / trial PR. Its Zoho PO is deleted first; if Zoho
    refuses, nothing changes in APEX. The record stays (status Deleted) with
    its audit trail."""
    user = get_current_user(request)
    if user.get("role") != "admin":
        raise HTTPException(403, "Only an admin can delete a purchase request")
    db = _db()
    pr = _get_pr(db, pr_id)
    block = delete_block(pr, _bills_for(db, pr_id))
    if block:
        return JSONResponse({"error": f"{pr['reference']} can't be deleted: {block}"}, status_code=409)
    zoho = {}
    if pr.get("zoho_po_id"):
        try:
            zoho = await delete_purchase_order(pr["zoho_org_id"], pr["zoho_po_id"])
        except Exception as e:
            return JSONResponse({"error": f"Zoho refused to delete PO {pr.get('zoho_po_number') or ''}: {e}. "
                                          "Nothing was changed in APEX."}, status_code=502)
    db.from_("ap_purchase_requests").update({"status": rules.DELETED}).eq("id", pr_id).execute()
    for t in db.from_("ap_pr_approval_tokens").select("id,status").eq("pr_id", pr_id).execute().data or []:
        if t["status"] == "pending":
            db.from_("ap_pr_approval_tokens").update({"status": "superseded", "action_at": _now()}).eq("id", t["id"]).execute()
    _audit(db, pr_id, "PR_DELETED", _who(user), user.get("id"), _ip(request),
           {"was": pr["status"], "zohoPoId": pr.get("zoho_po_id"), "zohoPoNumber": pr.get("zoho_po_number"),
            "zohoMissing": bool(zoho.get("missing"))})
    return JSONResponse({"ok": True})


def reopen_if_underbilled(db, pr_id: str, by: str) -> None:
    """A bill against the PO was deleted: a PR closed as fully billed opens again."""
    try:
        pr = _get_pr(db, pr_id)
        if pr["status"] != rules.CLOSED or pr.get("close_reason") != "Fully billed":
            return
        in_zoho = [b for b in _bills_for(db, pr_id) if b["status"] in (bills.BILL_CREATED, bills.PAID)]
        if rules.remaining(pr, rules.billed_against(pr_id, in_zoho)) > 0:
            db.from_("ap_purchase_requests").update({"status": rules.PO_ISSUED, "closed_at": None, "closed_by": None,
                                                     "close_reason": None}).eq("id", pr_id).execute()
            _audit(db, pr_id, "PR_REOPENED", by, meta={"reason": "A bill against the PO was deleted"})
    except Exception:
        logger.exception("PR reopen check failed for %s", pr_id)


@router.post("/api/ap/pr/{pr_id}/close")
async def pr_close(request: Request, pr_id: str, reason: str = Form("")):
    """Finance: no more bills against this PO (delivered short, or done)."""
    user = get_current_user(request)
    if user.get("role") not in FINANCE_ROLES:
        raise HTTPException(403, "Only finance can close a purchase order")
    db = _db()
    pr = _get_pr(db, pr_id)
    if pr["status"] != rules.PO_ISSUED and not (rules.is_claim_pr(pr) and pr["status"] == rules.APPROVED):
        return JSONResponse({"error": "Only an open PO, or an approved PR for staff claims, can be closed"}, status_code=409)
    reason = " ".join((reason or "").split())
    if len(reason) < 5:
        return JSONResponse({"error": "Say why the PO is being closed"}, status_code=422)
    db.from_("ap_purchase_requests").update({"status": rules.CLOSED, "closed_at": _now(), "closed_by": _who(user),
                                             "close_reason": reason}).eq("id", pr_id).execute()
    _audit(db, pr_id, "PR_CLOSED", _who(user), user.get("id"), _ip(request), {"reason": reason})
    return JSONResponse({"ok": True})


def close_if_fully_billed(db, pr_id: str, by: str) -> None:
    """After a bill against the PO is created in Zoho: close the PR when the
    bills in Zoho cover it."""
    try:
        pr = _get_pr(db, pr_id)
        if pr["status"] != rules.PO_ISSUED:
            return
        in_zoho = [b for b in _bills_for(db, pr_id) if b["status"] in (bills.BILL_CREATED, bills.PAID)]
        if rules.remaining(pr, rules.billed_against(pr_id, in_zoho)) <= 0:
            db.from_("ap_purchase_requests").update({"status": rules.CLOSED, "closed_at": _now(), "closed_by": by,
                                                     "close_reason": "Fully billed"}).eq("id", pr_id).execute()
            _audit(db, pr_id, "PR_CLOSED", by, meta={"reason": "Fully billed"})
    except Exception:
        logger.exception("PR close check failed for %s", pr_id)


# ─── For the bill form ────────────────────────────────────────────────────────

@router.get("/api/ap/pr/claimable")
async def pr_claimable(request: Request, entity: str):
    """Approved PRs of the entity a staff claim can be raised against, with
    what is left on each."""
    get_current_user(request)
    _org_id(entity)
    db = _db()
    rows = [r for r in db.from_("ap_purchase_requests").select(
        "id,reference,entity,title,currency,total_amount,fund_type,status,business_purpose").eq(
        "entity", entity.upper()).execute().data or [] if r.get("status") in rules.CLAIMABLE]
    out = []
    for pr in rows:
        billed = rules.billed_against(pr["id"], _bills_for(db, pr["id"]))
        out.append({k: pr.get(k) for k in ("id", "reference", "title", "currency", "total_amount", "fund_type")}
                   | {"billed": billed, "remaining": rules.remaining(pr, billed)})
    return JSONResponse({"prs": sorted(out, key=lambda p: p["reference"], reverse=True)})


@router.get("/api/ap/pr/open")
async def pr_open_list(request: Request, entity: str):
    """Open POs of the entity a bill can be raised against, with what is left.
    Bills against a PO are raised by the entity's Finance Executives, so others get none."""
    user = get_current_user(request)
    _org_id(entity)
    db = _db()
    if not route_rules.may_bill_po(approver_rows(db), entity, user):
        return JSONResponse({"pos": []})
    rows = db.from_("ap_purchase_requests").select(
        "id,reference,entity,title,vendor_id,vendor_name,currency,exchange_rate,total_amount,lines,"
        "zoho_po_number,status,prepared_by_id").eq("entity", entity.upper()).eq("status", rules.PO_ISSUED).execute().data or []
    out = []
    for pr in rows:
        billed = rules.billed_against(pr["id"], _bills_for(db, pr["id"]))
        out.append({k: pr[k] for k in ("id", "reference", "title", "vendor_id", "vendor_name", "currency",
                                       "exchange_rate", "total_amount", "lines", "zoho_po_number")}
                   | {"billed": billed, "remaining": rules.remaining(pr, billed)})
    return JSONResponse({"pos": sorted(out, key=lambda p: p["reference"])})
