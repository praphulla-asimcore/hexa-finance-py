"""Purchase requests: PR → approval → Zoho PO → bill against the PO.
Run: python -m pytest tests/test_ap_pr.py
"""
import io
import json
import re
from datetime import date, timedelta

import pytest

from app.routers import ap as ap_router
from app.routers import ap_pr as pr_router
from app.services import ap as bills
from app.services import ap_pr as rules
from app.services import ap_route as route_rules

from test_ap import ACCOUNTS, VENDORS, _client, env  # noqa: F401  (env is a fixture)

TODAY = date(2026, 12, 8)
QUOTE = {"data": b"%PDF-1.4 quote", "name": "quote.pdf", "mime": "application/pdf"}


def _form(**kw):
    f = {"entity": "HCSSB", "title": "Five laptops for the payroll team", "vendor_id": "V1", "currency": "",
         "needed_by": "2026-12-20", "fund_type": "operational", "department": "finance",
         "business_purpose": "New payroll analysts start in January and need laptops",
         "exchange_rate": "", "single_source_reason": "",
         "lines": [{"account_id": "A2", "description": "Laptop 14in", "quantity": "5", "rate": "1,000"}]}
    f.update(kw)
    return f


def _validate(form=None, docs=(QUOTE,), bands=()):
    return rules.validate_pr(form or _form(), vendors=VENDORS, accounts=ACCOUNTS, today=TODAY,
                             documents=list(docs), bands=list(bands))


# ─── Rules ────────────────────────────────────────────────────────────────────

def test_valid_pr_is_cleaned():
    clean, errors = _validate()
    assert errors == []
    assert clean["lines"][0]["amount"] == 5000.0 and clean["total_amount"] == 5000.0
    assert clean["vendor_name"] == "Acme Supplies" and clean["currency"] == "MYR"
    assert clean["total_base"] == 5000.0 and clean["needed_by"] == "2026-12-20"


def test_vendor_is_optional_then_currency_is_chosen():
    clean, errors = _validate(_form(vendor_id="", currency="USD", exchange_rate="4.5"))
    assert errors == []
    assert clean["vendor_id"] is None and clean["currency"] == "USD" and clean["total_base"] == 22500.0
    _, errors = _validate(_form(vendor_id="", currency="USD"))
    assert any("exchange rate" in e for e in errors)


@pytest.mark.parametrize("change,message", [
    ({"title": ""}, "what you want to buy"),
    ({"needed_by": "2026-12-01"}, "past"),
    ({"fund_type": "x"}, "fund type"),
    ({"business_purpose": "short"}, "justification"),
    ({"vendor_id": "NOPE"}, "vendor list"),
    ({"lines": [{"account_id": "A3", "description": "x", "quantity": "1", "rate": "5"}]}, "expense account"),
    ({"lines": [{"account_id": "A2", "description": "x", "quantity": "0", "rate": "5"}]}, "quantity"),
    ({"lines": []}, "at least one item"),
])
def test_invalid_prs_are_refused(change, message):
    _, errors = _validate(_form(**change))
    assert any(message in e for e in errors), errors


def test_quotation_bands_and_single_source_reason():
    bands = [(1000, 1), (4000, 3)]
    assert rules.quotes_required(5000, bands) == 3 and rules.quotes_required(2000, bands) == 1
    assert rules.quotes_required(500, bands) == 0
    _, errors = _validate(bands=bands)
    assert any("needs 3 quotations" in e for e in errors)
    clean, errors = _validate(_form(single_source_reason="Sole authorised distributor for this model in MY"),
                              bands=bands)
    assert errors == [] and clean["quotes_required"] == 3 and clean["single_source_reason"]


def test_po_payload():
    clean, _ = _validate()
    pr = {**clean, "reference": "PR-HCSSB-2026-0001", "prepared_by_name": "Ann", "reviewer_name": "Rev"}
    p = rules.po_payload(pr, "V1", TODAY)
    assert p["vendor_id"] == "V1" and p["reference_number"] == "PR-HCSSB-2026-0001"
    assert p["line_items"] == [{"account_id": "A2", "description": "Laptop 14in", "quantity": 5.0, "rate": 1000.0}]
    assert p["delivery_date"] == "2026-12-20" and "Ann → Rev" in p["notes"]


