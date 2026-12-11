"""AP vendor bills: request → reviewer (→ final above the entity's limit) →
Open Bill in Zoho. Run: python -m pytest tests/test_ap.py
"""
import copy
import itertools
from datetime import date

import jwt
import pytest
from fastapi.testclient import TestClient

from app.config import JWT_SECRET
from app.main import app
from app.routers import ap as ap_router
from app.services import ap as rules

TODAY = date(2026, 12, 8)
VENDORS = [{"id": "V1", "name": "Acme Supplies", "currency": "MYR"},
           {"id": "V2", "name": "Globex US", "currency": "USD"}]
ACCOUNTS = [{"id": "A1", "name": "Office Rent", "type": "expense"},
            {"id": "A2", "name": "Laptops", "type": "fixed_asset"},
            {"id": "A3", "name": "Bank - Maybank", "type": "bank"}]
PDF = {"data": b"%PDF-1.4 test", "name": "inv.pdf", "mime": "application/pdf"}


def _form(**kw):
    f = {"entity": "HCSSB", "vendor_id": "V1", "invoice_number": "INV-001", "invoice_date": "2026-12-01",
         "due_date": "2026-12-31", "fund_type": "operational",
         "business_purpose": "Office rent for December 2026, KL office floor 3",
         "contract_on_file": "yes", "vendor_registration": "yes", "exchange_rate": "",
         "lines": [{"account_id": "A1", "description": "Rent Dec", "amount": "5,000.00"}]}
    f.update(kw)
    return f


def _validate(form=None, document=PDF):
    return rules.validate_request(form or _form(), vendors=VENDORS, accounts=ACCOUNTS, today=TODAY,
                                  document=document)


# ─── Rules ────────────────────────────────────────────────────────────────────

def test_valid_request_is_cleaned():
    clean, errors = _validate()
    assert errors == []
    assert clean["total_amount"] == 5000.0 and clean["total_base"] == 5000.0
    assert clean["currency"] == "MYR" and clean["exchange_rate"] is None
    assert clean["lines"] == [{"account_id": "A1", "account_name": "Office Rent", "description": "Rent Dec",
                               "amount": 5000.0}]
    assert clean["invoice_number_key"] == "inv001"


@pytest.mark.parametrize("change, message", [
    ({"entity": "XXX"}, "Choose an entity"),
    ({"vendor_id": "NOPE"}, "Choose a vendor"),
    ({"invoice_number": "  "}, "invoice number is required"),
    ({"invoice_date": "2027-01-01", "due_date": "2027-01-31"}, "can't be in the future"),
    ({"due_date": "2026-11-01"}, "before the invoice date"),
    ({"fund_type": "misc"}, "fund type"),
    ({"business_purpose": "rent"}, "at least 30 characters"),
    ({"contract_on_file": ""}, "contract"),
    ({"vendor_registration": "maybe"}, "registration"),
    ({"lines": []}, "at least one bill line"),
    ({"lines": [{"account_id": "A3", "amount": "10"}]}, "choose an expense account"),
    ({"lines": [{"account_id": "A1", "amount": "0"}]}, "more than zero"),
])
def test_invalid_requests_are_refused(change, message):
    clean, errors = _validate(_form(**change))
    assert clean is None
    assert any(message.lower() in e.lower() for e in errors), errors


def test_document_required_and_checked():
    assert any("Attach" in e for e in _validate(document=None)[1])
    assert any("PDF, JPG or PNG" in e for e in _validate(document={**PDF, "mime": "text/plain"})[1])
    assert any("10 MB" in e for e in _validate(document={**PDF, "data": b"x" * (rules.MAX_DOC_BYTES + 1)})[1])


def test_empty_rows_are_skipped():
    clean, errors = _validate(_form(lines=[{"account_id": "", "description": "", "amount": ""},
                                           {"account_id": "A2", "amount": "1200.5"}]))
    assert errors == [] and len(clean["lines"]) == 1 and clean["total_amount"] == 1200.5


