"""Drafts of vendor bills and purchase requests.
Run: python -m pytest tests/test_ap_drafts.py
"""
import json

from app.routers import ap_drafts
from tests.test_ap import _client, _form, env  # noqa: F401  (env is a fixture)
from tests.test_ap_inbox import _ingest, _items, _process, ienv  # noqa: F401  (ienv is a fixture)
from tests.test_ap_pr import _raise_pr, penv  # noqa: F401  (penv is a fixture)

PDF = b"%PDF-1.4 draft invoice"


def _drafts(env):
    return env["db"].tables.get("ap_drafts", [])


def _save_bill(client, draft_id="", file=True, **fields):
    data = {"kind_of_draft": "bill", "kind": "bill", "draft_label": "Acme · INV-9", "draft_id": draft_id,
            "lines": json.dumps([{"account_id": "A1", "description": "Rent", "amount": "500"}]), "tags": "[]", **fields}
    files = {"document": ("inv.pdf", PDF, "application/pdf")} if file else None
    return client.post("/api/ap/drafts", data=data, files=files)


def test_half_filled_bill_is_kept_as_a_draft_only_its_owner_sees(env):
    c = _client()
    r = _save_bill(c, entity="HCSSB", vendor_id="V1", invoice_number="INV-9")      # no dates, purpose…: fine for a draft
    assert r.status_code == 200, r.text
    d = _drafts(env)[0]
    assert d["kind"] == "bill" and d["owner_id"] == "u1" and d["entity"] == "HCSSB" and d["label"] == "Acme · INV-9"
    assert d["fields"]["invoice_number"] == "INV-9" and d["fields"]["lines"][0]["amount"] == "500"
    assert d["documents"][0]["name"] == "inv.pdf" and "draft_label" not in d["fields"]
    assert not env["db"].tables.get("ap_requests") and not env["db"].tables.get("ap_approval_tokens")  # nothing sent

    page = c.get("/ap").text
    assert "My drafts (1)" in page and "Acme · INV-9" in page
    assert "My drafts" not in _client(uid="u2").get("/ap").text                   # someone else: not there
    form = c.get(f"/ap/new?draft={d['id']}").text
    assert "Draft" in form and f'value="{d["id"]}"' in form and "INV-9" in form
    assert _client(uid="u2").get(f"/ap/new?draft={d['id']}").status_code == 404
    assert c.get(f"/api/ap/drafts/{d['id']}/files/0").content == PDF
    assert _client(uid="u2").get(f"/api/ap/drafts/{d['id']}/files/0").status_code == 404   # bills: owner only
    assert _client(role="admin", uid="u2").get(f"/ap/drafts/{d['id']}").status_code == 404

    # Saved again: the same draft is updated, not a second one.
    _save_bill(c, draft_id=d["id"], file=False, entity="HCSSB", invoice_number="INV-10")
    assert len(_drafts(env)) == 1 and _drafts(env)[0]["fields"]["invoice_number"] == "INV-10"
    assert _save_bill(_client(uid="u2"), draft_id=d["id"]).status_code == 404       # can't overwrite someone else's


def test_submitting_the_draft_raises_the_bill_and_removes_the_draft(env):
    c = _client()
    _save_bill(c, entity="HCSSB")
    draft_id = _drafts(env)[0]["id"]
    data = {k: v for k, v in _form().items() if k != "lines"}
    data.update(approver_id="ap1", draft_id=draft_id,
                lines=json.dumps([{"account_id": "A1", "description": "Rent", "amount": "5000"}]))
    bad = c.post("/api/ap/requests", data={**data, "business_purpose": ""}, files={"document": ("inv.pdf", PDF, "application/pdf")})
    assert bad.status_code == 422 and len(_drafts(env)) == 1                       # a refused submit keeps the draft
    r = c.post("/api/ap/requests", data=data, files={"document": ("inv.pdf", PDF, "application/pdf")})
    assert r.status_code == 200, r.text
    assert env["db"].tables["ap_requests"][0]["reference"].startswith("AP-HCSSB-")
    assert _drafts(env) == []


