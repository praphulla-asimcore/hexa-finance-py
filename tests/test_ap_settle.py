"""AP: part payments, payment-date FX, advances, vendor credits applied to bills.
Run: python -m pytest tests/test_ap_settle.py
"""
import json
from datetime import date

from app.routers import ap as ap_router
from app.routers import ap_payments as pr
from app.services import ap as rules
from app.services import ap_payments as pay

from test_ap import VENDORS, _client, _token
from test_ap import env as bill_env  # noqa: F401
from test_ap_payments import TOMORROW, _bill, _pending_token, _schedule, env  # noqa: F401

TODAY = date(2026, 12, 8)
DOC = {"data": b"%PDF-1.4 q", "name": "quote.pdf", "mime": "application/pdf"}


def _approve(c, env):
    c.post(f"/ap/pay-approve/{_pending_token(env)[0]['token']}", data={"action": "approve"})


# ─── Rules ────────────────────────────────────────────────────────────────────

def test_part_amount_and_settle():
    b = _bill(1, zoho_bill_total=1000.0, amount_paid=400)
    assert rules.payable_balance(b) == 600.0
    assert rules.check_part_amount(b, "600.01")[1].endswith("600.00")
    assert rules.check_part_amount(b, "0")[1]
    assert rules.check_part_amount(b, "250")[0] == 250.0
    assert rules.settle(b, 250) == {"amount_paid": 650.0, "scheduled_amount": None}
    assert rules.settle(b, 600)["status"] == rules.PAID
    assert rules.pay_amount({**b, "scheduled_amount": 100}) == 100.0 and rules.pay_amount(b) == 600.0


def test_validate_advance():
    form = {"entity": "HCSSB", "vendor_id": "V2", "invoice_number": "PO-77", "due_date": "2026-12-20",
            "amount": "2,000", "fund_type": "operational", "business_purpose": "Deposit for the 2027 conference venue booking",
            "contract_on_file": "yes", "vendor_registration": "yes", "exchange_rate": "4.5"}
    clean, errors = rules.validate_advance(form, vendors=VENDORS, today=TODAY, document=DOC)
    assert errors == [] and clean["kind"] == "advance" and clean["total_amount"] == 2000.0
    assert clean["total_base"] == 9000.0 and clean["currency"] == "USD"
    _, errors = rules.validate_advance({**form, "amount": "", "invoice_number": "", "exchange_rate": ""},
                                       vendors=VENDORS, today=TODAY, document=None)
    assert len(errors) == 4


def test_credit_application_rules():
    b = _bill(1, zoho_bill_total=1000.0)
    avail = {("credit", "C1"): 300.0, ("advance", "P1"): 900.0}
    clean, errors = rules.check_credit_application(b, [{"kind": "credit", "id": "C1", "amount": "300"},
                                                       {"kind": "advance", "id": "P1", "amount": "700"}], avail)
    assert errors == [] and len(clean) == 2
    _, errors = rules.check_credit_application(b, [{"kind": "credit", "id": "C1", "amount": "301"}], avail)
    assert "Only 300.00" in errors[0]
    _, errors = rules.check_credit_application(b, [{"kind": "advance", "id": "P1", "amount": "900"},
                                                   {"kind": "credit", "id": "C1", "amount": "300"}], avail)
    assert "more than the bill's balance" in errors[0]
    _, errors = rules.check_credit_application({**b, "payment_batch_id": "B1", "payment_batch_ref": "APPAY-1"},
                                               [{"kind": "credit", "id": "C1", "amount": "1"}], avail)
    assert "APPAY-1" in errors[0]


# ─── Flow ─────────────────────────────────────────────────────────────────────

def test_part_payment_returns_bill_to_unpaid(env):
    c = _client()
    r = c.post("/api/ap/payments/schedule", json={"entity": "HCSSB", "payout_date": TOMORROW,
                                                  "paid_through_id": "BANK1", "bill_ids": ["r1"],
                                                  "amounts": {"r1": "400"}})
    assert r.status_code == 200, r.text
    batch = env["db"].tables["ap_payment_batches"][0]
    assert batch["payees"][0]["amount"] == 400.0
    _approve(c, env)
    assert c.post(f"/api/ap/payments/{batch['id']}/confirm-paid",
                  data={"paid_date": date.today().isoformat()}).status_code == 200
    assert env["payments"][0]["bills"] == [{"bill_id": "ZB1", "amount_applied": 400.0}]
    bill = next(b for b in env["db"].tables["ap_requests"] if b["id"] == "r1")
    assert bill["status"] == rules.BILL_CREATED and bill["amount_paid"] == 400.0 and bill["payment_batch_id"] is None
    assert "600.00" in c.get("/ap/payments?entity=HCSSB").text
    # The rest goes in a later batch; too much is refused.
    assert c.post("/api/ap/payments/schedule", json={"entity": "HCSSB", "payout_date": TOMORROW, "bill_ids": ["r1"],
                                                     "amounts": {"r1": "601"}}).status_code == 422
    _schedule(c, ["r1"])
    batch2 = env["db"].tables["ap_payment_batches"][1]
    assert batch2["payees"][0]["amount"] == 600.0


