"""AP payments (Phase 2): one batch per entity and payout date → payment
approval → bank file → paid → Zoho vendor payments against the bills.
Also the vendor bank details (Zoho + APEX overrides) and the unpaid-bills view.
Rules and files: app/services/ap_payments.py.

Registered BEFORE app.routers.ap so /ap/payments is not taken for /ap/{id}.
"""
import base64
import html
import logging
import secrets
from datetime import date

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response

from app.config import APP_URL, APPROVERS, AP_PAYMENT_APPROVER, ORGS, get_entity_currency
from app.deps import get_current_user
from app.routers.ap import _audit, _db, _ip, _now, _page, _render
from app.services import ap as rules
from app.services import ap_payments as pay
from app.services.bank_files import next_rcgen_run_number
from app.services.email import email_ap_outcome, email_ap_payment_approval
from app.services.zoho import create_vendor_payment, fetch_accounts, fetch_contact, fetch_vendors

logger = logging.getLogger("hexa.ap.payments")
router = APIRouter()

PAY_ROLES = {"admin", "preparer", "approver"}
BATCH_LABELS = {
    pay.PENDING_APPROVAL: ("Pending payment approval", "warning"),
    pay.APPROVED: ("Approved — pay in bank", "info"),
    pay.PAID: ("Paid", "success"),
    pay.PAID_PARTLY: ("Paid — Zoho errors", "danger"),
    pay.REJECTED: ("Rejected", "danger"),
    pay.CANCELLED: ("Cancelled", "neutral"),
}


def _finance(request: Request) -> dict:
    user = get_current_user(request)
    if user.get("role") not in PAY_ROLES:
        raise HTTPException(403, "Only finance can manage AP payments")
    return user


def _who(user: dict) -> str:
    return user.get("name") or user.get("email", "")


def _approver() -> dict:
    return AP_PAYMENT_APPROVER or APPROVERS["director"]


def _batch(db, batch_id: str) -> dict:
    rows = db.from_("ap_payment_batches").select("*").eq("id", batch_id).limit(1).execute().data or []
    if not rows:
        raise HTTPException(404, "Payment batch not found")
    return rows[0]


def _batch_bills(db, batch_id: str) -> list:
    return db.from_("ap_requests").select("*").eq("payment_batch_id", batch_id).execute().data or []


def _org(entity: str) -> dict:
    org = ORGS.get((entity or "").upper())
    if not org:
        raise HTTPException(400, f"Unknown entity {entity!r}")
    return org


# ─── Vendor bank details ──────────────────────────────────────────────────────

async def vendor_banks(db, entity: str, vendor_ids) -> dict:
    """vendor_id → merged bank details (APEX override over Zoho)."""
    org = _org(entity)
    overrides = {r["vendor_id"]: r for r in
                 db.from_("ap_vendor_banks").select("*").eq("entity", entity).execute().data or []}
    out = {}
    for vid in sorted(set(vendor_ids)):
        try:
            zoho = pay.zoho_bank_from_contact(await fetch_contact(org["id"], vid))
        except Exception as e:
            logger.warning("Zoho contact %s (%s) unreadable: %s", vid, entity, e)
            zoho = None
        out[vid] = pay.merge_bank(zoho, overrides.get(vid))
    return out


@router.get("/ap/vendor-banks")
async def vendor_banks_page(request: Request, entity: str = ""):
    user = _finance(request)
    rows, error = [], ""
    if entity:
        db = _db()
        try:
            vendors = await fetch_vendors(_org(entity)["id"])
            overrides = {r["vendor_id"]: r for r in
                         db.from_("ap_vendor_banks").select("*").eq("entity", entity).execute().data or []}
            rows = [{**v, "override": overrides.get(v["id"]) or {}} for v in vendors]
        except HTTPException:
            raise
        except Exception as e:
            error = f"Could not read vendors from Zoho: {e}"
    return _render(request, "vendor_banks", {"user": user, "orgs": ORGS, "entity": entity, "rows": rows,
                                             "error": error, "bank_fields": pay.BANK_FIELDS})


