"""AP Inbox: emailed vendor invoices → draft AP – Overheads bills.
Run: python -m pytest tests/test_ap_inbox.py
"""
import base64
import copy
import json
from datetime import datetime, timedelta, timezone

import pytest

from app.config import ORGS
from app.routers import ap_inbox as inbox_router
from app.services import ap as rules
from app.services import ap_inbox as inbox
from app.services import invoice_reader
from tests.test_ap import ACCOUNTS, VENDORS, _client, _FakeDB, _Q, env  # noqa: F401  (env is a fixture)

KEY = "test-inbox-key"
PDF_BYTES = b"%PDF-1.4 emailed invoice"
READ = {"vendor_name": "Acme Supplies Sdn Bhd", "vendor_registration_no": "", "buyer_name": "Hexa Consulting Services Sdn. Bhd.",
        "buyer_registration_no": "", "invoice_number": "INV-777", "invoice_date": "2026-12-01", "due_date": "2026-12-31",
        "currency": "MYR", "subtotal": 1000.0, "tax_amount": 0.0, "total_amount": 1000.0, "bank_name": "",
        "bank_account_number": "", "bank_account_name": "",
        "line_items": [{"description": "Cleaning December", "amount": 600.0}, {"description": "Supplies", "amount": 400.0}],
        "is_invoice": True}


class _RQ(_Q):
    """Like Postgres UPDATE … RETURNING: an update returns the rows it changed."""

    def execute(self):
        if self.op == "update":
            hit = self._match()
            for r in hit:
                r.update(copy.deepcopy(self.payload))
            return type("R", (), {"data": [copy.deepcopy(r) for r in hit]})()
        return super().execute()


class _DB(_FakeDB):
    def from_(self, t):
        return _RQ(self, t)


@pytest.fixture
def ienv(env, monkeypatch):
    db = _DB()
    db.tables = env["db"].tables
    db.ids = env["db"].ids
    env["db"] = db
    monkeypatch.setattr(inbox_router.ap_router, "get_db", lambda: db)
    monkeypatch.setattr(inbox_router, "AP_INBOX_API_KEY", KEY)
    notes, reads = [], []

    def email(to, item, title, body, link, button):
        notes.append({"to": to, "title": title, "link": link, "id": item.get("id")})

    async def read_invoice(data, mime):
        reads.append(data)
        out = env["state"].get("read")
        if isinstance(out, Exception):
            raise out
        return copy.deepcopy(out or READ)

    monkeypatch.setattr(inbox_router, "email_ap_inbox", email)
    monkeypatch.setattr(invoice_reader, "enabled", lambda: True)
    monkeypatch.setattr(invoice_reader, "read_invoice", read_invoice)
    env.update(notes=notes, reads=reads)
    return env


def _ingest(c, msg="m1", name="inv.pdf", data=PDF_BYTES, mime="application/pdf", key=KEY, **att):
    a = {"name": name, "mime": mime, **att}
    if data is not None:
        a["data"] = base64.b64encode(data).decode()
    return c.post("/api/ap/inbox/ingest", headers={"X-Apex-Inbox-Key": key} if key else {},
                  json={"messageId": msg, "fromAddress": "billing@acme.com", "fromName": "Acme Billing",
                        "subject": "Invoice INV-777", "receivedAt": "2026-12-20T09:00:00Z", "attachment": a})


def _process(c):
    return c.post("/api/ap/inbox/process", headers={"X-Apex-Inbox-Key": KEY})


def _items(env):
    return env["db"].tables.get("ap_inbox_items", [])


# ─── Rules ────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("buyer, code", [
    ("HEXA CONSULTING SERVICES SDN. BHD.", "HCSSB"),
    ("Hexamatics Servcomm Sdn Bhd, Level 5, Menara X, Kuala Lumpur", "HSSB"),
    ("PT Hexamatics Info Tech", "PTHIT"),
    ("Karya Indah Sdn Bhd", "HEDU"),
    ("Hexamatics", None),                     # too vague: several entities
    ("Some Other Company Sdn Bhd", None),
    ("", None),
])
def test_entity_is_matched_only_when_clear(buyer, code):
    assert inbox.match_entity(buyer, ORGS) == code


def test_entity_alias_wins():
    assert inbox.match_entity("HSB Servcomm (KL)", ORGS, {"HSB Servcomm": "HSSB"}) == "HSSB"


def test_draft_lines_use_invoice_items_and_last_bills_accounts():
    last = {"reference": "AP-HCSSB-2026-0001", "lines": [{"account_id": "A1"}, {"account_id": "A9"}]}
    lines, notes = inbox.draft_lines(READ, last)
    assert [(l["account_id"], l["amount"]) for l in lines] == [("A1", 600.0), ("A9", 400.0)]
    assert notes == []


