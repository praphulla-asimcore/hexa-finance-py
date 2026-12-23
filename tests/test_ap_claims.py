"""Staff claims: an employee paid several vendors for business spend; the
claim is raised against the approved PR, booked as a Zoho bill to the
employee and repaid by bank transfer.
Run: python -m pytest tests/test_ap_claims.py
"""
import io
import json
from datetime import date, timedelta

import pytest
from PIL import Image
from pypdf import PdfReader
from reportlab.pdfgen import canvas

from app.routers import ap as ap_router
from app.services import ap as bills
from app.services import ap_pr as rules

from test_ap import ACCOUNTS, VENDORS, _client, env  # noqa: F401  (env is a fixture)
from test_ap_pr import _approve_pr, _raise_pr, penv  # noqa: F401  (penv is a fixture)

EMPLOYEE = {"id": "E1", "name": "Praphulla Subedi", "currency": "MYR"}
TODAY = date.today()


def _pdf(text="Receipt") -> bytes:
    buf = io.BytesIO()
    c = canvas.Canvas(buf)
    c.drawString(72, 720, text)
    c.showPage()
    c.save()
    return buf.getvalue()


def _png() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (300, 500), "white").save(buf, "PNG")
    return buf.getvalue()


@pytest.fixture
def cenv(penv, monkeypatch):
    async def vendors(_org):
        return VENDORS + [EMPLOYEE]
    monkeypatch.setattr(ap_router, "fetch_vendors", vendors)
    return penv


def _lines(*amounts):
    day = (TODAY - timedelta(days=3)).isoformat()
    shops = ["AirAsia", "Hotel Jen", "Grab"]
    return [{"date": day, "merchant": shops[i % 3], "description": f"Trip item {i + 1}", "account_id": "A1",
             "amount": str(a)} for i, a in enumerate(amounts)]


def _claim(client, pr_id, *amounts, receipts=None, **extra):
    data = {"kind": "claim", "entity": "HCSSB", "vendor_id": "E1", "pr_id": pr_id,
            "business_purpose": "Client visit to Penang, flights hotel and transport", "fund_type": "operational",
            "lines": json.dumps(_lines(*amounts)), **extra}
    files = receipts if receipts is not None else [("receipts", ("flight.pdf", _pdf("AirAsia"), "application/pdf")),
                                                    ("receipts", ("hotel.png", _png(), "image/png"))]
    return client.post("/api/ap/requests", data=data, files=files)


def _approved_pr(cenv, amount="1000"):
    """An approved PR with no vendor: the spend is approved, the employee pays."""
    c = _client()
    assert _raise_pr(c, amount=amount, qty="1", vendor="").status_code == 200
    _approve_pr(cenv)
    pr = cenv["db"].tables["ap_purchase_requests"][-1]
    assert pr["status"] == rules.APPROVED
    return pr


def test_claim_lines_are_checked():
    v = dict(vendors=VENDORS + [EMPLOYEE], accounts=ACCOUNTS, today=TODAY)
    form = {"entity": "HCSSB", "vendor_id": "E1", "business_purpose": "Client visit", "fund_type": "operational"}
    rec = [{"data": b"x", "name": "r.pdf", "mime": "application/pdf"}]
    clean, errors = bills.validate_claim({**form, "lines": _lines(100, 50)}, receipts=rec, **v)
    assert not errors and clean["kind"] == "claim" and clean["gross_amount"] == 150
    assert clean["lines"][0]["merchant"] == "AirAsia" and "AirAsia · Trip item 1" in clean["lines"][0]["description"]
    assert clean["invoice_number"].startswith("CLAIM-") and clean["contract_on_file"] == "na"
    future = [{**_lines(10)[0], "date": (TODAY + timedelta(days=2)).isoformat(), "merchant": ""}]
    _, errors = bills.validate_claim({**form, "lines": future, "business_purpose": "x"}, receipts=[], **v)
    assert "Line 1: the receipt date can't be in the future" in errors
    assert "Line 1: who was paid (the shop, airline, hotel…)" in errors
    assert "Attach the receipts (PDF, JPG or PNG)" in errors and "Say what the spend was for" in errors
    _, errors = bills.validate_claim({**form, "vendor_id": "nobody", "lines": []}, receipts=rec, **v)
    assert "Add at least one receipt line" in errors
    assert any(e.startswith("Choose who is repaid: the employee's contact") for e in errors)