@router.get("/api/ap/vendor-banks/{entity}/{vendor_id}")
async def vendor_bank_get(request: Request, entity: str, vendor_id: str):
    _finance(request)
    return JSONResponse((await vendor_banks(_db(), entity, [vendor_id]))[vendor_id])


@router.post("/api/ap/vendor-banks/{entity}/{vendor_id}")
async def vendor_bank_save(request: Request, entity: str, vendor_id: str):
    user = _finance(request)
    _org(entity)
    form = await request.form()
    row = {f: (str(form.get(f) or "").strip() or None) for f in pay.BANK_FIELDS}
    if row["account_number"]:
        row["account_number"] = pay.clean_account(row["account_number"])
    db = _db()
    existing = db.from_("ap_vendor_banks").select("id").eq("entity", entity).eq("vendor_id", vendor_id).execute().data
    payload = {**row, "vendor_name": str(form.get("vendor_name") or "") or None,
               "updated_by": _who(user), "updated_at": _now()}
    if existing:
        db.from_("ap_vendor_banks").update(payload).eq("id", existing[0]["id"]).execute()
    else:
        db.from_("ap_vendor_banks").insert({"entity": entity, "vendor_id": vendor_id, **payload}).execute()
    _audit(db, None, "AP_VENDOR_BANK_SAVED", _who(user), user.get("id"), _ip(request),
           {"entity": entity, "vendorId": vendor_id,
            "account": (row["account_number"] or "")[-4:].rjust(len(row["account_number"] or ""), "*")})
    return JSONResponse({"ok": True})


# ─── Unpaid bills and batches ─────────────────────────────────────────────────

@router.get("/ap/payments")
async def payments_page(request: Request, entity: str = ""):
    user = _finance(request)
    db = _db()
    q = db.from_("ap_requests").select(
        "id,reference,entity,vendor_id,vendor_name,invoice_number,due_date,currency,total_amount,total_base,"
        "status,payment_batch_id,payment_batch_ref").eq("status", rules.BILL_CREATED)
    if entity:
        q = q.eq("entity", entity)
    today = date.today()
    unpaid = []
    for r in q.execute().data or []:
        unpaid.append({**r, "bucket": pay.ageing_bucket(r["due_date"], today)})
    unpaid.sort(key=lambda r: (r["entity"], str(r["due_date"]), r["reference"]))
    summary: dict = {}
    for r in unpaid:
        s = summary.setdefault(r["entity"], {"currency": get_entity_currency(r["entity"]), "total": 0.0,
                                             "buckets": {}})
        s["total"] = round(s["total"] + float(r["total_base"]), 2)
        s["buckets"][r["bucket"]] = round(s["buckets"].get(r["bucket"], 0) + float(r["total_base"]), 2)
    bq = db.from_("ap_payment_batches").select(
        "id,reference,entity,payout_date,status,currency,total_amount,paid_through_name,created_at")
    if entity:
        bq = bq.eq("entity", entity)
    batches = sorted(bq.execute().data or [], key=lambda b: str(b["payout_date"]), reverse=True)
    return _render(request, "payments", {
        "user": user, "orgs": ORGS, "entity": entity, "unpaid": unpaid, "summary": summary,
        "batches": batches, "batch_labels": BATCH_LABELS, "today": today.isoformat(),
        "buckets": ["Not due", "1–30 days", "31–60 days", "61–90 days", "90+ days"]})


@router.get("/api/ap/bank-accounts")
async def bank_accounts(request: Request, entity: str):
    _finance(request)
    try:
        accts = await fetch_accounts(_org(entity)["id"])
    except HTTPException:
        raise
    except Exception as e:
        return JSONResponse({"error": f"Could not read Zoho bank accounts: {e}"}, status_code=502)
    return JSONResponse({"accounts": sorted(({"id": a["id"], "name": a["name"]} for a in accts
                                             if a.get("type") == "bank"), key=lambda a: a["name"].lower())})


