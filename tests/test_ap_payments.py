"""AP payments: one batch per entity and payout date → approval → bank file
→ paid → Zoho vendor payments. Run: python -m pytest tests/test_ap_payments.py
"""
import base64
import io
from datetime import date, timedelta

import openpyxl
import pytest

from app.routers import ap as ap_router
from app.routers import ap_payments as pr
from app.services import ap as rules
from app.services import ap_payments as pay

from test_ap import _FakeDB, _client

TOMORROW = (date.today() + timedelta(days=1)).isoformat()
NEXT_WEEK = (date.today() + timedelta(days=7)).isoformat()


def _bill(i, vendor="V1", name="Acme", amount=1000.0, entity="HCSSB", ccy="MYR", **kw):
    return {"id": f"r{i}", "reference": f"AP-{entity}-2026-{i:04d}", "entity": entity, "zoho_org_id": "897668064",
            "status": rules.BILL_CREATED, "zoho_bill_id": f"ZB{i}", "vendor_id": vendor, "vendor_name": name,
            "invoice_number": f"INV-{i}", "currency": ccy, "total_amount": amount, "total_base": amount,
            "due_date": "2026-12-01", "exchange_rate": None, "payment_batch_id": None, "payment_batch_ref": None,
            "prepared_by_email": "p@x.com", **kw}


MAYBANK = {"bank_name": "Maybank", "account_number": "5140-1234 5678", "account_name": "ACME SDN BHD",
           "registration_no": "202001012345"}


# ─── Rules ────────────────────────────────────────────────────────────────────

def test_merge_bank_override_wins_field_by_field():
    m = pay.merge_bank({"bank_name": "CIMB", "account_number": "111", "account_name": "Acme"},
                       {"account_number": "222-3", "bank_name": ""})
    assert m["bank_name"] == "CIMB" and m["account_number"] == "2223" and m["account_name"] == "Acme"
    assert m["source"] == "APEX"
    assert pay.merge_bank({"bank_name": "CIMB"}, None)["source"] == "Zoho"


def test_zoho_bank_from_contact():
    c = {"bank_accounts": [{"bank_name": "Maybank", "account_number": "1", "account_holder_name": "A",
                            "swift_code": "MBBEMYKL", "is_primary_account": True}]}
    assert pay.zoho_bank_from_contact(c)["bank_code"] == "MBBEMYKL"
    c = {"custom_fields": [{"label": "Bank Name", "value": "CIMB"}, {"label": "Account Number", "value": "9"}]}
    assert pay.zoho_bank_from_contact(c) == {"bank_name": "CIMB", "account_number": "9"}


def test_one_batch_per_entity_and_payout_date():
    batches = [{"entity": "HCSSB", "payout_date": TOMORROW, "status": "pending_approval", "reference": "B1"},
               {"entity": "HCSSB", "payout_date": NEXT_WEEK, "status": "cancelled", "reference": "B2"}]
    assert pay.batch_for(batches, "HCSSB", TOMORROW)["reference"] == "B1"
    assert pay.batch_for(batches, "HCSSB", NEXT_WEEK) is None
    assert pay.batch_for(batches, "HSSB", TOMORROW) is None
    approved = {**batches[0], "status": "approved"}
    assert any("already approved" in e for e in pay.check_batch([_bill(1)], "HCSSB", TOMORROW, date.today(), approved))
    assert any("past" in e for e in pay.check_batch([_bill(1)], "HCSSB", "2020-01-01", date.today()))
    assert any("HSSB" in e for e in pay.check_batch([_bill(1, entity="HSSB")], "HCSSB", TOMORROW, date.today()))


def test_payees_group_by_vendor_and_route_my():
    bills = [_bill(1), _bill(2, amount=250.5), _bill(3, vendor="V2", name="Nobank"),
             _bill(4, vendor="V3", name="Globex", ccy="USD")]
    banks = {"V1": pay.merge_bank(None, MAYBANK)}
    plist = pay.payees(bills, banks)
    acme = next(p for p in plist if p["vendorId"] == "V1")
    assert acme["amount"] == 1250.5 and len(acme["bills"]) == 2
    f = pay.build_files("HCSSB", plist, TOMORROW, "APPAY-HCSSB-2026-0001", run_number=1234)
    assert [p["vendorId"] for p in f["uploadPayees"]] == ["V1"]
    reasons = {p["vendorId"]: p["reason"] for p in f["manualPayees"]}
    assert "No bank details" in reasons["V2"] and "telegraphic" in reasons["V3"]
    assert f["upload"]["format"] == "RCGEN_DP"
    body = f["upload"]["data"]
    assert "514012345678" in body and "ACME SDN BHD" in body and "202001012345" in body
    wb = openpyxl.load_workbook(io.BytesIO(f["workbook"]))
    assert wb.sheetnames == ["Bank Upload", "Manual Payments"]