def test_foreign_vendor_needs_rate_and_converts():
    _, errors = _validate(_form(vendor_id="V2"))
    assert any("exchange rate" in e for e in errors)
    clean, errors = _validate(_form(vendor_id="V2", exchange_rate="4.5"))
    assert errors == [] and clean["currency"] == "USD" and clean["total_base"] == 22500.0


def test_amount_based_routing(monkeypatch):
    monkeypatch.setattr(rules, "AP_FINAL_APPROVAL_LIMIT", {"HCSSB": 10000})
    assert rules.needs_final_approval("HCSSB", 10000) is False
    assert rules.needs_final_approval("HCSSB", 10000.01) is True
    assert rules.needs_final_approval("APHHR", 1) is True             # no limit set → final always
    assert rules.needs_final_approval("PTHIT", 1) is True             # no reviewer → final always
    assert rules.first_approver("PTHIT")[0] == "final"
    assert rules.first_approver("HCSSB")[0] == "reviewer"


def test_duplicate_and_reference():
    existing = [{"reference": "AP-HCSSB-2026-0007", "entity": "HCSSB", "vendor_id": "V1",
                 "invoice_number_key": "inv001", "status": "bill_created"},
                {"reference": "AP-HCSSB-2026-0009", "entity": "HCSSB", "vendor_id": "V1",
                 "invoice_number_key": "inv002", "status": "rejected"}]
    assert rules.duplicate_of(existing, "HCSSB", "V1", "inv001")["reference"] == "AP-HCSSB-2026-0007"
    assert rules.duplicate_of(existing, "HCSSB", "V1", "inv002") is None     # rejected may be resubmitted
    assert rules.duplicate_of(existing, "HCSSB", "V2", "inv001") is None
    assert rules.next_reference([r["reference"] for r in existing], "HCSSB", 2026) == "AP-HCSSB-2026-0010"
    assert rules.next_reference([], "HCSSB", 2027) == "AP-HCSSB-2027-0001"


def test_bill_payload():
    clean, _ = _validate(_form(vendor_id="V2", exchange_rate="4.5"))
    p = rules.bill_payload({**clean, "reference": "AP-HCSSB-2026-0001", "prepared_by_name": "Ann",
                            "reviewer_name": "Rev"})
    assert p["vendor_id"] == "V2" and p["bill_number"] == "INV-001"
    assert p["reference_number"] == "AP-HCSSB-2026-0001" and p["exchange_rate"] == 4.5
    assert p["line_items"] == [{"account_id": "A1", "description": "Rent Dec", "rate": 5000.0, "quantity": 1}]
    assert "Ann → Rev" in p["notes"]


# ─── Flow (fake DB, Zoho and email) ───────────────────────────────────────────

class _Q:
    def __init__(self, db, table):
        self.db, self.table, self.filters, self.op, self.payload = db, table, [], "select", None

    def select(self, *_a, **_k):
        return self

    def eq(self, k, v):
        self.filters.append((k, v))
        return self

    def order(self, *_a, **_k):
        return self

    def limit(self, *_a):
        return self

    def insert(self, p):
        self.op, self.payload = "insert", p
        return self

    def update(self, p):
        self.op, self.payload = "update", p
        return self

    def _match(self):
        return [r for r in self.db.tables.setdefault(self.table, [])
                if all(str(r.get(k)) == str(v) for k, v in self.filters)]

    def execute(self):
        rows = self.db.tables.setdefault(self.table, [])
        if self.op == "insert":
            row = {"id": str(next(self.db.ids)), "created_at": "2026-12-08T00:00:00", **copy.deepcopy(self.payload)}
            rows.append(row)
            data = [copy.deepcopy(row)]
        elif self.op == "update":
            for r in self._match():
                r.update(copy.deepcopy(self.payload))
            data = [copy.deepcopy(r) for r in self._match()]
        else:
            data = [copy.deepcopy(r) for r in self._match()]
        return type("R", (), {"data": data})()


class _FakeDB:
    def __init__(self):
        self.tables, self.ids = {}, itertools.count(1)

    def from_(self, t):
        return _Q(self, t)


