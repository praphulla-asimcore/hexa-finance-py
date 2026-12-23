"""AP Inbox read straight from an IMAP mailbox (DreamHost).
Run: python -m pytest tests/test_ap_inbox_imap.py
"""
import re
from datetime import date
from email.message import EmailMessage

import pytest

from app import config
from app.routers import ap_inbox as inbox_router
from app.services import ap_inbox as inbox
from app.services import imap_intake as imap
from tests.test_ap import _client, env  # noqa: F401  (env is a fixture)
from tests.test_ap_inbox import PDF_BYTES, _items, ienv  # noqa: F401  (ienv is a fixture)

PASSWORD = "s3cret-mailbox-pw"


def _mail(subject="Invoice INV-777", sender="Acme Billing <billing@acme.com>", files=(("inv.pdf", PDF_BYTES, "application", "pdf"),),
          logo=True, msg_id="<m1@acme.com>"):
    m = EmailMessage()
    m["From"], m["To"], m["Subject"] = sender, "procurement@hexamatics.com.my", subject
    m["Date"], m["Message-ID"] = "Mon, 21 Dec 2026 09:15:00 +0800", msg_id
    m.set_content("Dear team, please find our invoice attached.\n\nRegards")
    if logo:   # a signature image: never an invoice
        m.add_attachment(b"\x89PNG small logo", maintype="image", subtype="png", filename="logo.png", disposition="inline")
    for name, data, main, sub in files:
        m.add_attachment(data, maintype=main, subtype=sub, filename=name)
    return m.as_bytes()


class FakeImap:
    """What the code uses of imaplib.IMAP4_SSL, like Dovecot (DreamHost)."""

    def __init__(self, mails: dict, keywords=True, broken=()):
        self.mails = {str(k).encode(): v for k, v in mails.items()}
        self.flags = {u: set() for u in self.mails}
        self.keywords, self.broken, self.searches, self.logged_out = keywords, set(broken), [], False

    def select(self, folder):
        return "OK", [str(len(self.mails)).encode()]

    def response(self, name):
        assert name == "PERMANENTFLAGS"
        return "OK", [b"(\\Answered \\Flagged \\Deleted \\Seen \\Draft \\*)" if self.keywords else b"(\\Seen \\Deleted)"]

    def uid(self, cmd, *args):
        if cmd == "SEARCH":
            crit = args[1:]
            self.searches.append(crit)
            assert crit[0] == "SINCE" and re.fullmatch(r"\d{2}-[A-Z][a-z]{2}-\d{4}", crit[1])
            skip = crit[3] if len(crit) > 2 and crit[2] == "UNKEYWORD" else None
            return "OK", [b" ".join(u for u in self.mails if skip is None or skip not in self.flags[u])]
        if cmd == "FETCH":
            uids, spec = args
            if spec == "(RFC822.SIZE)":
                return "OK", [f"{i} (UID {u.decode()} RFC822.SIZE {len(self.mails[u])})".encode()
                              for i, u in enumerate(uids.split(b","), 1)]
            assert spec == "(BODY.PEEK[])", "must never mark emails read"
            if uids in self.broken:
                return "NO", [b"Server error"]
            raw = self.mails[uids]
            return "OK", [(f"1 (UID {uids.decode()} BODY[] {{{len(raw)}}}".encode(), raw), b")"]
        if cmd == "STORE":
            u, op, flags = args
            assert op == "+FLAGS" and flags == "($ApexSent)"
            self.flags[u].add("$ApexSent")
            return "OK", [b""]
        raise AssertionError(cmd)

    def logout(self):
        self.logged_out = True


@pytest.fixture
def mbox(ienv, monkeypatch):
    monkeypatch.setattr(config, "AP_INBOX_IMAP_USER", "procurement@hexamatics.com.my")
    monkeypatch.setattr(config, "AP_INBOX_IMAP_PASSWORD", PASSWORD)
    state = {"server": FakeImap({})}
    monkeypatch.setattr(imap, "connect", lambda host, port, user, pw, timeout=30: state["server"])
    ienv["mbox"] = state
    return ienv


def _beat(env):
    return (env["db"].tables.get("ap_inbox_heartbeat") or [{}])[0]


# ─── Reading an email ─────────────────────────────────────────────────────────

def test_email_is_split_into_its_attachments():
    m = imap.parse(_mail(files=(("inv.pdf", PDF_BYTES, "application", "pdf"),
                                ("scan.jpg", b"\xff\xd8" + b"x" * 20000, "image", "jpeg"),
                                ("tiny.png", b"\x89PNG tiny", "image", "png"))))
    assert [a["name"] for a in m["attachments"]] == ["inv.pdf", "scan.jpg"]     # logo and tiny image skipped
    assert m["attachments"][0]["data"] == PDF_BYTES and m["attachments"][0]["mime"] == "application/pdf"
    assert m["from_address"] == "billing@acme.com" and m["from_name"] == "Acme Billing"
    assert m["message_id"] == "m1@acme.com" and m["subject"] == "Invoice INV-777"
    assert m["received_at"].isoformat() == "2026-12-21T09:15:00+08:00" and "invoice attached" in m["snippet"]


def test_imap_dates_use_english_months_whatever_the_locale():
    assert imap.imap_date(date(2026, 12, 3)) == "03-Dec-2026"


# ─── Checking the mailbox ─────────────────────────────────────────────────────