def test_match_bill_against_po():
    pr = {"reference": "PR-1", "status": rules.PO_ISSUED, "entity": "HCSSB", "vendor_id": "V1",
          "vendor_name": "Acme", "currency": "MYR", "total_amount": 5000.0, "zoho_po_number": "PO-7"}
    kw = dict(entity="HCSSB", vendor_id="V1", currency="MYR")
    m, e = rules.match_bill(pr, gross=3000, billed=0, **kw)
    assert e == [] and m["status"] == "matched" and m["remaining"] == 5000
    m, _ = rules.match_bill(pr, gross=3200, billed=2000, **kw)     # 200 over, inside 5% of 5000
    assert m["status"] == "matched" and m["overBy"] == 200
    m, _ = rules.match_bill(pr, gross=3300, billed=2000, **kw)
    assert m["status"] == "over" and "Exceeds PO PO-7 by MYR 300.00" in m["message"]
    _, e = rules.match_bill(pr, gross=1, billed=0, entity="HCSSB", vendor_id="V2", currency="MYR")
    assert any("choose that vendor" in x for x in e)
    _, e = rules.match_bill({**pr, "status": rules.CLOSED}, gross=1, billed=0, **kw)
    assert any("no open PO" in x for x in e)


def test_billed_against_ignores_rejected():
    reqs = [{"pr_id": "P", "status": bills.BILL_CREATED, "gross_amount": 100},
            {"pr_id": "P", "status": bills.REJECTED, "gross_amount": 900},
            {"pr_id": "Q", "status": bills.BILL_CREATED, "gross_amount": 50}]
    assert rules.billed_against("P", reqs) == 100


def test_pr_required_threshold():
    assert rules.pr_required("HCSSB", 10001, {"HCSSB": 10000})
    assert not rules.pr_required("HCSSB", 10000, {"HCSSB": 10000})
    assert not rules.pr_required("HSSB", 99999, {"HCSSB": 10000})


# ─── Flow ─────────────────────────────────────────────────────────────────────

@pytest.fixture
def penv(env, monkeypatch):
    pos, opened, attached, sent = [], [], [], []

    async def vendors(_org):
        return VENDORS

    async def accounts(_org):
        return ACCOUNTS

    async def create_po(org, payload):
        if penv_state.get("fail"):
            raise RuntimeError("Zoho PO says no")
        pos.append((org, payload))
        return {"purchaseorder_id": f"PO{len(pos)}", "purchaseorder_number": f"PO-0000{len(pos)}"}

    async def mark_open(org, po_id):
        opened.append(po_id)

    async def attach(org, po_id, data, name, mime):
        attached.append((po_id, name))

    async def delete_po(org, po_id):
        deleted_pos.append(po_id)
        return {"code": 0}

    deleted_pos = []
    monkeypatch.setattr(pr_router, "delete_purchase_order", delete_po)

    penv_state = {}
    monkeypatch.setattr(pr_router, "fetch_vendors", vendors)
    monkeypatch.setattr(pr_router, "fetch_accounts", accounts)
    monkeypatch.setattr(pr_router, "create_purchase_order", create_po)
    monkeypatch.setattr(pr_router, "mark_purchase_order_open", mark_open)
    monkeypatch.setattr(pr_router, "attach_purchase_order_document", attach)
    monkeypatch.setattr(pr_router, "email_pr_approval", lambda to, n, role, pr, url: sent.append(("approval", to, role, url)))
    monkeypatch.setattr(pr_router, "email_pr_outcome", lambda to, pr, title, body: sent.append(("outcome", to, title)))
    return {**env, "pos": pos, "opened": opened, "po_attached": attached, "pr_sent": sent, "pstate": penv_state,
            "deleted_pos": deleted_pos}