async def _rebuild(db, batch: dict, by: str) -> dict:
    """Re-make the batch's payees and files from its bills now."""
    bills = _batch_bills(db, batch["id"])
    if not bills:
        return {**batch, "payees": [], "total_amount": 0}
    banks = await vendor_banks(db, batch["entity"], [b["vendor_id"] for b in bills])
    payee_list = pay.payees(bills, banks)
    from app.config import get_entity_country
    run = next_rcgen_run_number(db) if get_entity_country(batch["entity"]) == "MY" else None
    files = pay.build_files(batch["entity"], payee_list, str(batch["payout_date"])[:10], batch["reference"], run)
    up = files["upload"]
    stored = [{**p, "reason": p["reason"]} for p in files["uploadPayees"] + files["manualPayees"]]
    upd = {
        "payees": stored,
        "total_amount": round(sum(p["amount"] for p in stored if p["currency"] == batch["currency"]), 2),
        "upload_name": up["name"] if up else None, "upload_format": up["format"] if up else None,
        "upload_data": (base64.b64encode(up["data"] if isinstance(up["data"], bytes) else up["data"].encode()).decode()
                        if up else None),
        "run_number": run, "workbook_name": files["workbookName"],
        "workbook_data": base64.b64encode(files["workbook"]).decode(),
    }
    db.from_("ap_payment_batches").update(upd).eq("id", batch["id"]).execute()
    _audit(db, None, "AP_BATCH_FILES_BUILT", by, batch_id=batch["id"],
           meta={"payees": len(stored), "inUpload": len(files["uploadPayees"]),
                 "manual": len(files["manualPayees"]), "total": upd["total_amount"], "runNumber": run})
    return {**batch, **upd}


def _supersede_tokens(db, batch_id: str) -> None:
    for t in db.from_("ap_approval_tokens").select("id,status").eq("batch_id", batch_id).execute().data or []:
        if t["status"] == "pending":
            db.from_("ap_approval_tokens").update({"status": "superseded", "action_at": _now()}).eq("id", t["id"]).execute()


def _send_payment_approval(db, batch: dict, by: str) -> None:
    _supersede_tokens(db, batch["id"])
    who = _approver()
    token = secrets.token_hex(32)
    db.from_("ap_approval_tokens").insert({"batch_id": batch["id"], "token": token, "approver_email": who["email"],
                                           "approver_name": who["name"], "approver_role": "payment",
                                           "status": "pending"}).execute()
    try:
        email_ap_payment_approval(who["email"], who["name"], batch, f"{APP_URL}/ap/pay-approve/{token}")
        _audit(db, None, "AP_PAYMENT_APPROVAL_SENT", by, batch_id=batch["id"], meta={"to": who["email"]})
    except Exception as e:
        logger.exception("AP payment approval email failed for %s", batch["id"])
        _audit(db, None, "AP_PAYMENT_APPROVAL_EMAIL_FAILED", by, batch_id=batch["id"],
               meta={"to": who["email"], "error": str(e)})


