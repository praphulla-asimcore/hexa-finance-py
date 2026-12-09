"""AP: recurring bills, the daily job (reminders), the dashboard card.
Run: python -m pytest tests/test_ap_recurring.py
"""
import asyncio
from datetime import date

import pytest

from app.jobs import ap_daily
from app.routers import ap_payments as pr
from app.routers import ap_recurring
from app.services import ap as rules

from test_ap import _approve_all, _client, _submit, _token, env  # noqa: F401


def test_recurring_due_rules():
    tpl = {"active": True, "day_of_month": 31, "start_period": "2027-01", "end_date": None, "last_period": None}
    assert rules.recurring_due(tpl, date(2026, 12, 31)) is None                 # before the start month
    assert rules.recurring_due(tpl, date(2027, 2, 27)) is None                  # before the day
    assert rules.recurring_due(tpl, date(2027, 2, 28)) == "2027-02"             # 31st → last day of February
    assert rules.recurring_due({**tpl, "last_period": "2027-02"}, date(2027, 2, 28)) is None
    assert rules.recurring_due({**tpl, "end_date": "2027-02-15"}, date(2027, 2, 28)) is None
    assert rules.recurring_due({**tpl, "active": False}, date(2027, 3, 31)) is None


def test_check_recurring_form():
    clean, errors = rules.check_recurring({"day_of_month": "5", "invoice_prefix": " ACME  RENT "}, date(2026, 12, 8))
    assert errors == [] and clean == {"day_of_month": 5, "invoice_prefix": "ACME RENT", "end_date": None,
                                      "start_period": "2027-01"}
    _, errors = rules.check_recurring({"day_of_month": "40", "invoice_prefix": "", "end_date": "2026-01-01"},
                                      date(2026, 12, 8))
    assert len(errors) == 3


def _approved_bill(env):
    c = _client()
    assert _submit(c).status_code == 200
    _approve_all(env)
    req = env["db"].tables["ap_requests"][0]
    assert req["status"] == rules.BILL_CREATED
    return c, req


def test_set_up_and_raise_monthly(env, monkeypatch):
    mails = []
    monkeypatch.setattr(ap_recurring, "email_ap_outcome", lambda to, r, t, b: mails.append((to, t)))
    c, req = _approved_bill(env)
    r = c.post(f"/api/ap/requests/{req['id']}/recurring", json={"day_of_month": "3", "invoice_prefix": "ACME-RENT"})
    assert r.status_code == 200, r.text
    assert c.post(f"/api/ap/requests/{req['id']}/recurring",
                  json={"day_of_month": "3", "invoice_prefix": "X"}).status_code == 409      # one live template
    assert c.get("/ap/recurring").status_code == 200

    sent_before = len(env["sent"])
    out = asyncio.run(ap_daily.run_ap_daily(date(2027, 1, 3)))
    assert out["raised"] and out["failed"] == []
    new = env["db"].tables["ap_requests"][-1]
    assert new["invoice_number"] == "ACME-RENT-2027-01" and new["invoice_date"] == "2027-01-03"
    assert new["due_date"] == "2027-02-02"                     # same 30-day terms as the source bill
    assert new["status"] == rules.PENDING_REVIEW and new["recurring_id"]
    # the same 1st approver as the template's bill; the reviewer list is asked afresh
    assert new["approval_route"] == {k: v for k, v in req["approval_route"].items() if k != "reviewer"}
    assert new["prepared_by_id"] == req["prepared_by_id"] and new["amount_check"]["status"] == "recurring"
    assert env["sent"][sent_before][0] == "approval"
    # Same day again: nothing new.
    assert asyncio.run(ap_daily.run_ap_daily(date(2027, 1, 3)))["raised"] == []

    # The 1st approver is taken off the list: next month's bill is not raised, the owner is told.
    adam = next(r for r in env["db"].tables["ap_approvers"] if r["id"] == "ap1")
    adam["active"] = False
    out = asyncio.run(ap_daily.run_ap_daily(date(2027, 2, 3)))
    assert out["raised"] == [] and "no longer a 1st approver" in out["failed"][0]["error"]
    adam["active"] = True

    tpl = env["db"].tables["ap_recurring"][0]
    assert _client("preparer", "someone").post(f"/api/ap/recurring/{tpl['id']}/deactivate").status_code == 200
    assert asyncio.run(ap_daily.run_ap_daily(date(2027, 2, 3)))["raised"] == []