def _raise_pr(client, amount="1000", qty="5", vendor="V1", approver_id="ap1", **kw):
    # The route checks needed-by against the real date, so keep it in the future.
    kw.setdefault("needed_by", (date.today() + timedelta(days=30)).isoformat())
    data = {k: v for k, v in _form(vendor_id=vendor, **kw).items() if k != "lines"}
    data.update(approver_id=approver_id)
    data["lines"] = json.dumps([{"account_id": "A2", "description": "Laptop", "quantity": qty, "rate": amount}])
    return client.post("/api/ap/pr", data=data, files=[("documents", ("q1.pdf", b"%PDF-1.4 q1", "application/pdf")),
                                                       ("documents", ("q2.pdf", b"%PDF-1.4 q2", "application/pdf"))])


def _pr_token(penv, role):
    return next(t["token"] for t in penv["db"].tables["ap_pr_approval_tokens"]
                if t["approver_role"] == role and t["status"] == "pending")


def _approve_pr(penv, client=None):
    """Approve every PR step still pending, in order; the last response."""
    c, r = client or _client("approver", "fin"), None
    for role in ("reviewer", "approver", "finance"):
        tok = next((t["token"] for t in penv["db"].tables.get("ap_pr_approval_tokens", [])
                    if t["approver_role"] == role and t["status"] == "pending"), None)
        if tok:
            r = c.post(f"/ap/pr-approve/{tok}", data={"action": "approve"})
    return r


def _bill_against(client, pr_id, amount, invoice="INV-PO-1", **extra):
    data = {**extra, "entity": "HCSSB", "vendor_id": "V1", "invoice_number": invoice, "invoice_date": "2026-12-01",
            "due_date": "2026-12-31", "fund_type": "operational",
            "business_purpose": "Laptops delivered against the approved purchase order",
            "contract_on_file": "na", "vendor_registration": "yes", "pr_id": pr_id,
            "lines": json.dumps([{"account_id": "A2", "description": "Laptops", "amount": amount}])}
    return client.post("/api/ap/requests", data=data,
                       files={"document": ("inv.pdf", b"%PDF-1.4 inv", "application/pdf")})


def test_pr_route_issues_po_then_matched_bill_needs_finance_only(penv):
    c = _client()
    r = _raise_pr(c, qty="12")
    assert r.status_code == 200, r.text
    pr = penv["db"].tables["ap_purchase_requests"][0]
    assert re.fullmatch(r"HCSSB-\d{4}-\d{4}-085", pr["reference"])        # continues the Google Sheet (084)
    assert pr["department"] == "Finance" and pr["approval_route"]["steps"] == ["reviewer", "approver", "finance"]
    assert [d["name"] for d in pr["documents"]] == ["q1.pdf", "q2.pdf"]
    assert sorted(m[1] for m in penv["pr_sent"] if m[2] == "Reviewer") == ["ravi@x.com", "rita@x.com"]

    tok = next(t["token"] for t in penv["db"].tables["ap_pr_approval_tokens"]
               if t["approver_role"] == "reviewer" and t["approver_email"] == "rita@x.com")
    assert "Approve" in c.get(f"/ap/pr-approve/{tok}").text
    c.post(f"/ap/pr-approve/{tok}", data={"action": "approve"})
    assert pr["status"] == rules.PENDING_APPROVAL and pr["reviewer_name"] == "Rita Reviewer"
    assert penv["pr_sent"][-1][:3] == ("approval", "adam@x.com", "1st Approver")
    c.post(f"/ap/pr-approve/{_pr_token(penv, 'approver')}", data={"action": "approve"})
    assert pr["status"] == rules.PENDING_FINAL and pr["first_approver_name"] == "Adam Approver"
    assert penv["pos"] == []
    r = c.post(f"/ap/pr-approve/{_pr_token(penv, 'finance')}", data={"action": "approve"})
    assert "Purchase Order PO-00001 was created" in r.text
    assert pr["status"] == rules.PO_ISSUED and pr["zoho_po_id"] == "PO1"
    assert penv["opened"] == ["PO1"] and [n for _, n in penv["po_attached"]] == ["q1.pdf", "q2.pdf"]
    assert penv["pos"][0][1]["reference_number"] == pr["reference"]

    # The bill form lists the open PO with what is left.
    pos = c.get("/api/ap/pr/open?entity=HCSSB").json()["pos"]
    assert pos[0]["id"] == pr["id"] and pos[0]["remaining"] == 12000

    # Finance raises the 12,000 bill against the PO: matched → Finance Approval only.
    r = _bill_against(c, pr["id"], "12000")
    assert r.status_code == 200, r.text
    bill = penv["db"].tables["ap_requests"][0]
    assert bill["pr_id"] == pr["id"] and bill["po_match"]["status"] == "matched"
    assert bill["approval_route"] == {"steps": ["finance"]} and bill["status"] == bills.PENDING_FINAL
    from test_ap import _token
    assert [t["approver_role"] for t in penv["db"].tables["ap_approval_tokens"]] == ["finance"]
    c.post(f"/ap/approve/{_token(penv, 'finance')}", data={"action": "approve"})
    assert bill["final_approver_name"] == "Fiona Finance"
    assert bill["status"] == bills.BILL_CREATED
    assert penv["bills"][-1][1]["purchaseorder_ids"] == ["PO1"]
    assert pr["status"] == rules.CLOSED and pr["close_reason"] == "Fully billed"


