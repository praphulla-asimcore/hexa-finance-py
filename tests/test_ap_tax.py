"""AP: input tax, withholding tax, reporting tags, resubmission.
Run: python -m pytest tests/test_ap_tax.py
"""
import json

import pytest

from app.routers import ap as ap_router
from app.services import ap as rules

from test_ap import ACCOUNTS, PDF, TODAY, VENDORS, _approve_all, _client, _form, _token, env  # noqa: F401

ACCTS = ACCOUNTS + [{"id": "W1", "name": "Withholding Tax Payable", "type": "other_current_liability"}]
TAXES = [{"id": "T8", "name": "SST", "rate": 8.0}]
TAGS = [{"tag_id": "G1", "tag_name": "Client", "options": [{"id": "O1", "name": "Huawei"}, {"id": "O2", "name": "Amdocs"}]}]


def _v(**kw):
    return rules.validate_request(_form(**kw), vendors=VENDORS, accounts=ACCTS, today=TODAY, document=PDF,
                                  taxes=TAXES, tags=TAGS)


def test_tax_and_withholding_amounts():
    clean, errors = _v(lines=[{"account_id": "A1", "amount": "1000", "tax_id": "T8"},
                              {"account_id": "A2", "amount": "500"}], wht_code="WHT_109B_10",
                       tags=[{"tag_id": "G1", "option_id": "O1"}])
    assert errors == []
    assert (clean["subtotal"], clean["tax_total"], clean["gross_amount"]) == (1500.0, 80.0, 1580.0)
    assert clean["wht_amount"] == 150.0 and clean["total_amount"] == 1430.0      # WHT on the pre-tax amount
    assert clean["total_base"] == 1580.0                                         # limits use the invoice total
    assert clean["wht_account_id"] == "W1" and clean["tags"][0]["option_name"] == "Huawei"

    p = rules.bill_payload({**clean, "reference": "AP-1"})
    assert p["line_items"][0]["tax_id"] == "T8" and "tax_id" not in p["line_items"][1]
    assert p["line_items"][-1] == {"account_id": "W1", "rate": -150.0, "quantity": 1,
                                   "description": "WHT s.109B — non-resident services 10% withheld on 1,500.00",
                                   "tags": [{"tag_id": "G1", "tag_option_id": "O1"}]}
    assert all(li["tags"] == [{"tag_id": "G1", "tag_option_id": "O1"}] for li in p["line_items"])


def test_bad_tax_wht_and_tags_refused():
    _, errors = _v(lines=[{"account_id": "A1", "amount": "10", "tax_id": "NOPE"}])
    assert any("tax is not set up" in e for e in errors)
    _, errors = _v(wht_code="PPH23_2")                       # Indonesian WHT on a Malaysian entity
    assert any("not set up for this entity's country" in e for e in errors)
    _, errors = rules.validate_request(_form(wht_code="WHT_109B_10"), vendors=VENDORS, accounts=ACCOUNTS,
                                       today=TODAY, document=PDF)
    assert any("Withholding Tax Payable" in e for e in errors)   # account missing in Zoho → named
    _, errors = _v(tags=[{"tag_id": "G1", "option_id": "O9"}])
    assert any("reporting tag" in e for e in errors)


def test_payable_balance_uses_zoho_total():
    assert rules.payable_balance({"total_amount": 100, "zoho_bill_total": 99.99, "amount_paid": 40}) == 59.99
    assert rules.payable_balance({"total_amount": 100}) == 100.0


@pytest.fixture
def zoho_setup(env, monkeypatch):
    async def taxes(_org):
        return TAXES

    async def tags(_org):
        return TAGS

    async def accounts(_org):
        return ACCTS
    monkeypatch.setattr(ap_router, "fetch_taxes", taxes)
    monkeypatch.setattr(ap_router, "fetch_tags_with_options", tags)
    monkeypatch.setattr(ap_router, "fetch_accounts", accounts)
    return env


def _post(c, **extra):
    data = {k: v for k, v in _form().items() if k != "lines"}
    data.update(lines=json.dumps([{"account_id": "A1", "description": "Rent", "amount": "1000", "tax_id": "T8"}]),
                wht_code="WHT_109B_10", tags=json.dumps([{"tag_id": "G1", "option_id": "O2"}]),
                reviewer_id="rv1", approver_id="ap1", **extra)
    files = None if extra.get("resubmit_of") else {"document": ("inv.pdf", b"%PDF-1.4 x", "application/pdf")}
    return c.post("/api/ap/requests", data=data, files=files)


def test_flow_with_tax_creates_bill_with_zoho_total(zoho_setup):
    env = zoho_setup
    c = _client()
    assert _post(c).status_code == 200
    req = env["db"].tables["ap_requests"][0]
    assert req["total_amount"] == 980.0 and req["gross_amount"] == 1080.0
    page = c.get(f"/ap/approve/{_token(env, 'reviewer')}").text
    assert "Withholding tax" in page and "Due to vendor" in page and "Client: Amdocs" in page
    _approve_all(env, c)
    assert req["status"] == rules.BILL_CREATED and req["zoho_bill_total"] == 980.0
    assert env["bills"][0][1]["line_items"][-1]["rate"] == -100.0
    assert c.get("/api/ap/setup?entity=HCSSB").json()["wht"][0]["code"] == "WHT_109B_10"


def test_resubmit_rejected_reuses_invoice(zoho_setup):
    env = zoho_setup
    c = _client()
    _post(c)
    tok = _token(env, "reviewer")
    c.post(f"/ap/approve/{tok}", data={"action": "reject", "comment": "Wrong tag"})
    old = env["db"].tables["ap_requests"][0]
    page = c.get(f"/ap/new?from={old['id']}")
    assert page.status_code == 200 and "Resubmitting" in page.text
    assert _client(uid="other").get(f"/ap/new?from={old['id']}").status_code == 403
    r = _post(c, resubmit_of=old["id"])
    assert r.status_code == 200, r.text
    new = env["db"].tables["ap_requests"][1]
    assert new["resubmitted_from"] == old["id"] and old["resubmitted_as"] == new["id"]
    assert new["document_hash"] == old["document_hash"]
    assert _post(c, resubmit_of=old["id"]).status_code == 409          # only once


def test_fetch_taxes_keeps_zoho_active_taxes(monkeypatch):
    """Zoho sends status "Active" (capitalised): every active tax must reach the form."""
    import asyncio
    from app.services import zoho

    async def fake_get(org_id, path, params=None):
        assert path == "/settings/taxes"
        return {"taxes": [
            {"tax_id": "1", "tax_name": "VAT", "tax_percentage": 13, "status": "Active", "is_inactive": False},
            {"tax_id": "2", "tax_name": "SST", "tax_percentage": 8, "status": "Active"},
            {"tax_id": "3", "tax_name": "Old", "tax_percentage": 6, "status": "Inactive"},
            {"tax_id": "4", "tax_name": "Gone", "tax_percentage": 5, "status": "Active", "is_inactive": True},
            {"tax_id": "5", "tax_name": "[Shipping Charge] Sales Tax", "tax_percentage": 0, "status": "Active"},
        ]}
    monkeypatch.setattr(zoho, "_get", fake_get)
    assert asyncio.run(zoho.fetch_taxes("org")) == [{"id": "2", "name": "SST", "rate": 8.0},
                                                    {"id": "1", "name": "VAT", "rate": 13.0}]