@pytest.fixture
def env(monkeypatch):
    db = _FakeDB()
    sent, bills, attached = [], [], []
    monkeypatch.setattr(ap_router, "get_db", lambda: db)
    monkeypatch.setattr(rules, "AP_FINAL_APPROVAL_LIMIT", {"HCSSB": 10000})
    from app.services import invoice_reader
    monkeypatch.setattr(invoice_reader, "enabled", lambda: False)     # never call Claude from tests

    async def vendors(_org):
        return VENDORS

    async def accounts(_org):
        return ACCOUNTS

    async def create_bill(org, payload):
        if env_state.get("fail"):
            raise RuntimeError("Zoho says no")
        bills.append((org, payload))
        return {"bill_id": f"B{len(bills)}", "bill_number": payload["bill_number"], "status": "open"}

    async def attach(org, bill_id, data, name, mime):
        attached.append((bill_id, data, name))

    env_state = {}
    monkeypatch.setattr(ap_router, "fetch_vendors", vendors)
    monkeypatch.setattr(ap_router, "fetch_accounts", accounts)
    monkeypatch.setattr(ap_router, "create_bill", create_bill)
    monkeypatch.setattr(ap_router, "attach_bill_document", attach)
    monkeypatch.setattr(ap_router, "email_ap_approval", lambda to, name, role, req, url: sent.append(("approval", to, role, url)))
    monkeypatch.setattr(ap_router, "email_ap_outcome", lambda to, req, title, body: sent.append(("outcome", to, title)))
    return {"db": db, "sent": sent, "bills": bills, "attached": attached, "state": env_state}


def _client(role="preparer", uid="u1"):
    c = TestClient(app)
    c.cookies.set("hx_session", jwt.encode({"id": uid, "email": f"{uid}@x.com", "name": uid.upper(), "role": role},
                                           JWT_SECRET, algorithm="HS256"))
    return c


def _submit(client, amount="5000", **kw):
    data = {k: v for k, v in _form(**kw).items() if k != "lines"}
    import json
    data["lines"] = json.dumps([{"account_id": "A1", "description": "Rent", "amount": amount}])
    return client.post("/api/ap/requests", data=data, files={"document": ("inv.pdf", b"%PDF-1.4 x", "application/pdf")})


def _token(env, role):
    return next(t["token"] for t in env["db"].tables["ap_approval_tokens"]
                if t["approver_role"] == role and t["status"] == "pending")


def test_within_limit_reviewer_approval_creates_open_bill(env):
    c = _client()
    r = _submit(c)
    assert r.status_code == 200, r.text
    req = env["db"].tables["ap_requests"][0]
    assert req["status"] == rules.PENDING_REVIEW and req["needs_final"] is False
    assert req["reference"].startswith("AP-HCSSB-")
    assert env["sent"][0][:3] == ("approval", "ikhram.merican@hexamatics.com", "Reviewer")

    tok = _token(env, "reviewer")
    assert "Approve" in c.get(f"/ap/approve/{tok}").text            # GET only shows the page
    assert req["status"] == rules.PENDING_REVIEW
    r = c.post(f"/ap/approve/{tok}", data={"action": "approve"})
    assert "Bill INV-001 was created" in r.text
    assert req["status"] == rules.BILL_CREATED and req["zoho_bill_id"] == "B1"
    assert env["bills"][0][0] == "897668064"
    assert env["attached"] == [("B1", b"%PDF-1.4 x", "inv.pdf")]
    assert ("outcome", "u1@x.com") == env["sent"][-1][:2]
    # the link can't be used twice
    assert "Already actioned" in c.post(f"/ap/approve/{tok}", data={"action": "approve"}).text
    assert len(env["bills"]) == 1


def test_above_limit_goes_to_final_approver(env):
    c = _client()
    _submit(c, amount="15000")
    req = env["db"].tables["ap_requests"][0]
    assert req["needs_final"] is True
    c.post(f"/ap/approve/{_token(env, 'reviewer')}", data={"action": "approve"})
    assert req["status"] == rules.PENDING_FINAL and req["reviewer_name"] == "Ikhram Merican"
    assert env["bills"] == []
    c.post(f"/ap/approve/{_token(env, 'final')}", data={"action": "approve"})
    assert req["status"] == rules.BILL_CREATED and req["final_approver_name"] == "Praphulla Subedi"
    assert "Ikhram Merican → Praphulla Subedi" in env["bills"][0][1]["notes"]