def test_bill_over_po_goes_through_full_route(penv):
    c = _client()
    _raise_pr(c, qty="5")                                         # 5,000
    pr = penv["db"].tables["ap_purchase_requests"][0]
    _approve_pr(penv)
    assert pr["status"] == rules.PO_ISSUED
    r = _bill_against(c, pr["id"], "11000", approver_id="")
    assert r.status_code == 422 and "Choose the 1st approver" in r.text    # over the PO: the full route
    r = _bill_against(c, pr["id"], "11000", approver_id="ap1")
    assert r.status_code == 200, r.text
    bill = penv["db"].tables["ap_requests"][0]
    assert bill["po_match"]["status"] == "over" and bill["status"] == bills.PENDING_REVIEW
    assert bill["approval_route"]["steps"] == ["reviewer", "approver", "finance"]
    assert pr["status"] == rules.PO_ISSUED


def test_only_the_entitys_finance_executive_raises_bills_against_a_po(penv):
    c = _client()
    _raise_pr(c)
    pr = penv["db"].tables["ap_purchase_requests"][0]
    _approve_pr(penv)
    for other in (_client("ap_preparer", "staff"), _client("preparer", "otherexec")):   # not HCSSB's executive
        assert other.get("/api/ap/pr/open?entity=HCSSB").json()["pos"] == []
        r = _bill_against(other, pr["id"], "1000")
        assert r.status_code == 403 and "HCSSB's Finance Executive" in r.text
        assert "Raise bill against this PO" not in other.get(f"/ap/pr/{pr['id']}").text
    assert "Raise bill against this PO" in c.get(f"/ap/pr/{pr['id']}").text
    assert _client("admin", "adm").get("/api/ap/pr/open?entity=HCSSB").json()["pos"]       # admin may


def test_bill_against_wrong_vendor_po_is_refused(penv):
    c = _client()
    _raise_pr(c)
    pr = penv["db"].tables["ap_purchase_requests"][0]
    _approve_pr(penv)
    pr["vendor_id"] = "V9"
    r = _bill_against(c, pr["id"], "100")
    assert r.status_code == 422 and "choose that vendor" in r.text


def test_big_bill_without_po_is_refused_when_configured(penv, monkeypatch):
    from app.services import ap_pr
    monkeypatch.setattr(ap_pr, "AP_PR_REQUIRED_ABOVE", {"HCSSB": 2000})
    from test_ap import _submit
    r = _submit(_client(), amount="5000")
    assert r.status_code == 422 and "purchase request" in r.text
    assert _submit(_client(), amount="1500", invoice_number="INV-SMALL").status_code == 200