def test_indonesia_mandiri_file():
    bills = [_bill(1, entity="PTHIT", ccy="IDR", amount=5_000_000), _bill(2, vendor="V2", entity="PTHIT", ccy="IDR")]
    banks = {"V1": pay.merge_bank(None, {"bank_name": "Bank Mandiri", "account_number": "1240007373641"}),
             "V2": pay.merge_bank(None, {"bank_name": "Bank Central Asia", "account_number": "12345"})}
    f = pay.build_files("PTHIT", pay.payees(bills, banks), TOMORROW, "APPAY-PTHIT-2026-0001")
    assert f["upload"]["format"] == "MANDIRI_ID" and len(f["uploadPayees"]) == 2
    ws = openpyxl.load_workbook(io.BytesIO(f["upload"]["data"]))["INPUT TRANSACTION HERE"]
    assert {ws.cell(19, 2).value, ws.cell(20, 2).value} == {"In-House", "Online"}


def test_countries_without_vendor_format_are_manual():
    bills = [_bill(1, entity="HSPL", ccy="SGD")]
    f = pay.build_files("HSPL", pay.payees(bills, {"V1": pay.merge_bank(None, MAYBANK)}), TOMORROW, "B")
    assert f["upload"] is None and "pay by hand" in f["manualPayees"][0]["reason"]


def test_vendor_payment_payload():
    p = pay.payees([_bill(1), _bill(2, amount=20)], {})[0]
    pl = pay.vendor_payment_payload(p, pay_date=TOMORROW, paid_through="BANK1", batch_ref="APPAY-X")
    assert pl["amount"] == 1020 and pl["paid_through_account_id"] == "BANK1"
    assert pl["bills"] == [{"bill_id": "ZB1", "amount_applied": 1000.0}, {"bill_id": "ZB2", "amount_applied": 20.0}]


# ─── Flow ─────────────────────────────────────────────────────────────────────

@pytest.fixture
def env(monkeypatch):
    db = _FakeDB()
    db.tables["ap_requests"] = [_bill(1), _bill(2, amount=500), _bill(3, vendor="V2", name="Nobank")]
    sent, payments, state = [], [], {}
    monkeypatch.setattr(ap_router, "get_db", lambda: db)

    async def contact(_org, vid):
        return {"bank_accounts": [{"bank_name": "Maybank", "account_number": "514012345678",
                                   "account_holder_name": "ACME SDN BHD"}]} if vid == "V1" else {}

    async def accounts(_org):
        return [{"id": "BANK1", "name": "Maybank Current", "type": "bank"}, {"id": "X", "name": "Rent", "type": "expense"}]

    async def vendor_payment(_org, payload):
        if payload["vendor_id"] in state.get("fail", set()):
            raise RuntimeError("Zoho says no")
        payments.append(payload)
        return {"payment_id": f"VP{len(payments)}"}

    counter = iter(range(2000, 3000))
    monkeypatch.setattr(pr, "fetch_contact", contact)
    monkeypatch.setattr(pr, "fetch_accounts", accounts)
    monkeypatch.setattr(pr, "create_vendor_payment", vendor_payment)
    monkeypatch.setattr(pr, "next_rcgen_run_number", lambda _db: next(counter))
    monkeypatch.setattr(pr, "email_ap_payment_approval", lambda to, n, b, url: sent.append(("approval", to, url)))
    monkeypatch.setattr(pr, "email_ap_outcome", lambda to, r, t, b: sent.append(("outcome", to, t)))
    return {"db": db, "sent": sent, "payments": payments, "state": state}


def _schedule(c, ids, payout=TOMORROW, paid_through="BANK1"):
    return c.post("/api/ap/payments/schedule", json={"entity": "HCSSB", "payout_date": payout,
                                                     "paid_through_id": paid_through, "bill_ids": ids})


def _pending_token(env):
    return [t for t in env["db"].tables["ap_approval_tokens"] if t["status"] == "pending"]


def test_same_payout_date_joins_one_batch(env):
    c = _client()
    r = _schedule(c, ["r1"])
    assert r.status_code == 200, r.text
    first = r.json()
    r = _schedule(c, ["r2", "r3"], paid_through="")
    assert r.json()["id"] == first["id"] and r.json()["joined"] is True
    batch = env["db"].tables["ap_payment_batches"][0]
    assert len(env["db"].tables["ap_payment_batches"]) == 1
    acme = next(p for p in batch["payees"] if p["vendorId"] == "V1")
    assert acme["amount"] == 1500.0 and acme["reason"] == ""
    assert batch["total_amount"] == 2500.0
    # the first approval link was replaced by a fresh one
    toks = env["db"].tables["ap_approval_tokens"]
    assert [t["status"] for t in toks] == ["superseded", "pending"]
    # a different date makes a second batch
    env["db"].tables["ap_requests"].append(_bill(4))
    assert _schedule(c, ["r4"], payout=NEXT_WEEK).json()["id"] != first["id"]
    # a bill can't be in two batches
    assert _schedule(c, ["r1"], payout=NEXT_WEEK).status_code == 422