def test_claim_within_pr_needs_finance_only_and_books_a_bill_to_the_employee(cenv):
    pr = _approved_pr(cenv)
    c = _client()
    r = _claim(c, pr["id"], "389", "180", "43.40")
    assert r.status_code == 200, r.text
    req = cenv["db"].tables["ap_requests"][-1]
    assert req["kind"] == "claim" and req["vendor_name"] == "Praphulla Subedi" and req["gross_amount"] == 612.4
    assert req["status"] == bills.PENDING_FINAL and req["approval_route"]["steps"] == ["finance"]
    assert req["po_match"]["status"] == "matched" and "Within PR" in req["po_match"]["message"]
    assert req["amount_check"]["status"] == "claim"
    # One PDF: the cover, then the receipt PDF's page and the photo on its own page.
    pdf = PdfReader(io.BytesIO(__import__("base64").b64decode(req["document_data"])))
    assert len(pdf.pages) == 3 and "Staff claim" in pdf.pages[0].extract_text()
    assert "AirAsia" in pdf.pages[0].extract_text() and "AirAsia" in pdf.pages[1].extract_text()
    page = c.get(f"/ap/{req['id']}").text
    assert "Receipt lines" in page and "To repay" in page and "Staff claim" in page
    # Finance approves: a Zoho bill to the employee, a line per receipt, not tied to any PO.
    tok = next(t["token"] for t in cenv["db"].tables["ap_approval_tokens"] if t["status"] == "pending")
    assert "Repaid to <b>Praphulla Subedi</b>" in c.get(f"/ap/approve/{tok}").text
    c.post(f"/ap/approve/{tok}", data={"action": "approve"})
    org, payload = cenv["bills"][-1]
    assert payload["vendor_id"] == "E1" and len(payload["line_items"]) == 3 and "purchaseorder_ids" not in payload
    assert cenv["attached"][-1][2].startswith("Claim receipts CLAIM-")
    # The claim counts against the PR.
    left = c.get("/api/ap/pr/claimable?entity=HCSSB").json()["prs"][0]
    assert left["billed"] == 612.4 and left["remaining"] == 387.6
    assert "staff claim, Praphulla Subedi" in c.get(f"/ap/pr/{pr['id']}").text


def test_claim_over_the_pr_takes_the_full_route(cenv):
    pr = _approved_pr(cenv, amount="100")
    c = _client()
    r = _claim(c, pr["id"], "300", approver_id="")
    assert r.status_code == 422 and "Choose the 1st approver" in r.text
    assert _claim(c, pr["id"], "300", approver_id="ap1", reviewer_id="rv2").status_code == 200
    req = cenv["db"].tables["ap_requests"][-1]
    assert req["po_match"]["status"] == "over" and req["status"] == bills.PENDING_REVIEW


def test_claim_needs_an_approved_pr_in_its_currency(cenv):
    c = _client()
    r = _claim(c, "", "50")
    assert r.status_code == 422 and "raised against the approved purchase request" in r.text
    _raise_pr(c, amount="1000", qty="1", vendor="")           # not approved yet
    pending = cenv["db"].tables["ap_purchase_requests"][-1]
    r = _claim(c, pending["id"], "50")
    assert r.status_code == 422 and "not an approved purchase request" in r.text
    assert c.get("/api/ap/pr/claimable?entity=HCSSB").json()["prs"] == []
    r = _claim(c, pending["id"], "50", receipts=[("receipts", ("bad.pdf", b"not a pdf", "application/pdf"))])
    assert r.status_code == 422


def test_unreadable_receipt_is_named(cenv):
    pr = _approved_pr(cenv)
    r = _claim(_client(), pr["id"], "50", receipts=[("receipts", ("broken.pdf", b"%PDF-1.4 broken", "application/pdf"))])
    assert r.status_code == 422 and "broken.pdf could not be read as a receipt" in r.text


def test_claim_pages_render(cenv):
    pr = _approved_pr(cenv)
    c = _client()
    page = c.get("/ap/claims/new", headers={"HX-Request": "true"}).text
    assert "New staff claim" in page and 'name="reviewer_id"' in page and "go through payroll" in page
    assert f'"id": "{pr["id"]}"' in c.get(f"/ap/claims/new?pr={pr['id']}", headers={"HX-Request": "true"}).text
    assert "Raise staff claim" in c.get(f"/ap/pr/{pr['id']}").text
    assert "New staff claim" in c.get("/ap", headers={"HX-Request": "true"}).text