def test_draft_lines_with_tax_are_pre_tax_with_last_tax_code():
    read = {**READ, "subtotal": 1000.0, "tax_amount": 80.0, "total_amount": 1080.0}
    lines, notes = inbox.draft_lines(read, {"lines": [{"account_id": "A1", "tax_id": "T8"}]})
    assert [(l["amount"], l["tax_id"]) for l in lines] == [(600.0, "T8"), (400.0, "T8")]
    lines, notes = inbox.draft_lines(read, None)
    assert sum(l["amount"] for l in lines) == 1000.0 and all(not l["tax_id"] for l in lines)
    assert any("choose the tax code" in n for n in notes)


def test_draft_lines_fall_back_to_one_line_when_items_dont_add_up():
    read = {**READ, "line_items": [{"description": "x", "amount": 5.0}]}
    lines, _ = inbox.draft_lines(read, None)
    assert lines == [{"account_id": "", "description": "Invoice INV-777", "amount": 1000.0, "tax_id": ""}]


def test_missing_due_date_takes_the_last_bills_terms():
    last = {"reference": "AP-1", "invoice_date": "2026-10-01", "due_date": "2026-10-31", "lines": []}
    draft, notes = inbox.build_draft({**READ, "due_date": ""}, "HCSSB", VENDORS[0], last)
    assert draft["due_date"] == "2026-12-31" and any("30 days" in n for n in notes)


# ─── Intake ───────────────────────────────────────────────────────────────────

def test_ingest_needs_the_key(ienv):
    c = _client()
    assert _ingest(c, key=None).status_code == 401
    assert _ingest(c, key="wrong").status_code == 401
    assert _items(ienv) == []


def test_same_attachment_is_stored_once(ienv):
    c = _client()
    r1, r2 = _ingest(c).json(), _ingest(c).json()
    assert r1["status"] == inbox.RECEIVED and r2["duplicate"] and r1["id"] == r2["id"]
    assert len(_items(ienv)) == 1
    assert _ingest(c, msg="m2").json()["id"] != r1["id"]          # same file, another email: its own row


def test_unreadable_files_go_straight_to_attention(ienv):
    c = _client()
    r = _ingest(c, name="quote.xlsx", mime="application/vnd.ms-excel", data=b"xx").json()
    assert r["status"] == inbox.ATTENTION
    r = _ingest(c, msg="m3", name="huge.pdf", data=None, size=9_000_000, tooLarge=True).json()
    assert r["status"] == inbox.ATTENTION
    codes = sorted(i["reason_code"] for i in _items(ienv))
    assert codes == ["too_large", "unsupported_file"]
    assert all(i["document_data"] is None for i in _items(ienv))
    assert len(ienv["notes"]) == 2 and all(n["title"] == "Invoice needs attention" for n in ienv["notes"])


def test_octet_stream_pdf_is_recognised_by_extension(ienv):
    r = _ingest(_client(), mime="application/octet-stream").json()
    assert r["status"] == inbox.RECEIVED and _items(ienv)[0]["document_mime"] == "application/pdf"


# ─── Reading and matching ─────────────────────────────────────────────────────

def test_invoice_is_read_matched_and_ready(ienv):
    c = _client()
    _ingest(c)
    r = _process(c).json()
    assert r["status"] == inbox.READY and r["remaining"] == 0
    item = _items(ienv)[0]
    assert item["entity"] == "HCSSB" and item["vendor_id"] == "V1" and item["invoice_number"] == "INV-777"
    draft = item["suggestion"]["draft"]
    assert draft["entity"] == "HCSSB" and draft["vendor_id"] == "V1" and draft["fund_type"] == "operational"
    assert [l["amount"] for l in draft["lines"]] == [600.0, 400.0]
    # the entity's Finance Executive is told, with a link that opens the bill filled in
    assert ienv["notes"] == [{"to": ["u1@x.com"], "title": "Invoice ready to submit",
                              "link": f"{inbox_router.APP_URL}/ap/new?inbox={item['id']}", "id": item["id"]}]
    assert _process(c).json()["processed"] is None                  # nothing left


def test_reading_failure_retries_then_needs_attention(ienv):
    c = _client()
    _ingest(c)
    ienv["state"]["read"] = RuntimeError("Invoice reading failed (529)")
    for _ in range(inbox.MAX_ATTEMPTS - 1):
        assert _process(c).json()["status"] == inbox.RECEIVED
    assert ienv["notes"] == []
    assert _process(c).json()["status"] == inbox.ATTENTION
    item = _items(ienv)[0]
    assert item["reason_code"] == "unreadable" and "529" in item["reason"] and len(ienv["notes"]) == 1


