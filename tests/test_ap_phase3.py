"""AP Phase 3: invoice reading (prefill + 1% amount check), audit PDFs.
Claude is never called here: read_invoice is replaced.
Run: python -m pytest tests/test_ap_phase3.py
"""
import pytest

from app.services import invoice_reader as ir
from app.services.pdf import build_ap_batch_pdf, build_ap_request_pdf

from test_ap import VENDORS, _approve_all, _client, _submit, _token, env  # noqa: F401  (fixture)

READ = {"vendor_name": "ACME SUPPLIES SDN. BHD.", "vendor_registration_no": "", "invoice_number": "INV-001",
        "invoice_date": "2026-12-01", "due_date": "2026-12-31", "currency": "MYR", "subtotal": 4716.98,
        "tax_amount": 283.02, "total_amount": 5000.0, "bank_name": "", "bank_account_number": "",
        "bank_account_name": "", "line_items": [{"description": "Rent", "amount": 5000.0}], "is_invoice": True}


def test_amount_check_one_percent():
    assert ir.amount_check(5000, 5000, "MYR", "MYR")["status"] == "match"
    assert ir.amount_check(5049, 5000, "MYR", "MYR")["status"] == "match"
    bad = ir.amount_check(5100, 5000, "MYR", "MYR")
    assert bad["status"] == "mismatch" and "2.0% apart" in bad["message"]
    assert ir.amount_check(5000, 5000, "USD", "MYR")["status"] == "mismatch"
    assert ir.amount_check(5000, 0, "", "MYR")["status"] == "unread"


def test_vendor_match_ignores_company_suffixes():
    assert ir.match_vendor("ACME SUPPLIES SDN. BHD.", VENDORS)["id"] == "V1"
    assert ir.match_vendor("Totally Different Trading", VENDORS) is None
    assert ir.match_vendor("", VENDORS) is None


@pytest.fixture
def reader(monkeypatch):
    state = {"read": dict(READ)}
    monkeypatch.setattr(ir, "enabled", lambda: True)

    async def fake(data, mime):
        if state.get("fail"):
            raise RuntimeError("The invoice could not be read")
        return state["read"]
    monkeypatch.setattr(ir, "read_invoice", fake)
    return state


def test_read_endpoint_off_without_key(env, monkeypatch):
    monkeypatch.setattr(ir, "enabled", lambda: False)
    r = _client().post("/api/ap/read-invoice", data={"entity": "HCSSB"},
                       files={"document": ("i.pdf", b"%PDF", "application/pdf")})
    assert r.json() == {"enabled": False}


def test_read_endpoint_prefills_and_matches_vendor(env, reader):
    r = _client().post("/api/ap/read-invoice", data={"entity": "HCSSB"},
                       files={"document": ("i.pdf", b"%PDF", "application/pdf")})
    assert r.status_code == 200 and r.json()["vendor"]["id"] == "V1"
    assert r.json()["fields"]["invoice_number"] == "INV-001"


def test_submission_records_check_and_approver_sees_it(env, reader):
    c = _client()
    reader["read"] = {**READ, "total_amount": 5600.0}
    assert _submit(c).status_code == 200
    req = env["db"].tables["ap_requests"][0]
    assert req["amount_check"]["status"] == "mismatch"
    page = c.get(f"/ap/approve/{_token(env, 'reviewer')}").text
    assert "Invoice check" in page and "5,600.00" in page


def test_wrong_invoice_number_flagged(env, reader):
    reader["read"] = {**READ, "invoice_number": "INV-999"}
    _submit(_client())
    chk = env["db"].tables["ap_requests"][0]["amount_check"]
    assert chk["status"] == "mismatch" and "INV-999" in chk["message"]


def test_reader_failure_never_blocks_submission(env, reader):
    reader["fail"] = True
    assert _submit(_client()).status_code == 200
    assert env["db"].tables["ap_requests"][0]["amount_check"]["status"] == "unread"


def test_audit_pdfs(env, reader):
    c = _client()
    _submit(c)
    _approve_all(env, c)
    req = env["db"].tables["ap_requests"][0]
    assert req["first_approver_name"] == "Adam Approver"
    r = c.get(f"/api/ap/requests/{req['id']}/audit.pdf")
    assert r.status_code == 200 and r.content[:4] == b"%PDF"
    batch = {"reference": "APPAY-HCSSB-2026-0001", "entity": "HCSSB", "payout_date": "2026-12-10",
             "currency": "MYR", "total_amount": 5000, "status": "paid", "paid_through_name": "Maybank",
             "payees": [{"vendorId": "V1", "vendorName": "Acme <&>", "currency": "MYR", "amount": 5000,
                         "reason": "", "bank": {"bank_name": "Maybank", "account_number": "1"},
                         "bills": [{"reference": "AP-1", "invoiceNumber": "INV-001"}]}],
             "zoho_results": [{"vendorId": "V1", "currency": "MYR", "ok": True, "paymentId": "VP1"}]}
    assert build_ap_batch_pdf(batch, [{"event_type": "X", "metadata": {"a": 1}}])[:4] == b"%PDF"
    assert build_ap_request_pdf({**req, "business_purpose": "a < b & c"}, [])[:4] == b"%PDF"
