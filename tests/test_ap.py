"""AP vendor bills: request → Reviewer → 1st Approver → Finance Approval →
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


APPROVER_ROWS = [
    {"id": "rv1", "entity": "*", "step": "reviewer", "name": "Rita Reviewer", "email": "rita@x.com", "active": True},
    {"id": "rv2", "entity": "HCSSB", "step": "reviewer", "name": "Ravi Reviewer", "email": "ravi@x.com", "active": True},
    {"id": "ap1", "entity": "*", "step": "approver", "name": "Adam Approver", "email": "adam@x.com", "active": True},
    {"id": "fn1", "entity": "*", "step": "finance", "name": "Fiona Finance", "email": "fiona@x.com", "active": True},
    {"id": "ex1", "entity": "HCSSB", "step": "executive", "name": "U1", "email": "u1@x.com", "active": True},
]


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
    assert rules.needs_final_approval("HNPL", 1) is True              # no reviewer → final always
    assert rules.first_approver("HNPL")[0] == "final"
    assert rules.first_approver("PTHIT")[0] == "reviewer"             # Ali Qureshi, then final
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

    def delete(self):
        self.op = "delete"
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
        elif self.op == "delete":
            gone = self._match()
            self.db.tables[self.table] = [r for r in rows if r not in gone]
            data = [copy.deepcopy(r) for r in gone]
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
    db.tables["ap_approvers"] = [dict(r) for r in APPROVER_ROWS]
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
        if env_state.get("attach_fail"):
            raise RuntimeError("Zoho bill attach error [2]: Invalid value passed for attachment")
        attached.append((bill_id, data, name))

    deleted = []

    async def delete_bill(org, bill_id):
        if env_state.get("delete_fail"):
            raise RuntimeError("Zoho bill delete error [9]: locked period")
        deleted.append(bill_id)
        return {"code": 0}

    env_state = {}
    monkeypatch.setattr(ap_router, "fetch_vendors", vendors)
    monkeypatch.setattr(ap_router, "fetch_accounts", accounts)
    monkeypatch.setattr(ap_router, "create_bill", create_bill)
    monkeypatch.setattr(ap_router, "attach_bill_document", attach)
    monkeypatch.setattr(ap_router, "delete_bill", delete_bill)
    monkeypatch.setattr(ap_router, "email_ap_approval", lambda to, name, role, req, url: sent.append(("approval", to, role, url)))
    monkeypatch.setattr(ap_router, "email_ap_outcome", lambda to, req, title, body: sent.append(("outcome", to, title)))
    return {"db": db, "sent": sent, "bills": bills, "attached": attached, "state": env_state, "deleted": deleted}


def _client(role="preparer", uid="u1"):
    c = TestClient(app)
    c.cookies.set("hx_session", jwt.encode({"id": uid, "email": f"{uid}@x.com", "name": uid.upper(), "role": role},
                                           JWT_SECRET, algorithm="HS256"))
    return c


def _submit(client, amount="5000", approver_id="ap1", **kw):
    data = {k: v for k, v in _form(**kw).items() if k != "lines"}
    data.update(approver_id=approver_id)
    import json
    data["lines"] = json.dumps([{"account_id": "A1", "description": "Rent", "amount": amount}])
    return client.post("/api/ap/requests", data=data, files={"document": ("inv.pdf", b"%PDF-1.4 x", "application/pdf")})


def _token(env, role, email=None):
    return next(t["token"] for t in env["db"].tables["ap_approval_tokens"]
                if t["approver_role"] == role and t["status"] == "pending"
                and (email is None or t["approver_email"] == email))


def _token_row(env, role, email):
    return next(t for t in env["db"].tables["ap_approval_tokens"]
                if t["approver_role"] == role and t["approver_email"] == email)


def _approve_all(env, client=None):
    """Approve every step still pending, in order; the last response."""
    c, r = client or _client("approver", "fin"), None
    for role in ("reviewer", "approver", "finance", "final"):
        tok = next((t["token"] for t in env["db"].tables.get("ap_approval_tokens", [])
                    if t["approver_role"] == role and t["status"] == "pending"), None)
        if tok:
            r = c.post(f"/ap/approve/{tok}", data={"action": "approve"})
    return r


def test_route_reviewer_then_first_approver_then_finance_creates_open_bill(env):
    c = _client()
    r = _submit(c)
    assert r.status_code == 200, r.text
    req = env["db"].tables["ap_requests"][0]
    assert req["status"] == rules.PENDING_REVIEW
    assert req["approval_route"]["steps"] == ["reviewer", "approver", "finance"]
    assert req["reference"].startswith("AP-HCSSB-")
    # every reviewer for the entity gets the link; the first to act decides
    assert sorted(m[1] for m in env["sent"] if m[2] == "Reviewer") == ["ravi@x.com", "rita@x.com"]

    tok = _token(env, "reviewer", "rita@x.com")
    assert "Approve" in c.get(f"/ap/approve/{tok}").text            # GET only shows the page
    assert req["status"] == rules.PENDING_REVIEW
    r = c.post(f"/ap/approve/{tok}", data={"action": "approve"})
    assert "Adam Approver for 1st approver" in r.text
    assert req["status"] == rules.PENDING_APPROVAL and req["reviewer_name"] == "Rita Reviewer"
    assert req["approval_route"]["reviewer"] == {"name": "Rita Reviewer", "email": "rita@x.com"}
    other = _token_row(env, "reviewer", "ravi@x.com")
    assert other["status"] == "superseded"
    assert "Already actioned" in c.post(f"/ap/approve/{other['token']}", data={"action": "approve"}).text
    assert env["sent"][-1][:3] == ("approval", "adam@x.com", "1st Approver")

    r = c.post(f"/ap/approve/{_token(env, 'approver')}", data={"action": "approve"})
    assert req["status"] == rules.PENDING_FINAL and req["first_approver_name"] == "Adam Approver"
    assert env["sent"][-1][:3] == ("approval", "fiona@x.com", "Finance Approval")
    assert env["bills"] == []

    tok = _token(env, "finance")
    r = c.post(f"/ap/approve/{tok}", data={"action": "approve"})
    assert "Bill INV-001 was created" in r.text
    assert req["status"] == rules.BILL_CREATED and req["zoho_bill_id"] == "B1"
    assert req["final_approver_name"] == "Fiona Finance"
    assert env["bills"][0][0] == "897668064"
    assert "U1 → Rita Reviewer → Adam Approver → Fiona Finance" in env["bills"][0][1]["notes"]
    assert env["attached"] == [("B1", b"%PDF-1.4 x", "inv.pdf")]
    assert ("outcome", "u1@x.com") == env["sent"][-1][:2]
    # the link can't be used twice
    assert "Already actioned" in c.post(f"/ap/approve/{tok}", data={"action": "approve"}).text
    assert len(env["bills"]) == 1


def test_finance_approval_goes_to_every_finance_approver_first_decides(env):
    env["db"].tables["ap_approvers"].append({"id": "fn2", "entity": "HCSSB", "step": "finance", "name": "Hana Head",
                                             "email": "hana@x.com", "active": True})
    c = _client()
    _submit(c)
    c.post(f"/ap/approve/{_token(env, 'reviewer')}", data={"action": "approve"})
    c.post(f"/ap/approve/{_token(env, 'approver')}", data={"action": "approve"})
    fin = [t for t in env["db"].tables["ap_approval_tokens"] if t["approver_role"] == "finance"]
    assert sorted(t["approver_email"] for t in fin) == ["fiona@x.com", "hana@x.com"]
    c.post(f"/ap/approve/{fin[1]['token']}", data={"action": "approve"})
    req = env["db"].tables["ap_requests"][0]
    assert req["status"] == rules.BILL_CREATED and req["final_approver_name"] == fin[1]["approver_name"]
    assert fin[0]["status"] == "superseded"
    assert "Already actioned" in c.post(f"/ap/approve/{fin[0]['token']}", data={"action": "approve"}).text
    assert len(env["bills"]) == 1


@pytest.mark.parametrize("picks, message", [
    ({"approver_id": ""}, "Choose the 1st approver"),
    ({"approver_id": "nope"}, "Choose the 1st approver"),
    ({"approver_id": "rv1"}, "Choose the 1st approver"),             # not on the 1st approver list
])
def test_route_picks_are_checked(env, picks, message):
    r = _submit(_client(), **picks)
    assert r.status_code == 422 and message in " ".join(r.json()["errors"])
    assert not env["db"].tables.get("ap_requests")


def test_nobody_approves_their_own_request_or_takes_two_steps(env):
    rows = env["db"].tables["ap_approvers"]
    # the preparer can't pick themselves as 1st approver
    rows.append({"id": "ap8", "entity": "*", "step": "approver", "name": "U1", "email": "u1@x.com", "active": True})
    r = _submit(_client(), approver_id="ap8")
    assert r.status_code == 422 and "Choose the 1st approver" in r.json()["errors"][0]
    # the preparer is on the reviewer list too: the link goes to the others only
    rows.append({"id": "rv9", "entity": "*", "step": "reviewer", "name": "U1", "email": "u1@x.com", "active": True})
    # the 1st approver is also a reviewer: they don't review their own approval
    rows.append({"id": "ap9", "entity": "*", "step": "approver", "name": "Rita Reviewer", "email": "rita@x.com",
                 "active": True})
    assert _submit(_client(), approver_id="ap9").status_code == 200
    reviewers = [t["approver_email"] for t in env["db"].tables["ap_approval_tokens"] if t["approver_role"] == "reviewer"]
    assert reviewers == ["ravi@x.com"]
    # with no reviewer left the request can't start
    rows[:] = [r for r in rows if r["id"] != "rv2"]
    r = _submit(_client(), approver_id="ap9")
    assert r.status_code == 422 and "No reviewer is set up" in r.json()["errors"][0]
    # the only finance approver raising a bill: nobody left to approve it
    r = _submit(_client(uid="fiona"))
    assert r.status_code == 422 and "No finance approver" in r.json()["errors"][0]


def test_empty_lists_say_ask_an_admin(env):
    env["db"].tables["ap_approvers"] = [r for r in APPROVER_ROWS if r["step"] != "approver"]
    r = _submit(_client())
    assert r.status_code == 422 and "No 1st approver is set up for HCSSB" in r.json()["errors"][0]


def test_reject_at_a_later_step_withdraws_the_rest(env):
    env["db"].tables["ap_approvers"].append({"id": "fn2", "entity": "*", "step": "finance", "name": "Hana Head",
                                             "email": "hana@x.com", "active": True})
    c = _client()
    _submit(c)
    c.post(f"/ap/approve/{_token(env, 'reviewer')}", data={"action": "approve"})
    c.post(f"/ap/approve/{_token(env, 'approver')}", data={"action": "approve"})
    tok = _token(env, "finance")
    c.post(f"/ap/approve/{tok}", data={"action": "reject", "comment": "Not budgeted"})
    req = env["db"].tables["ap_requests"][0]
    assert req["status"] == rules.REJECTED and "Not budgeted" in req["rejection_reason"]
    assert not [t for t in env["db"].tables["ap_approval_tokens"] if t["status"] == "pending"]


def test_request_from_before_routes_finishes_on_the_old_flow(env):
    c = _client()
    _submit(c, amount="15000")
    req = env["db"].tables["ap_requests"][0]
    # as it was saved before this change: no route, waiting for the old reviewer
    req.update(approval_route=None, needs_final=True)
    tok = env["db"].tables["ap_approval_tokens"][0]
    tok.update(approver_email="ikhram.merican@hexamatics.com", approver_name="Ikhram Merican")
    c.post(f"/ap/approve/{tok['token']}", data={"action": "approve"})
    assert req["status"] == rules.PENDING_FINAL and req["reviewer_name"] == "Ikhram Merican"
    c.post(f"/ap/approve/{_token(env, 'final')}", data={"action": "approve"})
    assert req["status"] == rules.BILL_CREATED and req["final_approver_name"] == "Praphulla Subedi"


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
    r = _approve_all(env, c)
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
    page = c.get("/ap").text
    assert "AP – Overheads" in page
    # Purchase requests are their own module now, not a tab inside AP – Overheads.
    assert 'hx-get="/ap/pr"' in page                        # sidebar link only
    assert '<button class="hx-tab' in page and "Purchase requests</button>" not in page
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


def test_approvers_page_and_admin_only_changes(env, monkeypatch):
    from app.routers import ap_approvers
    monkeypatch.setattr(ap_approvers, "_db", lambda: env["db"])
    env["db"].tables["users"] = [{"name": "Hana Head", "email": "hana@x.com", "status": "active"}]
    admin = _client("admin", "adm")
    page = admin.get("/ap/approvers").text
    assert "Rita Reviewer" in page and "Add to list" in page and "Hana Head · hana@x.com" in page
    assert "Someone without an APEX account" in page and 'name="entities" value="*"' in page
    fin = _client("preparer", "fx")
    assert "Rita Reviewer" in fin.get("/ap/approvers").text and "Add to list" not in fin.get("/ap/approvers").text
    assert _client("ap_preparer", "s1").get("/ap/approvers").status_code == 403

    add = {"entity": "HCSSB", "step": "finance", "name": "Hana Head", "email": "Hana@X.com"}
    assert fin.post("/api/ap/approvers", data=add).status_code == 403
    assert admin.post("/api/ap/approvers", data=add).status_code == 200
    assert admin.post("/api/ap/approvers", data=add).status_code == 409                  # already there
    r = admin.post("/api/ap/approvers", data={**add, "entity": "NOPE", "step": "boss", "email": "x"})
    assert r.status_code == 422 and len(r.json()["errors"]) == 3
    new = env["db"].tables["ap_approvers"][-1]
    assert new["email"] == "hana@x.com" and new["active"] is True

    # One person, several entities at once; ones already listed are skipped.
    many = {"step": "approver", "name": "Cara Outside", "email": "cara@vendor.com", "entities": ["HCSSB", "HNPL"]}
    r = admin.post("/api/ap/approvers", data=many)
    assert r.status_code == 200 and r.json()["added"] == ["HCSSB", "HNPL"]
    r = admin.post("/api/ap/approvers", data={**many, "entities": ["HNPL", "HCI"]})
    assert r.json()["added"] == ["HCI"] and r.json()["skipped"] == ["HNPL"]
    r = admin.post("/api/ap/approvers", data={**many, "entities": ["*", "HCI"]})              # All wins
    assert r.json()["added"] == ["*"]
    assert admin.post("/api/ap/approvers", data={**many, "entities": []}).status_code == 422
    env["db"].tables["ap_approvers"] = [r for r in env["db"].tables["ap_approvers"] if r["email"] != "cara@vendor.com"]

    # The form offers the lists, without the person raising the request.
    opts = _client(uid="rita").get("/api/ap/setup?entity=HCSSB")
    assert opts.status_code in (200, 502)
    from app.services import ap_route
    o = ap_route.options(env["db"].tables["ap_approvers"], "HCSSB", "rita@x.com")
    assert [(p["id"], p["name"]) for p in o["reviewer"]] == [("rv2", "Ravi Reviewer")]
    assert [f["name"] for f in o["finance"]] == ["Hana Head", "Fiona Finance"]

    assert fin.post(f"/api/ap/approvers/{new['id']}/remove").status_code == 403
    assert admin.post(f"/api/ap/approvers/{new['id']}/remove").status_code == 200
    assert new["active"] is False and "hana@x.com</div>" not in admin.get("/ap/approvers").text
    assert admin.post(f"/api/ap/approvers/{new['id']}/remove").status_code == 404


def test_detail_shows_route_progress(env):
    c = _client()
    _submit(c)
    req = env["db"].tables["ap_requests"][0]
    c.post(f"/ap/approve/{_token(env, 'reviewer')}", data={"action": "approve"})
    page = c.get(f"/ap/{req['id']}").text
    assert "apx-step is-done" in page and "apx-step is-current" in page and "Adam Approver" in page
    assert "Pending 1st approver" in page
    new = c.get("/ap/new").text
    assert 'name="reviewer_id"' in new and 'name="approver_id"' in new


def test_failed_invoice_attach_can_be_retried(env):
    env["state"]["attach_fail"] = True
    c = _client()
    _submit(c)
    _approve_all(env)
    req = env["db"].tables["ap_requests"][0]
    assert req["status"] == rules.BILL_CREATED and env["attached"] == []
    fin = _client("approver", "fin")
    assert "Attach invoice to Zoho" in fin.get(f"/ap/{req['id']}").text
    assert _client("ap_preparer").post(f"/api/ap/requests/{req['id']}/attach-invoice").status_code == 403
    r = fin.post(f"/api/ap/requests/{req['id']}/attach-invoice")
    assert r.status_code == 502 and "Invalid value" in r.json()["error"]
    env["state"]["attach_fail"] = False
    assert fin.post(f"/api/ap/requests/{req['id']}/attach-invoice").status_code == 200
    assert env["attached"] == [("B1", b"%PDF-1.4 x", "inv.pdf")]
    assert "Attach invoice to Zoho" not in fin.get(f"/ap/{req['id']}").text


def test_zoho_attachment_names_are_cleaned():
    from app.services.zoho import attachment_filename
    assert attachment_filename("Hexamatics Nepal pvt.Ltd..pdf", "application/pdf") == "Hexamatics Nepal pvt Ltd.pdf"
    assert attachment_filename("PRAPHULLA SUBEDI INVOICE.pdf", "application/pdf") == "PRAPHULLA SUBEDI INVOICE.pdf"
    assert attachment_filename("scan", "image/png") == "scan.png"
    assert attachment_filename("...pdf", "application/pdf", "invoice") == "invoice.pdf"


def test_admin_deletes_a_trial_bill_and_its_zoho_bill(env):
    c = _client()
    _submit(c)
    _approve_all(env)
    req = env["db"].tables["ap_requests"][0]
    admin = _client("admin", "adm")
    assert _client("approver", "fin").post(f"/api/ap/requests/{req['id']}/delete").status_code == 403
    assert "Delete (and Zoho bill)" in admin.get(f"/ap/{req['id']}").text

    env["state"]["delete_fail"] = True                                 # Zoho refuses: nothing changes
    r = admin.post(f"/api/ap/requests/{req['id']}/delete")
    assert r.status_code == 502 and "Nothing was changed" in r.json()["error"]
    assert req["status"] == rules.BILL_CREATED
    env["state"]["delete_fail"] = False

    assert admin.post(f"/api/ap/requests/{req['id']}/delete").status_code == 200
    assert env["deleted"] == ["B1"] and req["status"] == rules.DELETED
    assert "AP_DELETED" in [e["event_type"] for e in env["db"].tables["ap_audit_log"]]
    assert req["reference"] not in admin.get("/ap").text                # hidden from the list…
    assert req["reference"] in admin.get("/ap?status=deleted").text     # …unless asked for
    assert admin.post(f"/api/ap/requests/{req['id']}/delete").status_code == 409
    # the same invoice can be raised again
    assert _submit(c).status_code == 200


def test_pending_bill_delete_withdraws_links_and_paid_bill_is_refused(env):
    c = _client()
    _submit(c)
    req = env["db"].tables["ap_requests"][0]
    admin = _client("admin", "adm")
    assert admin.post(f"/api/ap/requests/{req['id']}/delete").status_code == 200
    assert env["deleted"] == []                                          # no Zoho bill yet
    assert all(t["status"] == "superseded" for t in env["db"].tables["ap_approval_tokens"])
    _submit(c, invoice_number="INV-002")
    paid = env["db"].tables["ap_requests"][-1]
    paid["amount_paid"] = 10
    r = admin.post(f"/api/ap/requests/{paid['id']}/delete")
    assert r.status_code == 409 and "paid" in r.json()["error"]


def test_pages_refresh_themselves_when_an_email_approval_lands(env):
    c = _client()
    _submit(c)
    req = env["db"].tables["ap_requests"][0]
    page = c.get(f"/ap/{req['id']}").text
    assert 'id="apx-live"' in page and "/api/ap/live?what=bill&amp;id=" in page
    before = c.get(f"/api/ap/live?what=bill&id={req['id']}").json()["stamp"]
    listed = c.get("/api/ap/live?what=bills").json()["stamp"]
    assert c.get(f"/api/ap/live?what=bill&id={req['id']}").json()["stamp"] == before     # nothing changed
    # the reviewer approves from the email link (no session)
    c.post(f"/ap/approve/{_token(env, 'reviewer')}", data={"action": "approve"})
    assert c.get(f"/api/ap/live?what=bill&id={req['id']}").json()["stamp"] != before
    assert c.get("/api/ap/live?what=bills").json()["stamp"] != listed
    assert c.get("/api/ap/live?what=nope").status_code == 400

def test_nepal_service_tds_books_to_tds_payable_rent_to_its_sub_account():
    """28 Dec 2026: Hexa Nepal books service TDS to TDS Payable, not TDS
    Payable- Other Expenses; rent TDS to TDS on House Rent (else TDS Payable)."""
    from app.services.ap import wht_account, wht_types
    accts = [{"id": "P", "name": "TDS Payable"}, {"id": "O", "name": "TDS Payable- Other Expenses"},
             {"id": "R", "name": "TDS on House Rent"}]
    by = {w["code"]: w for w in wht_types("HNPL")}
    assert wht_account(by["TDS_1_5"], accts)["id"] == "P"
    assert wht_account(by["TDS_15"], accts)["id"] == "P"
    assert wht_account(by["TDS_10_RENT"], accts)["id"] == "R"
    assert wht_account(by["TDS_10_RENT"], accts[:1])["id"] == "P"


def test_preparer_chooses_the_reviewer(env):
    c = _client()
    tokens = lambda: env["db"].tables["ap_approval_tokens"]
    # Chosen: only that reviewer gets the link, and the route names them.
    assert _submit(c, reviewer_id="rv2").status_code == 200
    req = env["db"].tables["ap_requests"][-1]
    assert req["approval_route"]["reviewer"] == {"name": "Ravi Reviewer", "email": "ravi@x.com"}
    assert [t["approver_email"] for t in tokens() if t["request_id"] == req["id"] and t["approver_role"] == "reviewer"] == ["ravi@x.com"]
    assert "Ravi Reviewer" in c.get(f"/ap/{req['id']}").text
    # Not on the reviewer list, or the same person as the 1st approver: refused.
    assert "Choose the reviewer" in _submit(c, reviewer_id="ap1").json()["errors"]
    env["db"].tables["ap_approvers"].append({"id": "ap7", "entity": "*", "step": "approver", "name": "Ravi Reviewer",
                                             "email": "ravi@x.com", "active": True})
    r = _submit(c, reviewer_id="rv2", approver_id="ap7")
    assert r.status_code == 422 and "both the reviewer and the 1st approver" in r.json()["errors"][0]
    # None chosen (recurring bills, older forms): the whole reviewer list, as before.
    assert _submit(c, invoice_number="INV-POOL-2").status_code == 200
    req = env["db"].tables["ap_requests"][-1]
    assert "reviewer" not in req["approval_route"]
    assert sorted(t["approver_email"] for t in tokens() if t["request_id"] == req["id"] and t["approver_role"] == "reviewer") \
        == ["ravi@x.com", "rita@x.com"]



def test_chosen_reviewer_must_still_be_a_reviewer_for_a_recurring_bill():
    from app.services import ap_route
    rows = [dict(r) for r in APPROVER_ROWS]
    route, errors = ap_route.build(rows, "HCSSB", "u1@x.com", approver_id="ap1", reviewer_id="rv2")
    assert not errors and route["reviewer"]["email"] == "ravi@x.com"
    assert ap_route.describe(route).startswith("Reviewer: Ravi Reviewer → 1st Approver: Adam Approver")
    assert ap_route.recheck(rows, "HCSSB", "u1@x.com", route) == []
    next(r for r in rows if r["id"] == "rv2")["active"] = False
    assert ap_route.recheck(rows, "HCSSB", "u1@x.com", route) == ["Ravi Reviewer is no longer a reviewer for HCSSB"]