@router.post("/api/ap/payments/schedule")
async def schedule(request: Request):
    """Put bills into the entity's batch for the payout date (made if none)."""
    user = _finance(request)
    body = await request.json()
    entity = str(body.get("entity") or "").upper()
    payout_date = str(body.get("payout_date") or "")
    paid_through = str(body.get("paid_through_id") or "")
    ids = [str(i) for i in body.get("bill_ids") or []]
    org = _org(entity)
    db = _db()
    bills = [r for i in ids for r in db.from_("ap_requests").select("*").eq("id", i).execute().data or []]
    batches = db.from_("ap_payment_batches").select("*").eq("entity", entity).execute().data or []
    existing = pay.batch_for(batches, entity, payout_date)
    errors = pay.check_batch(bills, entity, payout_date, date.today(), existing)
    if not existing and not paid_through:
        errors.append("Choose the Zoho bank account the payment is made from")
    if errors:
        return JSONResponse({"errors": errors}, status_code=422)

    by = _who(user)
    if existing:
        batch = existing
    else:
        accts = {a["id"]: a["name"] for a in await fetch_accounts(org["id"]) if a.get("type") == "bank"}
        if paid_through not in accts:
            return JSONResponse({"errors": ["That is not a bank account in the entity's Zoho"]}, status_code=422)
        ref = pay.next_batch_reference([b["reference"] for b in batches], entity, int(payout_date[:4]))
        batch = (db.from_("ap_payment_batches").insert({
            "reference": ref, "entity": entity, "zoho_org_id": org["id"], "payout_date": payout_date,
            "status": pay.PENDING_APPROVAL, "currency": get_entity_currency(entity),
            "paid_through_id": paid_through, "paid_through_name": accts[paid_through],
            "created_by_name": by, "created_by_email": user.get("email", ""),
        }).execute().data or [None])[0]
        if not batch:
            return JSONResponse({"errors": ["The batch could not be saved — try again"]}, status_code=500)
        _audit(db, None, "AP_BATCH_CREATED", by, user.get("id"), _ip(request), batch_id=batch["id"],
               meta={"entity": entity, "payoutDate": payout_date, "paidThrough": accts[paid_through]})
    for b in bills:
        db.from_("ap_requests").update({"payment_batch_id": batch["id"],
                                        "payment_batch_ref": batch["reference"]}).eq("id", b["id"]).execute()
        _audit(db, b["id"], "AP_SCHEDULED_FOR_PAYMENT", by, user.get("id"), _ip(request),
               meta={"batch": batch["reference"], "payoutDate": payout_date})
    _audit(db, None, "AP_BATCH_BILLS_ADDED", by, user.get("id"), _ip(request), batch_id=batch["id"],
           meta={"bills": [b["reference"] for b in bills]})
    batch = await _rebuild(db, batch, by)
    _send_payment_approval(db, batch, by)
    return JSONResponse({"ok": True, "id": batch["id"], "reference": batch["reference"],
                         "joined": bool(existing)})


@router.get("/ap/payments/{batch_id}")
async def batch_page(request: Request, batch_id: str):
    user = _finance(request)
    db = _db()
    batch = _batch(db, batch_id)
    batch.pop("upload_data", None)
    batch.pop("workbook_data", None)
    log = sorted(db.from_("ap_audit_log").select("*").eq("batch_id", batch_id).execute().data or [],
                 key=lambda e: str(e.get("created_at")))
    return _render(request, "batch", {"user": user, "batch": batch, "log": log, "batch_labels": BATCH_LABELS,
                                      "bills": _batch_bills(db, batch_id), "today": date.today().isoformat()})