def test_unknown_vendor_and_unclear_entity_need_attention(ienv):
    c = _client()
    ienv["state"]["read"] = {**READ, "vendor_name": "Nobody Trading"}
    _ingest(c)
    _process(c)
    ienv["state"]["read"] = {**READ, "buyer_name": "Hexamatics"}
    _ingest(c, msg="m2", data=b"%PDF other")
    _process(c)
    a, b = _items(ienv)
    assert (a["status"], a["reason_code"]) == (inbox.ATTENTION, "vendor_unknown")
    assert (b["status"], b["reason_code"]) == (inbox.ATTENTION, "entity_unclear")
    assert b["suggestion"]["draft"]["entity"] == ""
    assert ienv["notes"][1]["to"] == inbox_router.fallback_recipients()     # nobody owns an unclear entity


def test_not_an_invoice_needs_attention(ienv):
    c = _client()
    ienv["state"]["read"] = {**READ, "is_invoice": False}
    _ingest(c)
    _process(c)
    assert _items(ienv)[0]["reason_code"] == "not_invoice"


def test_zoho_outage_is_retried_without_reading_again(ienv, monkeypatch):
    c = _client()
    calls = []

    async def down(_org):
        calls.append(1)
        if len(calls) < 2:
            raise RuntimeError("Zoho 503")
        return VENDORS

    monkeypatch.setattr(inbox_router.ap_router, "fetch_vendors", down)
    _ingest(c)
    assert _process(c).json()["status"] == inbox.RECEIVED
    assert _process(c).json()["status"] == inbox.READY
    assert len(ienv["reads"]) == 1                                  # Claude read it once


def test_invoice_already_in_apex_is_marked_duplicate_quietly(ienv):
    from tests.test_ap import _submit
    c = _client()
    assert _submit(c, invoice_number="INV-777").status_code == 200
    ienv["sent"].clear()
    _ingest(c)
    _process(c)
    item = _items(ienv)[0]
    assert item["status"] == inbox.DUPLICATE and item["duplicate_of"].startswith("AP-HCSSB-")
    assert ienv["notes"] == []


