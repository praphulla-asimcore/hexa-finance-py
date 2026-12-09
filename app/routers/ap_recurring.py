"""Recurring vendor bills: a monthly template made from an approved bill.

The daily AP job (app/jobs/ap_daily.py) raises each month's request through
the same path as the form, so every one is re-checked against Zoho and still
needs approval. Registered BEFORE app.routers.ap so /ap/recurring is not
taken for /ap/{id}.
"""
import base64
import logging
from datetime import date

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from app.config import ORGS
from app.deps import get_current_user
from app.routers import ap as ap_router
from app.routers.ap import _audit, _db, _get_request, _ip, _now, _render
from app.services import ap as rules
from app.services.email import email_ap_outcome

logger = logging.getLogger("hexa.ap.recurring")
router = APIRouter()

MANAGE_ROLES = {"admin", "preparer", "approver"}


def _may_manage(user: dict, owner_id) -> bool:
    return user.get("role") in MANAGE_ROLES or (
        user.get("role") in ap_router.AP_CREATE_ROLES and str(owner_id) == str(user.get("id")))


@router.get("/ap/recurring")
async def recurring_page(request: Request):
    user = get_current_user(request)
    db = _db()
    rows = db.from_("ap_recurring").select("*").execute().data or []
    if user.get("role") == "ap_preparer":
        rows = [r for r in rows if str(r.get("created_by_id")) == str(user.get("id"))]
    rows.sort(key=lambda r: (not r.get("active"), r["entity"], r.get("vendor_name") or ""))
    return _render(request, "recurring", {"user": user, "rows": rows})


@router.post("/api/ap/requests/{request_id}/recurring")
async def make_recurring(request: Request, request_id: str):
    user = get_current_user(request)
    db = _db()
    src = _get_request(db, request_id)
    if not ap_router._can_see(user, src) or not _may_manage(user, src.get("prepared_by_id")):
        raise HTTPException(403, "Only finance or the bill's preparer can repeat it")
    if src["status"] not in (rules.BILL_CREATED, rules.PAID):
        return JSONResponse({"errors": ["Only a bill that is approved and in Zoho can be repeated"]}, status_code=409)
    live = [t for t in db.from_("ap_recurring").select("id,active").eq("source_request_id", request_id)
            .execute().data or [] if t.get("active")]
    if live:
        return JSONResponse({"errors": ["This bill already repeats monthly"]}, status_code=409)
    form = await request.json()
    clean, errors = rules.check_recurring(form, date.today())
    if errors:
        return JSONResponse({"errors": errors}, status_code=422)
    by = user.get("name") or user.get("email", "")
    tpl = (db.from_("ap_recurring").insert({
        **clean, "entity": src["entity"], "source_request_id": src["id"], "source_reference": src["reference"],
        "vendor_id": src["vendor_id"], "vendor_name": src["vendor_name"], "currency": src["currency"],
        "total_amount": src["total_amount"], "active": True,
        # Raised requests are prepared in the name of whoever owns the source bill.
        "created_by_id": str(src.get("prepared_by_id") or user.get("id") or ""),
        "created_by_email": src.get("prepared_by_email") or user.get("email", ""),
        "created_by_name": src.get("prepared_by_name") or by,
        "set_up_by": by,
    }).execute().data or [None])[0]
    if not tpl:
        return JSONResponse({"errors": ["The template could not be saved — try again"]}, status_code=500)
    _audit(db, src["id"], "AP_RECURRING_SET_UP", by, user.get("id"), _ip(request),
           {"template": tpl["id"], **clean})
    return JSONResponse({"ok": True, "id": tpl["id"]})


@router.post("/api/ap/recurring/{tpl_id}/deactivate")
async def deactivate(request: Request, tpl_id: str):
    user = get_current_user(request)
    db = _db()
    rows = db.from_("ap_recurring").select("*").eq("id", tpl_id).limit(1).execute().data or []
    if not rows:
        raise HTTPException(404, "Recurring template not found")
    tpl = rows[0]
    if not _may_manage(user, tpl.get("created_by_id")):
        raise HTTPException(403, "Only finance or the template's owner can stop it")
    by = user.get("name") or user.get("email", "")
    db.from_("ap_recurring").update({"active": False, "deactivated_by": by, "deactivated_at": _now()}).eq("id", tpl_id).execute()
    _audit(db, tpl["source_request_id"], "AP_RECURRING_STOPPED", by, user.get("id"), _ip(request), {"template": tpl_id})
    return JSONResponse({"ok": True})