def test_claim_saved_as_a_draft_then_submitted(cenv):
    pr = _approved_pr(cenv)
    c = _client()
    data = {"kind_of_draft": "claim", "kind": "claim", "entity": "HCSSB", "vendor_id": "E1", "pr_id": pr["id"],
            "draft_label": "Praphulla Subedi · Penang", "business_purpose": "", "lines": json.dumps(_lines(100))}
    r = c.post("/api/ap/drafts", data=data, files=[("receipts", ("flight.pdf", _pdf("AirAsia"), "application/pdf")),
                                                    ("receipts", ("hotel.png", _png(), "image/png"))])
    assert r.status_code == 200, r.text
    d = cenv["db"].tables["ap_drafts"][-1]
    assert d["kind"] == "bill" and d["fields"]["kind"] == "claim" and [x["name"] for x in d["documents"]] == ["flight.pdf", "hotel.png"]
    assert not [q for q in cenv["db"].tables.get("ap_requests", []) if q.get("kind") == "claim"]    # nothing sent
    # Listed with the bill drafts, opening in the claim form; the bill form doesn't take it.
    page = c.get("/ap").text
    assert "Staff claim</span>" in page and f"/ap/claims/new?draft={d['id']}" in page
    form = c.get(f"/ap/claims/new?draft={d['id']}", headers={"HX-Request": "true"}).text
    assert "Your draft" in form and f'value="{d["id"]}"' in form and "Praphulla Subedi" in form
    assert c.get(f"/ap/new?draft={d['id']}").status_code == 404
    assert _client(uid="u2").get(f"/ap/claims/new?draft={d['id']}").status_code == 404
    assert c.get(f"/api/ap/drafts/{d['id']}/files/1").headers["content-type"] == "image/png"
    # Submitted: the claim is raised and the draft goes.
    assert _claim(c, pr["id"], "100", draft_id=d["id"]).status_code == 200
    assert not cenv["db"].tables["ap_drafts"]


def test_pr_for_staff_claims_has_no_po_and_takes_claims(cenv):
    c = _client()
    data = {"entity": "HCSSB", "title": "Penang client visit", "payment_mode": "claim", "vendor_id": "V1",   # vendor ignored
            "currency": "MYR", "needed_by": (date.today() + timedelta(days=10)).isoformat(), "fund_type": "operational",
            "department": "Finance", "business_purpose": "Flights, hotel and taxis for the Penang client visit next week",
            "approver_id": "ap1", "lines": json.dumps([{"account_id": "A2", "description": "Travel", "quantity": "1", "rate": "900000"}])}
    r = c.post("/api/ap/pr", data=data)                       # no quotations, even at an amount that would need them
    assert r.status_code == 200, r.text
    pr = cenv["db"].tables["ap_purchase_requests"][-1]
    assert pr["payment_mode"] == "claim" and pr["vendor_id"] is None and pr["quotes_required"] == 0
    _approve_pr(cenv)
    pr = cenv["db"].tables["ap_purchase_requests"][-1]
    assert pr["status"] == rules.APPROVED and not cenv["pos"]                     # approved, no PO
    assert rules.status_label(pr)[0] == "Approved — for staff claims"
    fin = _client("approver", "fin")
    assert fin.post(f"/api/ap/pr/{pr['id']}/issue-po").status_code == 409
    page = c.get(f"/ap/pr/{pr['id']}", headers={"HX-Request": "true"}).text
    assert "Approved for staff claims" in page and "Paid by" in page and "Issue purchase order" not in page
    assert "Staff claims</span>" in c.get("/ap/pr", headers={"HX-Request": "true"}).text
    pdf = c.get(f"/api/ap/pr/{pr['id']}/pdf").content
    text = "".join(p.extract_text() for p in PdfReader(io.BytesIO(pdf)).pages)
    assert "repaid by staff claims" in text and "Staff claims against this PR" in text
    # A claim against it, then finance closes it.
    assert _claim(c, pr["id"], "350").status_code == 200
    assert "Claimed so far" in c.get(f"/ap/pr/{pr['id']}", headers={"HX-Request": "true"}).text
    assert fin.post(f"/api/ap/pr/{pr['id']}/close", data={"reason": "Trip done, all claims in"}).status_code == 200
    assert cenv["db"].tables["ap_purchase_requests"][-1]["status"] == rules.CLOSED


def test_ordinary_pr_is_stored_without_payment_mode(cenv):
    assert _raise_pr(_client()).status_code == 200
    assert "payment_mode" not in cenv["db"].tables["ap_purchase_requests"][-1]       # works before db/ap_pr_claims.sql