def test_only_approved_bills_repeat(env):
    c = _client()
    _submit(c)
    req = env["db"].tables["ap_requests"][0]
    r = c.post(f"/api/ap/requests/{req['id']}/recurring", json={"day_of_month": "3", "invoice_prefix": "A"})
    assert r.status_code == 409


def test_failed_raise_tells_owner_once(env, monkeypatch):
    mails = []
    monkeypatch.setattr(ap_recurring, "email_ap_outcome", lambda to, r, t, b: mails.append((to, t)))
    c, req = _approved_bill(env)
    c.post(f"/api/ap/requests/{req['id']}/recurring", json={"day_of_month": "3", "invoice_prefix": "ACME"})

    async def no_vendors(_org):
        return []
    monkeypatch.setattr(ap_recurring.ap_router, "fetch_vendors", no_vendors)     # vendor gone from Zoho
    out = asyncio.run(ap_daily.run_ap_daily(date(2027, 1, 4)))
    assert out["raised"] == [] and "vendor" in out["failed"][0]["error"]
    asyncio.run(ap_daily.run_ap_daily(date(2027, 1, 5)))
    assert len(mails) == 1 and "not raised" in mails[0][1]


def test_reminders(env, monkeypatch):
    tells = []
    monkeypatch.setattr(pr, "email_ap_outcome", lambda to, r, t, b: tells.append(t))
    c = _client()
    _submit(c)
    sent = len(env["sent"])
    # Token made "2026-12-08" (fake DB): nothing on day 1, a reminder on day 2, then every 2 days.
    assert ap_daily.run_reminders(env["db"], date(2026, 12, 9))["billReminders"] == 0
    # both reviewers on the list hold a link, so both are reminded
    assert ap_daily.run_reminders(env["db"], date(2026, 12, 10))["billReminders"] == 2
    assert env["sent"][sent][0] == "approval"
    for tok in env["db"].tables["ap_approval_tokens"]:
        tok["reminded_at"] = "2026-12-10T01:00:00"
    assert ap_daily.run_reminders(env["db"], date(2026, 12, 11))["billReminders"] == 0
    assert ap_daily.run_reminders(env["db"], date(2026, 12, 12))["billReminders"] == 2

    env["db"].tables.setdefault("ap_payment_batches", []).append(
        {"id": "PB1", "reference": "APPAY-HCSSB-2026-0001", "entity": "HCSSB", "status": "approved",
         "payout_date": "2026-12-10", "currency": "MYR", "total_amount": 5, "created_by_email": "m@x.com"})
    assert ap_daily.run_reminders(env["db"], date(2026, 12, 11))["overdueBatches"] == 1
    assert "past its payout date" in tells[0]
    assert ap_daily.run_reminders(env["db"], date(2026, 12, 12))["overdueBatches"] == 0


def test_cron_endpoint_needs_secret(env, monkeypatch):
    monkeypatch.setattr(ap_daily, "CRON_SECRET", "s3cret")
    from fastapi.testclient import TestClient
    from app.main import app
    assert TestClient(app).get("/api/jobs/ap-daily").status_code == 401
    r = TestClient(app).get("/api/jobs/ap-daily", headers={"authorization": "Bearer s3cret"})
    assert r.status_code == 200 and r.json()["ok"] is True


def test_dashboard_card(env, monkeypatch):
    from app.routers import pages
    monkeypatch.setattr(pages, "get_db", lambda: env["db"])
    _submit(_client())
    card = pages._ap_card(env["db"])
    assert card["pendingApproval"] == 1 and card["unpaid"] == 0
    assert "Vendor bills" in _client("approver", "ap1").get("/dashboard").text