def test_pr_without_vendor_finance_issues_po(penv):
    c = _client()
    _raise_pr(c, vendor="")
    pr = penv["db"].tables["ap_purchase_requests"][0]
    r = _approve_pr(penv)
    assert "Finance will choose" in r.text and pr["status"] == rules.APPROVED and not penv["pos"]
    assert _client(role="ap_preparer", uid="u2").post(f"/api/ap/pr/{pr['id']}/issue-po",
                                                      data={"vendor_id": "V1"}).status_code == 403
    r = c.post(f"/api/ap/pr/{pr['id']}/issue-po", data={"vendor_id": "V2"})      # USD vendor, MYR PR
    assert r.status_code == 422 and "bills in USD" in r.text
    r = c.post(f"/api/ap/pr/{pr['id']}/issue-po", data={"vendor_id": "V1"})
    assert r.status_code == 200, r.text
    assert pr["status"] == rules.PO_ISSUED and pr["vendor_name"] == "Acme Supplies"


def test_po_failure_then_retry_and_close(penv):
    c = _client()
    _raise_pr(c)
    pr = penv["db"].tables["ap_purchase_requests"][0]
    penv["pstate"]["fail"] = True
    r = _approve_pr(penv)
    assert "Zoho PO not created" in r.text and pr["status"] == rules.PO_FAILED
    penv["pstate"]["fail"] = False
    assert c.post(f"/api/ap/pr/{pr['id']}/issue-po").status_code == 200
    assert pr["status"] == rules.PO_ISSUED
    assert c.post(f"/api/ap/pr/{pr['id']}/close", data={"reason": "x"}).status_code == 422
    assert c.post(f"/api/ap/pr/{pr['id']}/close", data={"reason": "Vendor delivered 4 of 5"}).status_code == 200
    assert pr["status"] == rules.CLOSED


def test_reject_and_cancel(penv):
    c = _client()
    _raise_pr(c)
    pr = penv["db"].tables["ap_purchase_requests"][0]
    tok = _pr_token(penv, "reviewer")
    assert "Comment needed" in c.post(f"/ap/pr-approve/{tok}", data={"action": "reject"}).text
    c.post(f"/ap/pr-approve/{tok}", data={"action": "reject", "comment": "Use the spare laptops"})
    assert pr["status"] == rules.REJECTED and "spare" in pr["rejection_reason"]
    _raise_pr(c)
    pr2 = penv["db"].tables["ap_purchase_requests"][1]
    assert _client(uid="other").post(f"/api/ap/pr/{pr2['id']}/cancel").status_code == 403
    assert c.post(f"/api/ap/pr/{pr2['id']}/cancel").status_code == 200
    assert pr2["status"] == rules.CANCELLED
    assert all(t["status"] != "pending" for t in penv["db"].tables["ap_pr_approval_tokens"] if t["pr_id"] == pr2["id"])


def test_pages_render(penv):
    c = _client()
    _raise_pr(c)
    pr = penv["db"].tables["ap_purchase_requests"][0]
    for url in ("/ap/pr", "/ap/pr/new", f"/ap/pr/{pr['id']}", f"/ap/new?pr={pr['id']}"):
        r = c.get(url)
        assert r.status_code == 200, (url, r.text[:300])
    assert pr["reference"] in c.get("/ap/pr").text
    assert c.get(f"/api/ap/pr/{pr['id']}/documents/1").content == b"%PDF-1.4 q2"
    assert _client(role="ap_preparer", uid="u2").get(f"/ap/pr/{pr['id']}").status_code == 404


def test_admin_deletes_bill_then_pr_and_both_go_from_zoho(penv):
    from test_ap import _token
    c = _client()
    _raise_pr(c, qty="12")
    pr = penv["db"].tables["ap_purchase_requests"][0]
    _approve_pr(penv)
    _bill_against(c, pr["id"], "12000")
    c.post(f"/ap/approve/{_token(penv, 'finance')}", data={"action": "approve"})
    bill = penv["db"].tables["ap_requests"][0]
    assert pr["status"] == rules.CLOSED and bill["status"] == bills.BILL_CREATED

    admin = _client("admin", "adm")
    r = admin.post(f"/api/ap/pr/{pr['id']}/delete")
    assert r.status_code == 409 and bill["reference"] in r.json()["error"]       # its bill first
    assert "Can&#39;t delete" in admin.get(f"/ap/pr/{pr['id']}").text or "Can't delete" in admin.get(f"/ap/pr/{pr['id']}").text

    assert admin.post(f"/api/ap/requests/{bill['id']}/delete").status_code == 200
    assert penv["deleted"] == ["B1"] and bill["status"] == bills.DELETED
    assert pr["status"] == rules.PO_ISSUED and not pr["close_reason"]             # open again

    assert _client("approver", "fin").post(f"/api/ap/pr/{pr['id']}/delete").status_code == 403
    assert admin.post(f"/api/ap/pr/{pr['id']}/delete").status_code == 200
    assert penv["deleted_pos"] == ["PO1"] and pr["status"] == rules.DELETED
    assert pr["reference"] not in admin.get("/ap/pr").text
    assert "PR_DELETED" in [e["event_type"] for e in penv["db"].tables["ap_audit_log"]]