def test_stuck_reading_is_taken_over(ienv):
    c = _client()
    _ingest(c)
    item = _items(ienv)[0]
    item.update(status=inbox.READING, attempts=1,
                reading_started_at=(datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat())
    assert _process(c).json()["status"] == inbox.READY


# ─── From draft to bill ───────────────────────────────────────────────────────

def _raise_from_inbox(c, item_id, **extra):
    data = {"entity": "HCSSB", "vendor_id": "V1", "invoice_number": "INV-777", "invoice_date": "2026-12-01",
            "due_date": "2026-12-31", "fund_type": "operational",
            "business_purpose": "Office cleaning for December 2026, KL office floor 3",
            "contract_on_file": "yes", "vendor_registration": "yes", "approver_id": "ap1", "inbox_id": item_id,
            "lines": json.dumps([{"account_id": "A1", "description": "Cleaning", "amount": "1000"}]), **extra}
    return c.post("/api/ap/requests", data=data)


def test_bill_is_raised_from_the_emailed_invoice(ienv):
    c = _client()
    _ingest(c)
    _process(c)
    item = _items(ienv)[0]
    page = c.get(f"/ap/new?inbox={item['id']}")
    assert page.status_code == 200
    assert "Prepared by APEX from the email" in page.text and f"/api/ap/inbox/{item['id']}/file" in page.text
    assert f'name="inbox_id" value="{item["id"]}"' in page.text and '"vendor_id": "V1"' in page.text

    r = _raise_from_inbox(c, item["id"])
    assert r.status_code == 200, r.text
    req = ienv["db"].tables["ap_requests"][0]
    assert base64.b64decode(req["document_data"]) == PDF_BYTES        # the emailed file, no upload needed
    assert req["invoice_read"]["invoice_number"] == "INV-777" and req["amount_check"]["status"] == "match"
    assert len(ienv["reads"]) == 1                                  # not read a second time on submit
    assert req["status"] == rules.PENDING_REVIEW                    # the normal approval route runs
    assert item["status"] == inbox.RAISED and item["request_reference"] == req["reference"]
    events = [e["event_type"] for e in ienv["db"].tables["ap_audit_log"] if e["request_id"] == req["id"]]
    assert "AP_FROM_EMAIL" in events

    again = _raise_from_inbox(c, item["id"])
    assert again.status_code == 409 and "already raised" in again.text
    assert c.get(f"/ap/new?inbox={item['id']}").status_code == 409


def test_item_still_being_read_cant_be_raised(ienv):
    c = _client()
    _ingest(c)
    item = _items(ienv)[0]
    assert _raise_from_inbox(c, item["id"]).status_code == 409
    assert ienv["db"].tables.get("ap_requests", []) == []


# ─── Page and actions ─────────────────────────────────────────────────────────

def test_inbox_page_dismiss_and_reopen(ienv):
    c = _client()
    _ingest(c)
    _process(c)
    item = _items(ienv)[0]
    page = c.get("/ap/inbox")
    assert page.status_code == 200 and "Acme Billing" in page.text and "Check and submit" in page.text
    assert c.post(f"/api/ap/inbox/{item['id']}/dismiss", data={"reason": "x"}).status_code == 422
    assert c.post(f"/api/ap/inbox/{item['id']}/dismiss", data={"reason": "sent twice by vendor"}).status_code == 200
    assert item["status"] == inbox.DISMISSED and item["events"][-1]["note"] == "sent twice by vendor"
    assert "Acme Billing" not in c.get("/ap/inbox").text
    assert "Acme Billing" in c.get("/ap/inbox?status=dismissed").text
    assert _client("ap_preparer").post(f"/api/ap/inbox/{item['id']}/reopen").status_code == 403
    assert c.post(f"/api/ap/inbox/{item['id']}/reopen").status_code == 200
    assert item["status"] == inbox.READY


def test_file_is_served_to_signed_in_users_only(ienv):
    c = _client()
    _ingest(c)
    item_id = _items(ienv)[0]["id"]
    assert c.get(f"/api/ap/inbox/{item_id}/file").content == PDF_BYTES
    from fastapi.testclient import TestClient
    from app.main import app
    assert TestClient(app).get(f"/api/ap/inbox/{item_id}/file", follow_redirects=False).status_code in (302, 401)


def test_heartbeat_and_stale_alert(ienv, monkeypatch):
    c = _client()
    hb = c.post("/api/ap/inbox/heartbeat", headers={"X-Apex-Inbox-Key": KEY},
                json={"mailbox": "procurement@x.com", "emailsSeen": 2})
    assert hb.status_code == 200
    assert "checked 0 min ago" in c.get("/ap/inbox").text
    beat = ienv["db"].tables["ap_inbox_heartbeat"][0]
    beat["last_seen"] = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    assert "invoices may not be arriving" in c.get("/ap/inbox").text
    alerts = []
    monkeypatch.setattr(inbox_router, "email_ap_inbox_stale", lambda to, mb, mins, err: alerts.append((mb, mins)))
    import asyncio
    out = asyncio.run(inbox_router.run_daily(ienv["db"]))
    assert out["inbox_stale_alerts"] == 1 and alerts[0][0] == "procurement@x.com"
    assert asyncio.run(inbox_router.run_daily(ienv["db"]))["inbox_stale_alerts"] == 0      # once, not every day


def test_daily_job_reads_what_the_script_left(ienv):
    import asyncio
    c = _client()
    _ingest(c)
    out = asyncio.run(inbox_router.run_daily(ienv["db"]))
    assert out["inbox_processed"] == 1 and _items(ienv)[0]["status"] == inbox.READY


# ─── Zoho vendor list ─────────────────────────────────────────────────────────

def test_vendor_list_keeps_only_active_vendors():
    from app.services.zoho import vendor_rows
    contacts = [
        {"contact_id": "1", "contact_name": "Zeta Supplies", "contact_type": "vendor", "status": "active", "currency_code": "myr"},
        {"contact_id": "2", "contact_name": "Big Client Bhd", "contact_type": "customer", "status": "active"},
        {"contact_id": "3", "contact_name": "Old Vendor", "contact_type": "vendor", "status": "inactive"},
        {"contact_id": "4", "contact_name": "acme", "contact_type": "vendor", "status": "active", "currency_code": "USD"},
    ]
    assert vendor_rows(contacts) == [{"id": "4", "name": "acme", "currency": "USD"},
                                     {"id": "1", "name": "Zeta Supplies", "currency": "MYR"}]


# ─── Purchase orders ──────────────────────────────────────────────────────────

def _po(id_="PR1", ref="PR-HCSSB-2026-0001", number="PO-00001", total=3000.0, vendor="V1", **kw):
    return {"id": id_, "reference": ref, "zoho_po_number": number, "zoho_po_id": "Z" + id_, "entity": "HCSSB",
            "status": "po_issued", "vendor_id": vendor, "vendor_name": "Acme", "currency": "MYR",
            "title": "Office cleaning Oct–Dec 2026", "total_amount": total, "total_base": total, "exchange_rate": None,
            "lines": [{"account_id": "A2", "description": "Cleaning", "quantity": 3, "rate": total / 3, "amount": total}],
            **kw}


def test_po_is_picked_by_printed_number_else_only_open_po():
    a, b = _po(), _po("PR2", "PR-HCSSB-2026-0002", "PO-00002")
    assert inbox.pick_po({"po_number": "po 00002"}, [a, b]) == (b, None)
    assert inbox.pick_po({"po_number": "PR-HCSSB-2026-0001"}, [a, b]) == (a, None)
    assert inbox.pick_po({"po_number": ""}, [a]) == (a, None)
    none, why = inbox.pick_po({"po_number": ""}, [a, b])
    assert none is None and "2 open POs" in why                     # never a guess between several
    none, why = inbox.pick_po({"po_number": "PO-99"}, [a])
    assert none is None and "PO-99" in why                          # quoted PO isn't open: say so, don't take the other
    assert inbox.pick_po({}, []) == (None, None)


def test_monthly_invoice_is_drafted_against_the_po(ienv):
    db = ienv["db"]
    db.tables["ap_purchase_requests"] = [_po()]
    # month 1 already billed against the PO
    db.tables.setdefault("ap_requests", []).append({"id": "R0", "reference": "AP-HCSSB-2026-0009", "entity": "HCSSB",
                                                    "vendor_id": "V1", "pr_id": "PR1", "status": "bill_created",
                                                    "gross_amount": 1000, "total_amount": 1000, "kind": "bill",
                                                    "invoice_number_key": "INV776", "created_at": "2026-11-01"})
    c = _client()
    _ingest(c)
    _process(c)
    item = _items(ienv)[0]
    sug = item["suggestion"]
    assert item["status"] == inbox.READY
    assert sug["po"]["status"] == "matched" and sug["po"]["remaining"] == 2000 and sug["po"]["label"] == "PO-00001"
    d = sug["draft"]
    assert d["pr_id"] == "PR1" and [l["account_id"] for l in d["lines"]] == ["A2", "A2"]   # PO's account
    assert d["business_purpose"].startswith("Office cleaning Oct–Dec 2026")
    assert "Finance Approval only" in sug["notes"][0]
    assert "Against PO PO-00001" in c.get("/ap/inbox").text
    assert ienv["notes"][-1]["title"] == "Invoice against PO PO-00001 ready to submit"

    page = c.get(f"/ap/new?inbox={item['id']}")
    assert '"pr_id": "PR1"' in page.text                            # the form opens with the PO chosen
    r = _raise_from_inbox(c, item["id"], pr_id="PR1",
                          lines=json.dumps([{"account_id": "A2", "description": "Cleaning December", "amount": "1000"}]))
    assert r.status_code == 200, r.text
    bill = next(b for b in db.tables["ap_requests"] if b.get("pr_id") == "PR1" and b["id"] != "R0")
    assert bill["po_match"]["status"] == "matched" and bill["status"] == rules.PENDING_FINAL   # finance only


def test_invoice_over_what_is_left_on_the_po_is_flagged(ienv):
    ienv["db"].tables["ap_purchase_requests"] = [_po(total=500.0)]
    c = _client()
    _ingest(c)
    _process(c)
    sug = _items(ienv)[0]["suggestion"]
    assert sug["po"]["status"] == "over" and sug["draft"]["pr_id"] == "PR1"
    assert "full approval route" in sug["notes"][0]
    assert "Over PO PO-00001" in c.get("/ap/inbox").text


def test_other_vendors_pos_and_several_pos_are_left_to_finance(ienv):
    db = ienv["db"]
    db.tables["ap_purchase_requests"] = [_po(vendor="V2")]
    c = _client()
    _ingest(c)
    _process(c)
    sug = _items(ienv)[0]["suggestion"]
    assert sug["po"] is None and "pr_id" not in sug["draft"]

    db.tables["ap_purchase_requests"] = [_po(), _po("PR2", "PR-HCSSB-2026-0002", "PO-00002")]
    ienv["state"]["read"] = {**READ, "invoice_number": "INV-778"}
    _ingest(c, msg="m2")
    _process(c)
    sug = _items(ienv)[1]["suggestion"]
    assert sug["po"] is None and "pr_id" not in sug["draft"] and "2 open POs" in sug["notes"][0]