def test_foreign_payee_needs_payment_date_rate(env):
    env["db"].tables["ap_requests"].append(_bill(9, vendor="V9", name="Globex", ccy="USD", exchange_rate=4.5))
    c = _client()
    _schedule(c, ["r9"])
    batch = env["db"].tables["ap_payment_batches"][0]
    _approve(c, env)
    r = c.post(f"/api/ap/payments/{batch['id']}/confirm-paid", data={"paid_date": date.today().isoformat()})
    assert r.status_code == 422 and "USD" in r.json()["error"]
    assert 'name="fx_USD"' in c.get(f"/ap/payments/{batch['id']}").text
    r = c.post(f"/api/ap/payments/{batch['id']}/confirm-paid",
               data={"paid_date": date.today().isoformat(), "fx_USD": "4.62"})
    assert r.status_code == 200
    assert env["payments"][0]["exchange_rate"] == 4.62 and batch["fx_rates"] == {"USD": 4.62}


def test_advance_paid_without_a_bill(env):
    env["db"].tables["ap_requests"].append(_bill(7, kind="advance", status=rules.ADVANCE_APPROVED, zoho_bill_id=None,
                                                 amount=300.0))
    c = _client()
    assert _schedule(c, ["r1", "r7"]).status_code == 200
    batch = env["db"].tables["ap_payment_batches"][0]
    assert batch["payees"][0]["amount"] == 1300.0
    _approve(c, env)
    c.post(f"/api/ap/payments/{batch['id']}/confirm-paid", data={"paid_date": date.today().isoformat()})
    p = env["payments"][0]
    assert p["amount"] == 1300.0 and p["bills"] == [{"bill_id": "ZB1", "amount_applied": 1000.0}]   # 300 stays unused
    adv = next(b for b in env["db"].tables["ap_requests"] if b["id"] == "r7")
    assert adv["status"] == rules.PAID and adv["amount_paid"] == 300.0


def test_apply_credits_to_bill(env, monkeypatch):
    applied = []

    async def credits(_o, _v):
        return [{"id": "C1", "number": "VC-1", "date": "2026-11-01", "currency": "MYR", "total": 200, "balance": 200.0}]

    async def advances(_o, _v):
        return [{"id": "P1", "number": "VP-9", "date": "2026-11-02", "currency": "MYR", "amount": 300, "balance": 300.0}]

    async def apply(org, bill_id, vendor_credits=(), payments=()):
        applied.append((bill_id, list(vendor_credits), list(payments)))
        return {}
    monkeypatch.setattr(pr, "fetch_open_vendor_credits", credits)
    monkeypatch.setattr(pr, "fetch_unused_vendor_payments", advances)
    monkeypatch.setattr(pr, "apply_credits_to_bill", apply)
    c = _client()
    j = c.get("/api/ap/requests/r1/credits").json()
    assert j["balance"] == 1000.0 and {x["kind"] for x in j["credits"]} == {"credit", "advance"}
    r = c.post("/api/ap/requests/r1/apply-credits", json={"credits": [{"kind": "credit", "id": "C1", "amount": "200"},
                                                                      {"kind": "advance", "id": "P1", "amount": "300"}]})
    assert r.status_code == 200 and r.json()["balance"] == 500.0
    assert applied == [("ZB1", [("C1", 200.0)], [("P1", 300.0)])]
    assert c.post("/api/ap/requests/r1/apply-credits",
                  json={"credits": [{"kind": "credit", "id": "C1", "amount": "250"}]}).status_code == 422
    assert _client("ap_preparer", "x").get("/api/ap/requests/r1/credits").status_code == 403


def test_raise_and_approve_advance(bill_env):
    c = _client()
    r = c.post("/api/ap/requests", data={
        "kind": "advance", "entity": "HCSSB", "vendor_id": "V1", "invoice_number": "PO-1", "due_date": "2026-12-30",
        "amount": "1500", "fund_type": "operational", "business_purpose": "Deposit for the office renovation works 2027",
        "contract_on_file": "yes", "vendor_registration": "yes", "lines": "[]"},
        files={"document": ("q.pdf", b"%PDF-1.4 q", "application/pdf")})
    assert r.status_code == 200, r.text
    req = bill_env["db"].tables["ap_requests"][0]
    assert req["kind"] == "advance" and req["total_amount"] == 1500.0 and req["amount_check"] is None
    _client("reviewer", "rv").post(f"/ap/approve/{_token(bill_env, 'reviewer')}", data={"action": "approve"})
    assert req["status"] == rules.ADVANCE_APPROVED and bill_env["bills"] == []        # no Zoho bill
    assert "Advance payment" in c.get(f"/ap/{req['id']}").text