def test_approve_release_file_pay_and_record_in_zoho(env):
    c = _client()
    bid = _schedule(c, ["r1", "r2", "r3"]).json()["id"]
    assert c.get(f"/api/ap/payments/{bid}/upload-file").status_code == 409      # not before approval
    tok = _pending_token(env)[0]["token"]
    assert "Approve payment" in c.get(f"/ap/pay-approve/{tok}").text
    assert "Link not valid" in c.get(f"/ap/approve/{tok}").text                  # not a bill token
    c.post(f"/ap/pay-approve/{tok}", data={"action": "approve"})
    batch = env["db"].tables["ap_payment_batches"][0]
    assert batch["status"] == pay.APPROVED and batch["approved_by"] == "Dato Thiruchelvapalan"
    f = c.get(f"/api/ap/payments/{bid}/upload-file")
    assert f.status_code == 200 and b"514012345678" in f.content
    assert c.get(f"/api/ap/payments/{bid}/workbook").status_code == 200

    env["state"]["fail"] = {"V2"}
    r = c.post(f"/api/ap/payments/{bid}/confirm-paid", data={"paid_date": date.today().isoformat(), "bank_reference": "M2U123"})
    assert r.status_code == 502 and batch["status"] == pay.PAID_PARTLY
    reqs = {r["id"]: r for r in env["db"].tables["ap_requests"]}
    assert reqs["r1"]["status"] == rules.PAID and reqs["r2"]["status"] == rules.PAID
    assert reqs["r3"]["status"] == rules.BILL_CREATED
    assert env["payments"][0]["bills"] == [{"bill_id": "ZB1", "amount_applied": 1000.0},
                                           {"bill_id": "ZB2", "amount_applied": 500.0}]
    env["state"]["fail"] = set()
    r = c.post(f"/api/ap/payments/{bid}/confirm-paid", data={"paid_date": date.today().isoformat()})
    assert r.status_code == 200 and batch["status"] == pay.PAID
    assert len(env["payments"]) == 2                                              # V1 not paid twice
    assert reqs["r3"]["status"] == rules.PAID


def test_reject_unschedules_bills(env):
    c = _client()
    bid = _schedule(c, ["r1"]).json()["id"]
    tok = _pending_token(env)[0]["token"]
    assert "Comment needed" in c.post(f"/ap/pay-approve/{tok}", data={"action": "reject"}).text
    c.post(f"/ap/pay-approve/{tok}", data={"action": "reject", "comment": "Hold till month end"})
    assert env["db"].tables["ap_payment_batches"][0]["status"] == pay.REJECTED
    assert env["db"].tables["ap_requests"][0]["payment_batch_id"] is None
    # the date is free again
    assert _schedule(c, ["r1"]).json()["id"] != bid


def test_remove_last_bill_cancels_batch(env):
    c = _client()
    bid = _schedule(c, ["r1", "r2"]).json()["id"]
    assert c.post(f"/api/ap/payments/{bid}/remove-bill/r1").status_code == 200
    assert env["db"].tables["ap_payment_batches"][0]["status"] == pay.PENDING_APPROVAL
    c.post(f"/api/ap/payments/{bid}/remove-bill/r2")
    assert env["db"].tables["ap_payment_batches"][0]["status"] == pay.CANCELLED
    assert not _pending_token(env)


def test_pages_and_vendor_bank_override(env):
    c = _client()
    _schedule(c, ["r1"])
    page = c.get("/ap/payments")
    assert page.status_code == 200 and "Unpaid bills" in page.text and "HCSSB" in page.text
    bid = env["db"].tables["ap_payment_batches"][0]["id"]
    assert env["db"].tables["ap_payment_batches"][0]["reference"] in c.get(f"/ap/payments/{bid}").text
    r = c.post("/api/ap/vendor-banks/HCSSB/V2", data={"bank_name": "CIMB", "account_number": "8000-1234"})
    assert r.status_code == 200
    got = c.get("/api/ap/vendor-banks/HCSSB/V2").json()
    assert got["account_number"] == "80001234" and got["source"] == "APEX"


def test_ap_preparer_cannot_reach_payments(env):
    c = _client("ap_preparer")
    assert c.get("/ap/payments").status_code == 403
    assert _schedule(c, ["r1"]).status_code == 403