def test_draft_is_deleted_by_its_owner_only(env):
    _save_bill(_client())
    draft_id = _drafts(env)[0]["id"]
    assert _client(uid="u2").post(f"/api/ap/drafts/{draft_id}/delete").status_code == 404
    assert _client().post(f"/api/ap/drafts/{draft_id}/delete").json() == {"ok": True}
    assert _drafts(env) == []


def test_pr_draft_keeps_its_quotations_then_submits(penv):
    c = _client()
    r = c.post("/api/ap/drafts", data={"kind_of_draft": "pr", "draft_label": "Five laptops", "entity": "HCSSB",
                                       "title": "Five laptops", "lines": "[]", "tags": "[]"},
               files=[("documents", ("q1.pdf", b"%PDF q1", "application/pdf")),
                      ("documents", ("q2.pdf", b"%PDF q2", "application/pdf"))])
    assert r.status_code == 200, r.text
    d = _drafts(penv)[0]
    assert d["kind"] == "pr" and [x["name"] for x in d["documents"]] == ["q1.pdf", "q2.pdf"]
    assert "My drafts (1)" in c.get("/ap/pr").text and "My drafts" not in c.get("/ap").text   # PR drafts under PRs
    page = c.get(f"/ap/pr/new?draft={d['id']}").text
    assert "Draft" in page and "q2.pdf" in page and "Five laptops" in page
    assert c.get(f"/ap/new?draft={d['id']}").status_code == 404                     # not a bill draft
    assert c.get(f"/api/ap/drafts/{d['id']}/files/1").content == b"%PDF q2"
    assert not penv["db"].tables.get("ap_purchase_requests")

    r = _raise_pr(c, draft_id=d["id"])
    assert r.status_code == 200, r.text
    assert penv["db"].tables["ap_purchase_requests"][0]["reference"] and _drafts(penv) == []


def test_without_the_table_lists_still_work_and_saving_says_what_to_do(env, monkeypatch):
    class Broken:
        def from_(self, t):
            raise RuntimeError('relation "ap_drafts" does not exist')
    assert ap_drafts.my_drafts(Broken(), {"id": "u1"}, "bill") == []
    real = env["db"].from_
    monkeypatch.setattr(env["db"], "from_", lambda t: Broken().from_(t) if t == "ap_drafts" else real(t))
    c = _client()
    assert c.get("/ap").status_code == 200
    r = _save_bill(c)
    assert r.status_code == 503 and "db/ap_drafts.sql" in r.json()["errors"][0]


def test_draft_of_an_emailed_invoice_stays_tied_to_the_email(ienv):
    ie = ienv
    c = _client()
    _ingest(c); _process(c)
    item = _items(ie)[0]
    _save_bill(c, file=False, entity="HCSSB", inbox_id=item["id"], invoice_number="INV-777")
    d = _drafts(ie)[0]
    page = c.get(f"/ap/new?draft={d['id']}").text
    assert f'name="inbox_id" value="{item["id"]}"' in page and "Prepared by APEX from the email" in page
    assert f"/api/ap/inbox/{item['id']}/file" in page