# ─── Raising the month's bills (called by the daily job) ──────────────────────

async def _raise_one(db, tpl: dict, period: str, today: date) -> dict:
    src = _get_request(db, tpl["source_request_id"])
    form = rules.recurring_form(src, tpl, period)
    org = ORGS[src["entity"]]
    vendors = await ap_router.fetch_vendors(org["id"])
    accounts = await ap_router.fetch_accounts(org["id"])
    taxes, tag_defs = [], []
    if any(l.get("tax_id") for l in form["lines"]) or form["tags"]:
        taxes, tag_defs, warn = await ap_router._taxes_and_tags(org["id"])
        if warn:
            raise RuntimeError("; ".join(warn))
    doc = {"data": base64.b64decode(src["document_data"]), "name": src.get("document_name") or "invoice",
           "mime": src.get("document_mime") or "application/pdf"}
    clean, errors = rules.validate_request(form, vendors=vendors, accounts=accounts, today=today, document=doc,
                                           taxes=taxes, tags=tag_defs)
    if errors:
        raise RuntimeError("; ".join(errors))
    preparer = {"id": tpl.get("created_by_id") or "", "email": tpl.get("created_by_email") or "",
                "name": tpl.get("created_by_name") or "Recurring bills"}
    route = src.get("approval_route")
    if route:                                  # the reviewer comes from the list again, not last month's
        route = {k: v for k, v in route.items() if k != ap_router.route_rules.REVIEWER}                                  # the same people as the template's bill, if still allowed
        errors = ap_router.route_rules.recheck(ap_router.approver_rows(db), src["entity"], preparer["email"], route)
        if route["steps"] == ap_router.route_rules.FINANCE_ONLY and not clean.get("pr_id"):
            errors.append("the template's bill was approved against a PO, which a recurring bill can't reuse")
        if errors:
            raise RuntimeError("; ".join(errors) + ": raise this month's bill by hand and make it recurring again")
        clean.update(approval_route=route, needs_final=True)
    req, err = await ap_router.store_request(db, clean, doc, preparer, recurring={
        "id": tpl["id"], "source_reference": tpl.get("source_reference") or src["reference"]})
    if err:
        raise RuntimeError(err[0])
    return req


async def run_recurring(db, today: date) -> dict:
    raised, failed = [], []
    for tpl in db.from_("ap_recurring").select("*").eq("active", True).execute().data or []:
        period = rules.recurring_due(tpl, today)
        if not period:
            continue
        try:
            req = await _raise_one(db, tpl, period, today)
            db.from_("ap_recurring").update({"last_period": period, "last_request_id": req["id"],
                                             "last_error": None}).eq("id", tpl["id"]).execute()
            raised.append(req["reference"])
        except Exception as e:
            logger.exception("Recurring AP template %s failed for %s", tpl["id"], period)
            first_failure = tpl.get("last_error_period") != period
            db.from_("ap_recurring").update({"last_error": str(e), "last_error_period": period}).eq("id", tpl["id"]).execute()
            failed.append({"template": tpl["id"], "error": str(e)})
            if first_failure and tpl.get("created_by_email"):          # tell the owner once per month
                try:
                    email_ap_outcome(tpl["created_by_email"], {
                        "reference": tpl.get("source_reference", ""), "entity": tpl["entity"],
                        "vendor_name": tpl.get("vendor_name", ""), "currency": tpl.get("currency", ""),
                        "total_amount": tpl.get("total_amount"), "id": "recurring"},
                        f"Recurring bill for {period} not raised",
                        f"APEX could not raise this month's bill: {e}. Raise it by hand or fix the template.")
                except Exception:
                    logger.exception("Recurring failure email failed for %s", tpl["id"])
    return {"raised": raised, "failed": failed}
