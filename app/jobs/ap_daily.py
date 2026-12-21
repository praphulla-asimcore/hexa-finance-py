"""Daily AP job (Vercel Cron, see vercel.json `crons`):

1. Approval reminders — a bill, payment or purchase-request approval link still pending after
   REMIND_AFTER_DAYS is emailed again (the same link), then every
   REMIND_AFTER_DAYS until it is acted on.
2. Overdue payments — an approved batch whose payout date has passed is
   flagged to its maker on the same cadence.
3. Recurring bills — templates due today raise this month's request.
4. AP Inbox safety net — reads any emailed invoice the Gmail script left
   waiting, and emails an alert if the mailbox script has stopped reporting.

Idempotent within a day: reminders record reminded_at, templates last_period.
"""
import logging
from datetime import date

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from app.config import APP_URL, CRON_SECRET
from app.routers import ap as ap_router
from app.routers import ap_payments as pay_router
from app.routers import ap_recurring
from app.services import ap as rules
from app.services import ap_payments as pay

logger = logging.getLogger("hexa.ap_daily")
router = APIRouter()

REMIND_AFTER_DAYS = 2


def _day(v) -> date | None:
    try:
        return date.fromisoformat(str(v)[:10]) if v else None
    except ValueError:
        return None


def _due(row: dict, today: date) -> bool:
    last = _day(row.get("reminded_at")) or _day(row.get("created_at"))
    return last is not None and (today - last).days >= REMIND_AFTER_DAYS


def _first(db, table: str, row_id) -> dict | None:
    rows = db.from_(table).select("*").eq("id", row_id).limit(1).execute().data or []
    return rows[0] if rows else None


def run_reminders(db, today: date) -> dict:
    now = today.isoformat()           # reminders are counted in days
    bills = payments = overdue = 0
    for t in db.from_("ap_approval_tokens").select("*").eq("status", "pending").execute().data or []:
        if not _due(t, today):
            continue
        try:
            if t.get("request_id"):
                req = _first(db, "ap_requests", t["request_id"])
                if not req or req["status"] != ap_router.route_rules.STEP_STATUS.get(t["approver_role"]):
                    continue
                ap_router.email_ap_approval(t["approver_email"], t["approver_name"],
                                            ap_router.route_rules.STEP_LABELS.get(t["approver_role"], "Approver"),
                                            req, f"{APP_URL}/ap/approve/{t['token']}")
                ap_router._audit(db, req["id"], "AP_REMINDER_SENT", "AP daily job",
                                 meta={"to": t["approver_email"], "role": t["approver_role"]})
                bills += 1
            elif t.get("batch_id"):
                batch = _first(db, "ap_payment_batches", t["batch_id"])
                if not batch or batch["status"] != pay.PENDING_APPROVAL:
                    continue
                pay_router.email_ap_payment_approval(t["approver_email"], t["approver_name"], batch,
                                                     f"{APP_URL}/ap/pay-approve/{t['token']}")
                ap_router._audit(db, None, "AP_REMINDER_SENT", "AP daily job", batch_id=batch["id"],
                                 meta={"to": t["approver_email"], "role": "payment"})
                payments += 1
            else:
                continue
            db.from_("ap_approval_tokens").update({"reminded_at": now}).eq("id", t["id"]).execute()
        except Exception:
            logger.exception("AP reminder failed for token %s", t.get("id"))

    for b in db.from_("ap_payment_batches").select("*").eq("status", pay.APPROVED).execute().data or []:
        payout = _day(b.get("payout_date"))
        last = _day(b.get("reminded_at"))
        if not payout or payout >= today or (last and (today - last).days < REMIND_AFTER_DAYS):
            continue
        pay_router._tell_maker(b, f"Payment {b['reference']} is past its payout date",
                               f"It was approved for {payout.isoformat()} but is not confirmed as paid. "
                               "Pay it in the bank and confirm it in APEX, or cancel it.")
        db.from_("ap_payment_batches").update({"reminded_at": now}).eq("id", b["id"]).execute()
        ap_router._audit(db, None, "AP_OVERDUE_REMINDER_SENT", "AP daily job", batch_id=b["id"],
                         meta={"to": b.get("created_by_email"), "payoutDate": payout.isoformat()})
        overdue += 1
    return {"billReminders": bills, "paymentReminders": payments, "overdueBatches": overdue,
            "prReminders": run_pr_reminders(db, today)}


def run_pr_reminders(db, today: date) -> int:
    """Purchase-request approval links still pending: the same cadence as bills."""
    from app.routers import ap_pr as pr_router
    from app.services import ap_pr as pr_rules
    sent = 0
    try:
        tokens = db.from_("ap_pr_approval_tokens").select("*").eq("status", "pending").execute().data or []
    except Exception:
        logger.exception("PR reminders skipped: tokens unreadable (db/ap_bills.sql not run?)")
        return 0
    for t in tokens:
        if not _due(t, today):
            continue
        try:
            pr = _first(db, "ap_purchase_requests", t["pr_id"])
            if not pr or pr["status"] not in pr_rules.PENDING:
                continue
            pr_router.email_pr_approval(t["approver_email"], t["approver_name"],
                                        ap_router.route_rules.STEP_LABELS.get(t["approver_role"], "Approver"),
                                        pr, f"{APP_URL}/ap/pr-approve/{t['token']}")
            pr_router._audit(db, pr["id"], "PR_REMINDER_SENT", "AP daily job",
                             meta={"to": t["approver_email"], "role": t["approver_role"]})
            db.from_("ap_pr_approval_tokens").update({"reminded_at": today.isoformat()}).eq("id", t["id"]).execute()
            sent += 1
        except Exception:
            logger.exception("PR reminder failed for token %s", t.get("id"))
    return sent


async def run_ap_daily(today: date | None = None) -> dict:
    db = ap_router.get_db()
    if not db:
        return {"ok": False, "error": "no db"}
    today = today or date.today()
    out = {"ok": True, **run_reminders(db, today)}
    out.update(await ap_recurring.run_recurring(db, today))
    try:
        from app.routers import ap_inbox
        out.update(await ap_inbox.run_daily(db))
    except Exception:
        logger.exception("AP daily: inbox sweep failed")
    logger.info("AP daily: %s", out)
    return out


@router.get("/api/jobs/ap-daily")
async def ap_daily_endpoint(request: Request):
    # Vercel Cron sends `Authorization: Bearer <CRON_SECRET>` when CRON_SECRET is set.
    if CRON_SECRET and request.headers.get("authorization", "") != f"Bearer {CRON_SECRET}":
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    return JSONResponse(await run_ap_daily())