def _file(data_b64: str, name: str) -> Response:
    mime = ("text/plain" if name.endswith(".txt") else "application/vnd.ms-excel" if name.endswith(".xls")
            else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    return Response(base64.b64decode(data_b64), media_type=mime,
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


@router.get("/api/ap/payments/{batch_id}/workbook")
async def batch_workbook(request: Request, batch_id: str):
    _finance(request)
    b = _batch(_db(), batch_id)
    if not b.get("workbook_data"):
        raise HTTPException(404, "No workbook")
    return _file(b["workbook_data"], b["workbook_name"])


@router.get("/api/ap/payments/{batch_id}/audit.pdf")
async def batch_audit_pdf(request: Request, batch_id: str):
    from app.services.pdf import build_ap_batch_pdf
    _finance(request)
    db = _db()
    b = _batch(db, batch_id)
    logs = sorted(db.from_("ap_audit_log").select("*").eq("batch_id", batch_id).execute().data or [],
                  key=lambda e: str(e.get("created_at")))
    return Response(build_ap_batch_pdf(b, logs), media_type="application/pdf",
                    headers={"Content-Disposition": f'inline; filename="{b["reference"]}_audit.pdf"'})


@router.get("/api/ap/payments/{batch_id}/upload-file")
async def batch_upload_file(request: Request, batch_id: str):
    """The bank upload file — only once the payment is approved."""
    user = _finance(request)
    db = _db()
    b = _batch(db, batch_id)
    if b["status"] not in (pay.APPROVED, pay.PAID, pay.PAID_PARTLY):
        raise HTTPException(409, "The bank file is released once the payment is approved")
    if not b.get("upload_data"):
        raise HTTPException(404, "This batch has no bank upload file — every payee is on the manual sheet")
    _audit(db, None, "AP_BANK_FILE_DOWNLOADED", _who(user), user.get("id"), _ip(request), batch_id=batch_id,
           meta={"file": b["upload_name"]})
    return _file(b["upload_data"], b["upload_name"])


@router.post("/api/ap/payments/{batch_id}/remove-bill/{request_id}")
async def remove_bill(request: Request, batch_id: str, request_id: str):
    user = _finance(request)
    db = _db()
    batch = _batch(db, batch_id)
    if batch["status"] != pay.PENDING_APPROVAL:
        return JSONResponse({"error": "Bills can only be taken out while the batch awaits approval"}, status_code=409)
    if not any(b["id"] == request_id for b in _batch_bills(db, batch_id)):
        raise HTTPException(404, "That bill is not in this batch")
    db.from_("ap_requests").update({"payment_batch_id": None, "payment_batch_ref": None}).eq("id", request_id).execute()
    by = _who(user)
    _audit(db, request_id, "AP_UNSCHEDULED", by, user.get("id"), _ip(request), meta={"batch": batch["reference"]})
    batch = await _rebuild(db, batch, by)
    if batch["payees"]:
        _send_payment_approval(db, batch, by)
    else:
        _supersede_tokens(db, batch_id)
        db.from_("ap_payment_batches").update({"status": pay.CANCELLED}).eq("id", batch_id).execute()
        _audit(db, None, "AP_BATCH_CANCELLED", by, batch_id=batch_id, meta={"reason": "last bill removed"})
    return JSONResponse({"ok": True})


@router.post("/api/ap/payments/{batch_id}/cancel")
async def cancel_batch(request: Request, batch_id: str):
    user = _finance(request)
    db = _db()
    batch = _batch(db, batch_id)
    if batch["status"] not in (pay.PENDING_APPROVAL, pay.APPROVED):
        return JSONResponse({"error": "Only an unpaid batch can be cancelled"}, status_code=409)
    _release(db, batch_id)
    _supersede_tokens(db, batch_id)
    db.from_("ap_payment_batches").update({"status": pay.CANCELLED}).eq("id", batch_id).execute()
    _audit(db, None, "AP_BATCH_CANCELLED", _who(user), user.get("id"), _ip(request), batch_id=batch_id)
    return JSONResponse({"ok": True})


def _release(db, batch_id: str) -> None:
    for b in _batch_bills(db, batch_id):
        if b["status"] != rules.PAID:
            db.from_("ap_requests").update({"payment_batch_id": None, "payment_batch_ref": None}).eq("id", b["id"]).execute()


# ─── Payment approval link ────────────────────────────────────────────────────

def _pay_token(db, token: str) -> dict | None:
    rows = db.from_("ap_approval_tokens").select("*").eq("token", token).limit(1).execute().data or []
    return rows[0] if rows and rows[0].get("approver_role") == "payment" else None


def _batch_html(batch: dict) -> str:
    e = html.escape
    rows = "".join(
        f"<tr><td>{e(p['vendorName'])}</td><td>{e(p['bank'].get('bank_name') or '')} "
        f"{e(p['bank'].get('account_number') or '')}</td><td class='r'>{p['currency']} {float(p['amount']):,.2f}</td>"
        f"<td>{e(p.get('reason') or 'Bank file')}</td></tr>" for p in batch.get("payees") or [])
    return (f"<table><tr><td class='k'>Batch</td><td><b>{e(batch['reference'])}</b></td></tr>"
            f"<tr><td class='k'>Entity</td><td>{e(batch['entity'])}</td></tr>"
            f"<tr><td class='k'>Payout date</td><td>{str(batch['payout_date'])[:10]}</td></tr>"
            f"<tr><td class='k'>Paid from</td><td>{e(batch.get('paid_through_name') or '')}</td></tr>"
            f"<tr><td class='k'>Total</td><td><b>{batch['currency']} {float(batch.get('total_amount') or 0):,.2f}</b>"
            f"</td></tr></table><table><tr><th>Vendor</th><th>Bank</th><th class='r'>Amount</th><th>Via</th></tr>"
            f"{rows}</table>")


@router.get("/ap/pay-approve/{token}")
async def pay_approval_page(token: str):
    db = _db()
    tok = _pay_token(db, token)
    if not tok:
        return _page("Link not valid", "#b91c1c", "<p>This approval link is invalid.</p>")
    if tok["status"] != "pending":
        return _page("Already actioned", "#6366f1", f"<p>This link is no longer open ({html.escape(tok['status'])}).</p>")
    batch = _batch(db, tok["batch_id"])
    form = (f"<p><a href='{APP_URL}/ap/pay-approve/{token}/workbook'>Download the payment workbook</a></p>"
            f"<form method='post' action='/ap/pay-approve/{token}'><p>Comment (required to reject):</p>"
            f"<textarea name='comment'></textarea><p><button class='ok' name='action' value='approve'>Approve payment</button>"
            f"<button class='no' name='action' value='reject'>Reject</button></p></form>")
    return _page("AP payment approval", "#111", _batch_html(batch) + form)


@router.get("/ap/pay-approve/{token}/workbook")
async def pay_approval_workbook(token: str):
    db = _db()
    tok = _pay_token(db, token)
    if not tok:
        raise HTTPException(404)
    b = _batch(db, tok["batch_id"])
    return _file(b["workbook_data"], b["workbook_name"])


@router.post("/ap/pay-approve/{token}")
async def pay_approval_action(request: Request, token: str, action: str = Form(""), comment: str = Form("")):
    db = _db()
    tok = _pay_token(db, token)
    if not tok:
        return _page("Link not valid", "#b91c1c", "<p>This approval link is invalid.</p>")
    if tok["status"] != "pending":
        return _page("Already actioned", "#6366f1", f"<p>This link is no longer open ({html.escape(tok['status'])}).</p>")
    batch = _batch(db, tok["batch_id"])
    if batch["status"] != pay.PENDING_APPROVAL:
        return _page("Not awaiting you", "#6366f1", "<p>This batch is no longer waiting for approval.</p>")
    who, now, comment = tok["approver_name"], _now(), " ".join((comment or "").split())
    if action == "reject":
        if not comment:
            return _page("Comment needed", "#b91c1c", "<p>Go back and say why you are rejecting it.</p>")
        db.from_("ap_approval_tokens").update({"status": "rejected", "action_at": now}).eq("id", tok["id"]).execute()
        _release(db, batch["id"])
        db.from_("ap_payment_batches").update({"status": pay.REJECTED, "rejected_reason": f"{who}: {comment}"}
                                              ).eq("id", batch["id"]).execute()
        _audit(db, None, "AP_PAYMENT_REJECTED", who, ip=_ip(request), batch_id=batch["id"], meta={"comment": comment})
        _tell_maker(batch, f"Payment {batch['reference']} rejected", f"{who}: {comment}")
        return _page("Rejected", "#b91c1c", f"<p>{html.escape(batch['reference'])} was rejected; its bills are unscheduled.</p>")
    if action != "approve":
        return _page("Choose an action", "#b91c1c", "<p>Press Approve or Reject.</p>")
    db.from_("ap_approval_tokens").update({"status": "approved", "action_at": now}).eq("id", tok["id"]).execute()
    db.from_("ap_payment_batches").update({"status": pay.APPROVED, "approved_by": who, "approved_at": now}
                                          ).eq("id", batch["id"]).execute()
    _audit(db, None, "AP_PAYMENT_APPROVED", who, ip=_ip(request), batch_id=batch["id"],
           meta={"total": batch.get("total_amount"), "comment": comment or None})
    _tell_maker(batch, f"Payment {batch['reference']} approved",
                "Download the bank file in APEX, upload it to the bank, then confirm the batch as paid.")
    return _page("Approved", "#16a34a", f"<p>{html.escape(batch['reference'])} is approved. Finance can now "
                                        f"download the bank file.</p>")


def _tell_maker(batch: dict, title: str, body: str) -> None:
    to = batch.get("created_by_email")
    if not to:
        return
    try:
        email_ap_outcome(to, {"reference": batch["reference"], "entity": batch["entity"], "vendor_name": "—",
                              "currency": batch["currency"], "total_amount": batch.get("total_amount"),
                              "id": f"payments/{batch['id']}"}, title, body)
    except Exception:
        logger.exception("AP payment outcome email failed for %s", batch["id"])


# ─── Paid → Zoho vendor payments ──────────────────────────────────────────────

@router.post("/api/ap/payments/{batch_id}/confirm-paid")
async def confirm_paid(request: Request, batch_id: str):
    """Money has left the bank: record one Zoho vendor payment per payee
    against its bills. Safe to repeat — payees already recorded are skipped,
    so a second press only retries the ones Zoho refused."""
    user = _finance(request)
    form = await request.form()
    paid_at = str(form.get("paid_date") or "").strip()
    bank_ref = str(form.get("bank_reference") or "").strip()
    db = _db()
    batch = _batch(db, batch_id)
    if batch["status"] not in (pay.APPROVED, pay.PAID_PARTLY):
        return JSONResponse({"error": "Only an approved batch can be confirmed as paid"}, status_code=409)
    try:
        if date.fromisoformat(paid_at) > date.today():
            raise ValueError
    except ValueError:
        return JSONResponse({"error": "Enter the date the bank paid (not in the future)"}, status_code=422)

    by = _who(user)
    bills = {b["id"]: b for b in _batch_bills(db, batch_id)}
    results = {r["vendorId"] + "|" + r["currency"]: r for r in (batch.get("zoho_results") or [])}
    for p in batch.get("payees") or []:
        key = p["vendorId"] + "|" + p["currency"]
        if results.get(key, {}).get("ok"):
            continue
        rate = next((bills[x["id"]].get("exchange_rate") for x in p["bills"] if x["id"] in bills), None)
        payload = pay.vendor_payment_payload(p, pay_date=paid_at, paid_through=batch["paid_through_id"],
                                             batch_ref=batch["reference"] + (f" / {bank_ref}" if bank_ref else ""),
                                             exchange_rate=rate if p["currency"] != batch["currency"] else None)
        try:
            vp = await create_vendor_payment(batch["zoho_org_id"], payload)
            results[key] = {"vendorId": p["vendorId"], "currency": p["currency"], "vendorName": p["vendorName"],
                            "ok": True, "paymentId": vp.get("payment_id", "")}
            for x in p["bills"]:
                db.from_("ap_requests").update({"status": rules.PAID, "paid_at": paid_at,
                                                "zoho_payment_id": vp.get("payment_id", "")}).eq("id", x["id"]).execute()
                _audit(db, x["id"], "AP_PAID", by, user.get("id"), _ip(request),
                       meta={"batch": batch["reference"], "paidAt": paid_at, "zohoPaymentId": vp.get("payment_id")})
        except Exception as e:
            results[key] = {"vendorId": p["vendorId"], "currency": p["currency"], "vendorName": p["vendorName"],
                            "ok": False, "error": str(e)}
    all_ok = all(r["ok"] for r in results.values())
    db.from_("ap_payment_batches").update({
        "status": pay.PAID if all_ok else pay.PAID_PARTLY, "paid_at": paid_at,
        "bank_reference": bank_ref or batch.get("bank_reference"), "zoho_results": list(results.values()),
    }).eq("id", batch_id).execute()
    _audit(db, None, "AP_BATCH_PAID" if all_ok else "AP_BATCH_PAID_ZOHO_ERRORS", by, user.get("id"), _ip(request),
           batch_id=batch_id, meta={"paidAt": paid_at, "bankReference": bank_ref,
                                    "failed": [r for r in results.values() if not r["ok"]]})
    return JSONResponse({"ok": all_ok, "results": list(results.values())}, status_code=200 if all_ok else 502)