def test_pr_tracking_number_continues_the_sheet_across_entities():
    d = date(2026, 12, 9)
    assert rules.next_reference([], "HSSB", d) == "HSSB-2026-1209-085"
    refs = ["HSSB-2026-1209-085", "HNPL-2026-1210-086", "PR-HSSB-2026-0001"]      # old APEX numbers don't count
    assert rules.next_reference(refs, "DATACRATS", date(2027, 1, 2)) == "DATACRATS-2027-0102-087"
    assert rules.next_reference(["HCI-2027-0301-999"], "HCI", date(2027, 3, 1)) == "HCI-2027-0301-1000"
    assert rules.next_reference([], "HSSB", d, start=0) == "HSSB-2026-1209-001"


def test_pr_needs_a_department():
    clean, errors = _validate(_form(department=""))
    assert clean is None and "Choose your department" in errors
    clean, errors = _validate(_form(department="Marketing"))
    assert "Choose your department" in errors
    clean, errors = _validate(_form(department="hr  department"))
    assert not errors and clean["department"] == "HR Department"


def test_pr_number_uses_the_entitys_own_date():
    from datetime import datetime, timezone
    from unittest import mock
    from app.routers import ap_pr as r
    # 19:00 UTC on 9 Dec: the server's date is the 9th, but it is already the 10th in Asia
    fixed = datetime(2026, 12, 9, 19, 0, tzinfo=timezone.utc)

    class FakeDT(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed.astimezone(tz) if tz else fixed.replace(tzinfo=None)
    with mock.patch.object(r, "datetime", FakeDT):
        assert r.local_today("HNPL") == date(2026, 12, 10)
        assert r.local_today("HSSB") == date(2026, 12, 10)       # +8
        assert r.local_today("PTHIT") == date(2026, 12, 10)      # +7 → 02:00


def test_pr_export_has_the_sheet_columns(penv):
    c = _client()
    _raise_pr(c, qty="12")
    r = c.get("/api/ap/pr/export.xlsx")
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/vnd.openxmlformats")
    from io import BytesIO
    from openpyxl import load_workbook
    ws = load_workbook(BytesIO(r.content)).active
    rows = list(ws.values)
    assert list(rows[0][:12]) == ["No.", "Tracking Number", "Date Submitted", "Entity", "Country", "Requestor Name",
                                  "Department", "Item / Description", "Quantity", "Currency", "Estimated Cost", "Status"]
    assert rows[1][0] == 85 and rows[1][3] == "HCSSB" and rows[1][4] == "Malaysia" and rows[1][6] == "Finance"
    assert rows[1][8] == 12 and rows[1][10] == 12000


def test_pr_downloads_as_pdf_with_its_approvals_po_and_bills(penv):
    from pypdf import PdfReader
    c = _client()
    _raise_pr(c, qty="12")
    pr = penv["db"].tables["ap_purchase_requests"][0]
    _approve_pr(penv)
    _bill_against(c, pr["id"], "5000")
    assert "Download PDF" in c.get(f"/ap/pr/{pr['id']}").text
    r = c.get(f"/api/ap/pr/{pr['id']}/pdf")
    assert r.status_code == 200 and r.headers["content-type"] == "application/pdf"
    assert r.headers["content-disposition"] == f'attachment; filename="{pr["reference"]}.pdf"'
    text = " ".join(p.extract_text() for p in PdfReader(io.BytesIO(r.content)).pages)
    for want in (pr["reference"], "Approved · PO issued", "Laptop", "Ravi Reviewer", "Adam Approver",
                 "Fiona Finance", "PO-00001", "q1.pdf", "Billed so far", "INV-PO-1", "AUDIT TRAIL",
                 "Subtotal", "Page 1 of"):
        assert want in text, want
    assert _client(role="ap_preparer", uid="u2").get(f"/api/ap/pr/{pr['id']}/pdf").status_code == 404
    reader = PdfReader(io.BytesIO(r.content))
    assert reader.metadata.title == f"{pr['reference']} — Purchase Request"
    assert reader.pages[0]["/Resources"].get_object().get("/XObject")   # the Hexa logo


def test_pr_pdf_shows_where_each_decision_was_made(penv):
    import io
    from pypdf import PdfReader
    c = _client()
    assert _raise_pr(c).status_code == 200
    a = _client("approver", "fin")
    for role, ip in (("reviewer", "203.0.113.7"), ("approver", "198.51.100.23"), ("finance", "192.0.2.44")):
        tok = next(t["token"] for t in penv["db"].tables["ap_pr_approval_tokens"]
                   if t["approver_role"] == role and t["status"] == "pending")
        a.post(f"/ap/pr-approve/{tok}", data={"action": "approve"}, headers={"x-forwarded-for": f"{ip}, 10.0.0.1"})
    pr = penv["db"].tables["ap_purchase_requests"][0]
    text = "".join(p.extract_text() for p in PdfReader(io.BytesIO(c.get(f"/api/ap/pr/{pr['id']}/pdf").content)).pages)
    assert "IP address" in text
    for ip in ("203.0.113.7", "198.51.100.23", "192.0.2.44"):
        assert text.count(ip) >= 2, ip            # in the approvals table and in the audit trail


def test_first_approver_also_gives_finance_approval_when_nobody_else_is_left(penv):
    """28 Dec 2026: the Finance list is only the preparer and the 1st
    Approver (Ali raises an HSSB PR, Finance list Ali and Dato Thiru, Thiru
    1st Approver). The PR goes through: Thiru takes Finance too. The
    preparer never approves their own request."""
    rows = penv["db"].tables["ap_approvers"]
    rows[:] = [r for r in rows if r["step"] != "finance"]
    rows += [{"id": "fn7", "entity": "*", "step": "finance", "name": "U1", "email": "u1@x.com", "active": True},
             {"id": "fn8", "entity": "*", "step": "finance", "name": "Adam Approver", "email": "adam@x.com", "active": True}]
    r = _raise_pr(_client(), approver_id="ap1")                       # u1 raises it, Adam is the 1st Approver
    assert r.status_code == 200, r.text
    assert route_rules.step_pool(rows, "HCSSB", {"steps": route_rules.FULL_ROUTE,
                                                 route_rules.APPROVER: {"name": "Adam Approver", "email": "adam@x.com"}},
                                 route_rules.FINANCE, "u1@x.com") == [{"name": "Adam Approver", "email": "adam@x.com"}]
    _approve_pr(penv)
    fin = [t for t in penv["db"].tables["ap_pr_approval_tokens"] if t["approver_role"] == "finance"]
    assert [t["approver_email"] for t in fin] == ["adam@x.com"]
    # with someone else on the list, the 1st Approver doesn't take Finance as well
    rows.append({"id": "fn9", "entity": "*", "step": "finance", "name": "Fiona Finance", "email": "fiona@x.com", "active": True})
    assert route_rules.step_pool(rows, "HCSSB", {"steps": route_rules.FULL_ROUTE,
                                                 route_rules.APPROVER: {"name": "Adam Approver", "email": "adam@x.com"}},
                                 route_rules.FINANCE, "u1@x.com") == [{"name": "Fiona Finance", "email": "fiona@x.com"}]
    # the preparer alone on the list: still refused
    rows[:] = [r for r in rows if r["id"] not in ("fn8", "fn9")]
    r = _raise_pr(_client(), approver_id="ap1")
    assert r.status_code == 422 and "No finance approver" in r.json()["errors"][0]
