"""AP Inbox: read the procurement mailbox over IMAP (DreamHost or any IMAP host).

Pure mailbox work, no database: connect, find the emails not handed to APEX
yet, download them without marking them read, split out the attachments, and
tag each handled email with the IMAP keyword $ApexSent so the next check
skips it. People using the mailbox see nothing change: \\Seen is never set,
nothing is moved or deleted.

Where the server doesn't keep custom keywords, every check looks at the last
day again and APEX's own duplicate check (message id + file fingerprint)
stops anything being stored twice.
"""
from __future__ import annotations

import email
import imaplib
import re
from datetime import date, datetime, timedelta
from email import policy
from email.utils import getaddresses, parseaddr, parsedate_to_datetime

KEYWORD = "$ApexSent"
SKIP_IMAGE_BYTES = 15 * 1024          # logos and signature images, as in the Gmail script
MAX_MESSAGE_BYTES = 30 * 1024 * 1024  # never download a bigger email: its attachments go to Needs attention
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


class ImapError(RuntimeError):
    pass


def connect(host: str, port: int, user: str, password: str, timeout: int = 30):
    try:
        conn = imaplib.IMAP4_SSL(host, port, timeout=timeout)
    except OSError as e:
        raise ImapError(f"can't reach {host}:{port} ({type(e).__name__})") from None
    try:
        conn.login(user, password)
    except imaplib.IMAP4.error as e:
        try:
            conn.logout()
        except Exception:
            pass
        raise ImapError(f"login refused for {user}: {_text(e)}") from None
    return conn


def _text(e) -> str:
    msg = str(e.args[0] if getattr(e, "args", None) else e)
    if msg.startswith(("b'", 'b"')):
        msg = msg[2:-1]
    return msg[:200]


def _ok(typ, what: str, dat=None) -> None:
    if typ != "OK":
        detail = (dat[0].decode(errors="replace") if dat and isinstance(dat[0], bytes) else str(dat or ""))[:200]
        raise ImapError(f"{what} failed: {detail}")


def _quote(folder: str) -> str:
    return folder if re.fullmatch(r"[A-Za-z0-9_./-]+", folder) else '"' + folder.replace('"', '\\"') + '"'


def select(conn, folder: str) -> bool:
    """Open the folder for writing (keywords are a write). → can it keep $ApexSent?"""
    typ, dat = conn.select(_quote(folder))
    _ok(typ, f"opening folder {folder}", dat)
    _, flags = conn.response("PERMANENTFLAGS")
    raw = b" ".join(f for f in (flags or []) if isinstance(f, bytes))
    return b"\\*" in raw or KEYWORD.encode() in raw


def imap_date(d: date) -> str:
    return f"{d.day:02d}-{_MONTHS[d.month - 1]}-{d.year}"      # IMAP wants English month names, whatever the locale


def search_new(conn, since: date, keywords_ok: bool) -> list[bytes]:
    crit = ["SINCE", imap_date(since)] + (["UNKEYWORD", KEYWORD] if keywords_ok else [])
    typ, dat = conn.uid("SEARCH", None, *crit)
    _ok(typ, "searching the mailbox", dat)
    return (dat[0] or b"").split() if dat else []


def sizes(conn, uids: list[bytes]) -> dict[bytes, int]:
    if not uids:
        return {}
    typ, dat = conn.uid("FETCH", b",".join(uids), "(RFC822.SIZE)")
    _ok(typ, "reading email sizes", dat)
    out = {}
    for line in dat or []:
        line = line[0] if isinstance(line, tuple) else line
        if not isinstance(line, bytes):
            continue
        uid, size = re.search(rb"UID (\d+)", line), re.search(rb"RFC822\.SIZE (\d+)", line)
        if uid and size:
            out[uid.group(1)] = int(size.group(1))
    return out


def fetch(conn, uid: bytes) -> bytes:
    """The whole email, without marking it read (BODY.PEEK)."""
    typ, dat = conn.uid("FETCH", uid, "(BODY.PEEK[])")
    _ok(typ, f"downloading email {uid.decode()}", dat)
    for part in dat or []:
        if isinstance(part, tuple) and len(part) > 1 and isinstance(part[1], bytes):
            return part[1]
    raise ImapError(f"email {uid.decode()} came back empty")


def mark(conn, uid: bytes) -> None:
    typ, dat = conn.uid("STORE", uid, "+FLAGS", f"({KEYWORD})")
    _ok(typ, f"tagging email {uid.decode()}", dat)


def _date(v) -> datetime | None:
    try:
        return parsedate_to_datetime(str(v)) if v else None
    except (TypeError, ValueError, IndexError):
        return None


def _snippet(msg) -> str:
    try:
        body = msg.get_body(preferencelist=("plain", "html"))
        if body is None:
            return ""
        text = body.get_content()
    except Exception:
        return ""
    text = re.sub(r"<[^>]+>", " ", text) if body.get_content_type() == "text/html" else text
    return re.sub(r"\s+", " ", text).strip()[:300]


def parse(raw: bytes) -> dict:
    """→ {message_id, from_address, from_name, to, subject, received_at, snippet, attachments: [{name, mime, data}]}"""
    msg = email.message_from_bytes(raw, policy=policy.default)
    name, addr = parseaddr(str(msg.get("From", "")))
    to = ", ".join(a for _, a in getaddresses([str(msg.get("To", "")), str(msg.get("Cc", ""))]) if a)
    atts = []
    for part in msg.walk():
        if part.is_multipart():
            continue
        fname = part.get_filename()
        if not fname:
            continue
        try:
            data = part.get_payload(decode=True) or b""
        except Exception:
            continue
        mime = part.get_content_type()
        if mime.startswith("image/") and (part.get_content_disposition() == "inline" or len(data) < SKIP_IMAGE_BYTES):
            continue
        atts.append({"name": str(fname).strip()[:255], "mime": mime, "data": data})
    return {"message_id": str(msg.get("Message-ID", "")).strip().strip("<>")[:300],
            "from_address": addr, "from_name": name, "to": to, "subject": str(msg.get("Subject", "")),
            "received_at": _date(msg.get("Date")), "snippet": _snippet(msg), "attachments": atts}


def since(today: date, days: int) -> date:
    return today - timedelta(days=max(days, 0))