def test_reject_needs_comment(env):
    c = _client()
    _submit(c)
    tok = _token(env, "reviewer")
    assert "Comment needed" in c.post(f"/ap/approve/{tok}", data={"action": "reject"}).text
    req = env["db"].tables["ap_requests"][0]
    assert req["status"] == rules.PENDING_REVIEW
    c.post(f"/ap/approve/{tok}", data={"action": "reject", "comment": "Wrong amount"})
    assert req["status"] == rules.REJECTED and "Wrong amount" in req["rejection_reason"]
    assert env["bills"] == []


def test_duplicate_submission_refused(env):
    c = _client()
    assert _submit(c).status_code == 200
    r = _submit(c, invoice_number="inv 001")
    assert r.status_code == 409 and "already in APEX" in r.json()["errors"][0]


def test_validation_errors_returned(env):
    r = _submit(_client(), business_purpose="short")
    assert r.status_code == 422 and any("30 characters" in e for e in r.json()["errors"])


def test_zoho_failure_then_retry(env):
    c = _client()
    _submit(c)
    env["state"]["fail"] = True
    r = c.post(f"/ap/approve/{_token(env, 'reviewer')}", data={"action": "approve"})
    req = env["db"].tables["ap_requests"][0]
    assert "Zoho refused" in r.text and req["status"] == rules.BILL_FAILED
    assert _client("ap_preparer").post(f"/api/ap/requests/{req['id']}/retry-bill").status_code == 403
    env["state"]["fail"] = False
    r = c.post(f"/api/ap/requests/{req['id']}/retry-bill")
    assert r.status_code == 200 and req["status"] == rules.BILL_CREATED
    assert c.post(f"/api/ap/requests/{req['id']}/retry-bill").status_code == 409


def test_cancel_supersedes_link(env):
    c = _client()
    _submit(c)
    req = env["db"].tables["ap_requests"][0]
    assert _client(uid="other").post(f"/api/ap/requests/{req['id']}/cancel").status_code == 403
    assert c.post(f"/api/ap/requests/{req['id']}/cancel").status_code == 200
    assert req["status"] == rules.CANCELLED
    assert env["db"].tables["ap_approval_tokens"][0]["status"] == "superseded"


def test_pages_render(env):
    c = _client()
    _submit(c)
    req = env["db"].tables["ap_requests"][0]
    assert "Vendor Bills" in c.get("/ap").text
    assert "New vendor bill" in c.get("/ap/new").text
    assert req["reference"] in c.get(f"/ap/{req['id']}").text
    assert c.get(f"/api/ap/requests/{req['id']}/invoice").content == b"%PDF-1.4 x"


def test_ap_preparer_is_confined_to_ap(env):
    c = _client("ap_preparer", uid="p1")
    r = c.get("/cases", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "/ap"
    assert c.get("/api/cases").status_code == 403
    assert _submit(c).status_code == 200
    req = env["db"].tables["ap_requests"][0]
    assert c.get(f"/ap/{req['id']}").status_code == 200
    # another AP preparer can't see it
    assert _client("ap_preparer", uid="p2").get(f"/api/ap/requests/{req['id']}/invoice").status_code == 404


def test_nepal_tds_books_to_the_sub_account_then_falls_back_to_parent():
    from app.services.ap import wht_account, wht_types
    accts = [{"id": "P", "name": "TDS Payable"}, {"id": "O", "name": "TDS Payable- Other Expenses"},
             {"id": "R", "name": "TDS on House Rent"}]
    by = {w["code"]: w for w in wht_types("HNPL")}
    assert wht_account(by["TDS_1_5"], accts)["id"] == "O"
    assert wht_account(by["TDS_15"], accts)["id"] == "O"
    assert wht_account(by["TDS_10_RENT"], accts)["id"] == "R"
    assert wht_account(by["TDS_10_RENT"], accts[:1])["id"] == "P"