def test_admins_and_finance_see_everyones_drafts_read_only(penv):
    """27 Dec 2026: admins and Finance see all PR drafts, read-only; only the
    owner can open the form, change, submit or delete one. Bill drafts stay
    private (test above)."""
    owner = _client(role="reviewer", uid="ali")
    r = owner.post("/api/ap/drafts", data={"kind_of_draft": "pr", "draft_label": "Office chairs", "entity": "PTHIT",
                                           "title": "Office chairs", "justification": "New hires",
                                           "lines": json.dumps([{"description": "Chair", "quantity": "4", "amount": "800"}]),
                                           "tags": "[]"},
                   files=[("documents", ("quote.pdf", b"%PDF quote", "application/pdf"))])
    assert r.status_code == 200, r.text
    d = _drafts(penv)[0]

    for role in ("admin", "approver", "preparer"):                                  # admins and Finance
        c = _client(role=role, uid="fin")
        page = c.get("/ap/pr").text
        assert "Everyone&#39;s drafts (1)" in page or "Everyone's drafts (1)" in page
        assert "Office chairs" in page and "ali@x.com" in page
        view = c.get(f"/ap/drafts/{d['id']}").text
        assert "Office chairs" in view and "New hires" in view and "Chair" in view and "quote.pdf" in view
        assert "Read-only" in view and "Open and edit" not in view
        assert c.get(f"/api/ap/drafts/{d['id']}/files/0").content == b"%PDF quote"
        assert c.get(f"/ap/pr/new?draft={d['id']}").status_code == 404                # can't open the form
        assert c.post(f"/api/ap/drafts/{d['id']}/delete").status_code == 404           # nor delete it
        assert c.post("/api/ap/drafts", data={"kind_of_draft": "pr", "draft_id": d["id"], "lines": "[]",
                                              "tags": "[]"}).status_code == 404          # nor change it

    other = _client(role="reviewer", uid="someone")                                 # not Finance
    assert "Everyone" not in other.get("/ap/pr").text
    assert other.get(f"/ap/drafts/{d['id']}").status_code == 404
    assert other.get(f"/api/ap/drafts/{d['id']}/files/0").status_code == 404

    mine = owner.get(f"/ap/drafts/{d['id']}").text
    assert "Open and edit" in mine and "Everyone" not in owner.get("/ap/pr").text
    assert "Everyone" not in _client(role="admin", uid="fin").get("/ap").text       # PR drafts stay under PRs


def test_pr_draft_files_go_one_by_one_and_submit_takes_them_from_the_draft(penv):
    """27 Dec 2026: Vercel refuses a request over 4.5 MB, so the PR page saves
    the draft without files, sends each file on its own, and a large submit
    takes the files from the draft."""
    from datetime import date, timedelta
    from tests.test_ap_pr import _form as pr_form
    c = _client()
    r = c.post("/api/ap/drafts", data={"kind_of_draft": "pr", "files_separately": "1", "entity": "HCSSB",
                                       "title": "Laptops", "lines": "[]", "tags": "[]"},
               files=[("documents", ("ignored.pdf", b"%PDF x", "application/pdf"))])
    assert r.status_code == 200, r.text
    did = r.json()["id"]
    d = _drafts(penv)[0]
    assert d["documents"] == [] and "files_separately" not in d["fields"]
    for name in ("q1.pdf", "q2.pdf"):
        r = c.post(f"/api/ap/drafts/{did}/files", files={"file": (name, b"%PDF-1.4 " + name.encode(), "application/pdf")})
        assert r.status_code == 200, r.text
    assert [x["name"] for x in _drafts(penv)[0]["documents"]] == ["q1.pdf", "q2.pdf"]
    assert _client(uid="u2").post(f"/api/ap/drafts/{did}/files",
                                  files={"file": ("x.pdf", b"%PDF", "application/pdf")}).status_code == 404   # owner only
    assert c.post(f"/api/ap/drafts/{did}/files", data={}).status_code == 422

    data = {k: v for k, v in pr_form(vendor_id="V1", needed_by=(date.today() + timedelta(days=30)).isoformat()).items()
            if k != "lines"}
    data.update(approver_id="ap1", draft_id=did, files_from_draft="1",
                lines=json.dumps([{"account_id": "A2", "description": "Laptop", "quantity": "5", "rate": "1000"}]))
    r = c.post("/api/ap/pr", data=data)
    assert r.status_code == 200, r.text
    pr = penv["db"].tables["ap_purchase_requests"][0]
    assert [x["name"] for x in pr["documents"]] == ["q1.pdf", "q2.pdf"] and _drafts(penv) == []