def test_new_emails_are_stored_once_and_tagged(mbox):
    srv = mbox["mbox"]["server"] = FakeImap({1: _mail(), 2: _mail(msg_id="<m2@x>", files=()),
                                             3: _mail(msg_id="<m3@x>", subject="Quote",
                                                      files=(("quote.xlsx", b"xx", "application", "vnd.ms-excel"),))})
    out = inbox_router.poll_mailbox(mbox["db"], today=date(2026, 12, 23))
    assert out == {"imap": "ok", "emails": 3, "stored": 2, "failed": 0, "left": 0, "keywords": True}
    items = _items(mbox)
    assert sorted((i["document_name"], i["status"]) for i in items) == [("inv.pdf", inbox.RECEIVED),
                                                                         ("quote.xlsx", inbox.ATTENTION)]
    pdf = next(i for i in items if i["document_name"] == "inv.pdf")
    assert pdf["from_address"] == "billing@acme.com" and pdf["mailbox"] == "procurement@hexamatics.com.my"
    assert pdf["events"][0]["by"] == "Mailbox check" and srv.logged_out
    assert all(f == {"$ApexSent"} for f in srv.flags.values())        # tagged; never \\Seen
    assert srv.searches[0] == ("SINCE", "20-Dec-2026", "UNKEYWORD", "$ApexSent")
    assert _beat(mbox)["last_seen"] and not _beat(mbox).get("last_error")

    assert inbox_router.poll_mailbox(mbox["db"], today=date(2026, 12, 23))["emails"] == 0   # nothing new
    assert len(_items(mbox)) == 2


def test_without_keyword_support_duplicates_are_still_stopped(mbox):
    mbox["mbox"]["server"] = FakeImap({1: _mail()}, keywords=False)
    inbox_router.poll_mailbox(mbox["db"], today=date(2026, 12, 23))
    out = inbox_router.poll_mailbox(mbox["db"], today=date(2026, 12, 23))
    assert out["stored"] == 0 and len(_items(mbox)) == 1
    assert mbox["mbox"]["server"].searches[-1] == ("SINCE", "22-Dec-2026")        # after the first check: one day


def test_bad_email_is_retried_and_doesnt_block_the_rest(mbox):
    srv = mbox["mbox"]["server"] = FakeImap({1: _mail(), 2: _mail(msg_id="<m2@x>")}, broken={b"1"})
    out = inbox_router.poll_mailbox(mbox["db"], today=date(2026, 12, 23))
    assert out["failed"] == 1 and out["stored"] == 1
    assert srv.flags[b"1"] == set() and srv.flags[b"2"] == {"$ApexSent"}           # the bad one is tried again
    assert "could not be read" in _beat(mbox)["last_error"]
    srv.broken.clear()
    inbox_router.poll_mailbox(mbox["db"], today=date(2026, 12, 23))
    assert len(_items(mbox)) == 2 and not _beat(mbox)["last_error"]                # cleared once it works


def test_huge_email_is_not_downloaded(mbox, monkeypatch):
    monkeypatch.setattr(imap, "MAX_MESSAGE_BYTES", 100)
    mbox["mbox"]["server"] = FakeImap({7: _mail()})
    inbox_router.poll_mailbox(mbox["db"], today=date(2026, 12, 23))
    item = _items(mbox)[0]
    assert item["status"] == inbox.ATTENTION and item["reason_code"] == "too_large"
    assert item["subject"] == "(email too large to download)"


def test_login_failure_is_shown_and_never_leaks_the_password(mbox, monkeypatch):
    def refuse(host, port, user, pw, timeout=30):
        raise imap.ImapError(f"login refused for {user}: [AUTHENTICATIONFAILED] bad password {pw}")
    monkeypatch.setattr(imap, "connect", refuse)
    out = inbox_router.poll_mailbox(mbox["db"])
    assert out["imap"] == "error" and PASSWORD not in out["error"]
    beat = _beat(mbox)
    assert "Mailbox not reached" in beat["last_error"] and PASSWORD not in beat["last_error"]
    assert not beat.get("last_seen")                       # stays stale, so the page and the daily job warn
    page = _client().get("/ap/inbox").text
    assert "Mailbox not reached" in page and PASSWORD not in page


# ─── The cron and the button ──────────────────────────────────────────────────

def test_cron_reads_the_mailbox_then_the_invoices(mbox, monkeypatch):
    monkeypatch.setattr(inbox_router, "CRON_SECRET", "cron-s")
    mbox["mbox"]["server"] = FakeImap({1: _mail()})
    c = _client()
    assert c.get("/api/jobs/ap-inbox").status_code == 401
    r = c.get("/api/jobs/ap-inbox", headers={"Authorization": "Bearer cron-s"}).json()
    assert r["imap"] == "ok" and r["stored"] == 1 and r["read"] == 1
    item = _items(mbox)[0]
    assert item["status"] == inbox.READY and item["vendor_id"] == "V1"
    assert mbox["notes"][-1]["title"] == "Invoice ready to submit"


def test_cron_and_button_do_nothing_until_the_mailbox_is_set_up(ienv, monkeypatch):
    monkeypatch.setattr(config, "AP_INBOX_IMAP_PASSWORD", "")
    c = _client()
    assert c.get("/api/jobs/ap-inbox").json() == {"ok": True, "imap": "off"}
    assert c.post("/api/ap/inbox/check").status_code == 409
    assert "Check mailbox now" not in c.get("/ap/inbox").text


def test_check_now_button(mbox):
    mbox["mbox"]["server"] = FakeImap({1: _mail()})
    c = _client()
    assert "Check mailbox now" in c.get("/ap/inbox").text
    r = c.post("/api/ap/inbox/check").json()
    assert r["ok"] and r["stored"] == 1
    assert "checked 0 min ago" in c.get("/ap/inbox").text
