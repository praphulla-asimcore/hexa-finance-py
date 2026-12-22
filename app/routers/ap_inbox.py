"""AP Inbox: vendor invoices emailed to the procurement mailbox become draft
AP – Overheads bills.

    Gmail ──(scripts/gmail_intake/Code.gs, every minute)──▶ POST /api/ap/inbox/ingest
          one call per attachment; the script then calls POST /api/ap/inbox/process
          until nothing is left, and POST /api/ap/inbox/heartbeat every run.

Each attachment is stored once (dedupe_key = Gmail message id + file
fingerprint), read by Claude, matched to the entity and the Zoho vendor,
checked against bills already in APEX, and turned into a draft bill
(app/services/ap_inbox.py). The entity's preparers are emailed a link that
opens the bill form filled in; they check it and submit it, and the normal
approval route runs. Anything unclear lands under "Needs attention" with the
reason. Nothing is submitted for approval or posted to Zoho from here.

Registered BEFORE app.routers.ap so /ap/inbox is not taken for /ap/{id}.
"""
import base64
import json
import hashlib
import logging
import secrets
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import JSONResponse, Response

from app.config import (AP_INBOX_API_KEY, AP_INBOX_ENTITY_ALIASES, AP_INBOX_FALLBACK, AP_INBOX_NOTIFY,
                        AP_INBOX_STALE_MINUTES, APP_URL, APPROVERS, ORGS)
from app.deps import get_current_user
from app.routers import ap as ap_router
from app.services import ap as rules
from app.services import ap_inbox as inbox
from app.services import ap_pr as pr_rules
from app.services import ap_route as route_rules
from app.services import invoice_reader
from app.services.email import email_ap_inbox, email_ap_inbox_stale

logger = logging.getLogger("hexa.ap.inbox")
router = APIRouter()

TABLE = "ap_inbox_items"
# Vercel refuses request bodies over 4.5 MB, so the script forwards files up
# to this size (base64 adds a third); larger ones arrive as "too large".
FORWARD_MAX_BYTES = 3 * 1024 * 1024
LIST_COLUMNS = ("id,status,reason_code,reason,mailbox,from_address,from_name,subject,received_at,document_name,"
                "document_mime,document_size,entity,vendor_id,vendor_name,invoice_number,currency,total_amount,"
                "duplicate_of,request_id,request_reference,handled_by,handled_at,attempts,last_error,created_at,suggestion")
MANAGE_ROLES = {"admin", "preparer", "approver"}
_EXT_MIME = {".pdf": "application/pdf", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png"}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso() -> str:
    return _now().isoformat()


def _when(v) -> datetime | None:
    if not v:
        return None
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    try:
        d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _key_ok(request: Request) -> bool:
    key = request.headers.get("x-apex-inbox-key") or ""
    return bool(AP_INBOX_API_KEY) and bool(key) and secrets.compare_digest(key, AP_INBOX_API_KEY)


def _db():
    return ap_router._db()


def _get(db, item_id: str, columns: str = "*") -> dict:
    rows = db.from_(TABLE).select(columns).eq("id", item_id).limit(1).execute().data or []
    if not rows:
        raise HTTPException(404, "Inbox item not found")
    return rows[0]


def _event(item: dict, by: str, event: str, note: str = "") -> list:
    return [*(item.get("events") or []), {"at": _iso(), "by": by, "event": event, "note": note}]


def _mime(name: str, mime: str) -> str:
    mime = (mime or "").lower().split(";")[0].strip()
    if mime in rules.DOC_TYPES:
        return mime
    ext = "." + (name or "").rsplit(".", 1)[-1].lower() if "." in (name or "") else ""
    return _EXT_MIME.get(ext, mime)


# ─── Intake (called by the Gmail script, with the inbox key) ──────────────────

@router.post("/api/ap/inbox/ingest")
async def ingest(request: Request):
    """One attachment of one email. Idempotent: the same attachment sent again
    returns the row already stored."""
    if not _key_ok(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    try:
        body = await request.json()
        assert isinstance(body, dict)
    except Exception:
        return JSONResponse({"error": "Body must be JSON"}, status_code=400)
    msg_id = str(body.get("messageId") or "").strip()
    att = body.get("attachment") or {}
    name = str(att.get("name") or "").strip()[:255]
    if not msg_id or not name:
        return JSONResponse({"error": "messageId and attachment.name are required"}, status_code=422)
    mime = _mime(name, str(att.get("mime") or ""))
    data, too_large = None, bool(att.get("tooLarge"))
    if att.get("data") and not too_large:
        try:
            data = base64.b64decode(str(att["data"]), validate=True)
        except Exception:
            return JSONResponse({"error": "attachment.data is not valid base64"}, status_code=422)
        too_large = len(data) > rules.MAX_DOC_BYTES
    size = len(data) if data is not None else int(att.get("size") or 0)
    digest = hashlib.sha256(data).hexdigest() if data is not None else None
    dedupe = f"{msg_id}:{digest}" if digest else f"{msg_id}:name:{name.lower()}:{size}"

    db = _db()
    existing = db.from_(TABLE).select("id,status").eq("dedupe_key", dedupe).limit(1).execute().data or []
    if existing:
        return JSONResponse({"ok": True, "id": existing[0]["id"], "status": existing[0]["status"], "duplicate": True})

    status, code, why = inbox.RECEIVED, None, None
    if too_large:
        status, code = inbox.ATTENTION, "too_large"
        why = inbox.reason("too_large", mb=rules.MAX_DOC_BYTES // (1024 * 1024) if data is not None
                           else FORWARD_MAX_BYTES // (1024 * 1024))
    elif mime not in rules.DOC_TYPES:
        status, code = inbox.ATTENTION, "unsupported_file"
        why = inbox.reason("unsupported_file", kind=(name.rsplit(".", 1)[-1].upper() if "." in name else mime) or "unknown")
    elif data is None:
        return JSONResponse({"error": "attachment.data is required for a PDF, JPG or PNG"}, status_code=422)
    row = {
        "dedupe_key": dedupe, "mailbox": str(body.get("mailbox") or "")[:200],
        "gmail_message_id": msg_id, "gmail_thread_id": str(body.get("threadId") or "")[:100] or None,
        "from_address": str(body.get("fromAddress") or "")[:320], "from_name": str(body.get("fromName") or "")[:200],
        "to_addresses": str(body.get("to") or "")[:1000], "subject": str(body.get("subject") or "")[:500],
        "snippet": str(body.get("snippet") or "")[:1000], "received_at": (_when(body.get("receivedAt")) or _now()).isoformat(),
        "document_name": name, "document_mime": mime, "document_size": size, "document_hash": digest,
        "document_data": base64.b64encode(data).decode() if (data is not None and status == inbox.RECEIVED) else None,
        "status": status, "reason_code": code, "reason": why,
        "events": [{"at": _iso(), "by": "Gmail intake", "event": "received", "note": row_note(body)}],
    }
    try:
        created = db.from_(TABLE).insert(row).execute().data or []
    except Exception:
        # Two runs raced on the same attachment: the unique dedupe_key kept one.
        again = db.from_(TABLE).select("id,status").eq("dedupe_key", dedupe).limit(1).execute().data or []
        if again:
            return JSONResponse({"ok": True, "id": again[0]["id"], "status": again[0]["status"], "duplicate": True})
        raise
    item = created[0]
    if status == inbox.ATTENTION:
        _notify(db, {**row, **item})
    logger.info("AP inbox: stored %s from %s (%s)", name, row["from_address"], status)
    return JSONResponse({"ok": True, "id": item["id"], "status": status})


def row_note(body: dict) -> str:
    return f"{body.get('fromAddress') or ''} · {str(body.get('subject') or '')[:120]}"


@router.post("/api/ap/inbox/heartbeat")
async def heartbeat(request: Request):
    """The Gmail script reports in on every run (and any error it hit)."""
    if not _key_ok(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    try:
        body = await request.json()
    except Exception:
        body = {}
    mailbox = str((body or {}).get("mailbox") or "procurement")[:200]
    err = str((body or {}).get("error") or "")[:1000]
    db = _db()
    row = {"last_seen": _iso(), "emails_seen": int((body or {}).get("emailsSeen") or 0), "stale_alerted_at": None}
    if err:
        row.update(last_error=err, last_error_at=_iso())
    have = db.from_("ap_inbox_heartbeat").select("mailbox").eq("mailbox", mailbox).limit(1).execute().data or []
    if have:
        db.from_("ap_inbox_heartbeat").update(row).eq("mailbox", mailbox).execute()
    else:
        db.from_("ap_inbox_heartbeat").insert({"mailbox": mailbox, **row}).execute()
    return JSONResponse({"ok": True})


@router.post("/api/ap/inbox/process")
async def process(request: Request):
    """Read and match the oldest waiting attachment. The script calls this
    until `remaining` is 0; one per call keeps each call well inside the
    function time limit."""
    if not _key_ok(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    db = _db()
    item = await process_next(db)
    remaining = len(db.from_(TABLE).select("id").eq("status", inbox.RECEIVED).execute().data or [])
    return JSONResponse({"ok": True, "processed": item and item["id"], "status": item and item["status"],
                         "remaining": remaining})


# ─── Reading and matching ─────────────────────────────────────────────────────

def _claim(db, item: dict) -> dict | None:
    """Take an item for reading; None if another run got it first."""
    q = db.from_(TABLE).update({"status": inbox.READING, "reading_started_at": _iso(),
                                "attempts": int(item.get("attempts") or 0) + 1, "updated_at": _iso()})
    q = q.eq("id", item["id"]).eq("status", item["status"])
    if item["status"] == inbox.READING:
        q = q.eq("reading_started_at", item.get("reading_started_at"))
    rows = q.execute().data or []
    return rows[0] if rows else None


def _next_waiting(db) -> list:
    cols = "id,status,attempts,reading_started_at,created_at"
    waiting = sorted(db.from_(TABLE).select(cols).eq("status", inbox.RECEIVED).execute().data or [],
                     key=lambda r: str(r.get("created_at") or ""))
    stuck_before = _now() - timedelta(seconds=inbox.STUCK_AFTER_SECONDS)
    stuck = [r for r in db.from_(TABLE).select(cols).eq("status", inbox.READING).execute().data or []
             if (_when(r.get("reading_started_at")) or _now()) < stuck_before]
    return waiting + stuck


async def process_next(db) -> dict | None:
    for cand in _next_waiting(db):
        if _claim(db, cand):
            return await process_item(db, cand["id"])
    return None


def _set(db, item: dict, changes: dict, event: str, note: str = "", by: str = "APEX") -> dict:
    changes = {**changes, "updated_at": _iso(), "events": _event(item, by, event, note)}
    db.from_(TABLE).update(changes).eq("id", item["id"]).execute()
    return {**item, **changes}


async def process_item(db, item_id: str) -> dict:
    """Read, match and triage a claimed item. Never raises for a bad invoice:
    every outcome ends in a status a person can see."""
    item = _get(db, item_id)
    if not invoice_reader.enabled():
        item = _set(db, item, {"status": inbox.ATTENTION, "reason_code": "reading_off",
                               "reason": inbox.reason("reading_off")}, "needs_attention", "reading_off")
        _notify(db, item)
        return item

    read = item.get("invoice_read")
    if not read:
        try:
            read = await invoice_reader.read_invoice(base64.b64decode(item["document_data"]), item["document_mime"])
        except RuntimeError as e:
            return _retry_or_attention(db, item, "unreadable", str(e))
        except Exception as e:                        # unexpected: same handling, logged with traceback
            logger.exception("AP inbox: reading %s failed", item_id)
            return _retry_or_attention(db, item, "unreadable", f"unexpected error ({type(e).__name__})")

    entity = inbox.match_entity(read.get("buyer_name") or "", ORGS, AP_INBOX_ENTITY_ALIASES)
    vendor, vendors_error = None, None
    if entity and read.get("is_invoice") is not False:
        try:
            vendor = invoice_reader.match_vendor(read.get("vendor_name") or "",
                                                 await ap_router.fetch_vendors(ORGS[entity]["id"]))
        except Exception as e:
            vendors_error = str(e)[:200] or type(e).__name__
            if int(item.get("attempts") or 0) < inbox.MAX_ATTEMPTS:
                db.from_(TABLE).update({"invoice_read": read}).eq("id", item_id).execute()
                return _retry_or_attention(db, {**item, "invoice_read": read}, "zoho_unavailable", vendors_error)

    status, code, why = inbox.triage(read, entity=entity, vendor=vendor, vendors_error=vendors_error)
    last, dup = None, None
    if entity and vendor:
        reqs = db.from_("ap_requests").select(
            "id,reference,entity,vendor_id,invoice_number_key,status,kind,created_at,lines,fund_type,business_purpose,"
            "contract_on_file,vendor_registration,wht_code,tags,invoice_date,due_date,pr_id,gross_amount,total_amount"
        ).eq("entity", entity).execute().data or []
        last = inbox.last_bill([r for r in reqs if r.get("vendor_id") == vendor["id"]])
        others = db.from_(TABLE).select("id,status,entity,vendor_id,invoice_number,request_reference,subject").eq(
            "entity", entity).execute().data or []
        dup = inbox.duplicate_of(entity, vendor["id"], read.get("invoice_number") or "", reqs, others, item_id)
    draft, notes = inbox.build_draft(read, entity or "", vendor, last)
    po = None
    if entity and vendor and not dup:
        open_pos = _open_pos(db, entity, vendor["id"], reqs)
        chosen, po_note = inbox.pick_po(read, open_pos)
        if chosen:
            po = inbox.apply_po(draft, notes, chosen, read, (read.get("currency") or "").upper())
        elif po_note:
            notes.insert(0, po_note)
    if dup:
        status, code, why = inbox.DUPLICATE, "duplicate", f"Already in APEX as {dup}"
    changes = {
        "status": status, "reason_code": code, "reason": why, "invoice_read": read, "last_error": None,
        "entity": entity, "vendor_id": (vendor or {}).get("id"),
        "vendor_name": (vendor or {}).get("name") or read.get("vendor_name"),
        "invoice_number": read.get("invoice_number") or None, "currency": (read.get("currency") or "").upper() or None,
        "total_amount": read.get("total_amount") or None, "duplicate_of": dup,
        "suggestion": {"draft": draft, "notes": notes, "template": (last or {}).get("reference"), "po": po},
    }
    item = _set(db, item, changes, status, why or "")
    if status in (inbox.READY, inbox.ATTENTION):
        _notify(db, item)
    logger.info("AP inbox: %s → %s %s", item_id, status, code or "")
    return item


def _open_pos(db, entity: str, vendor_id: str, reqs: list) -> list:
    """The vendor's open POs in the entity, each with what has been billed."""
    try:
        rows = db.from_("ap_purchase_requests").select(
            "id,reference,entity,title,vendor_id,vendor_name,currency,exchange_rate,total_amount,lines,"
            "zoho_po_number,status").eq("entity", entity).eq("status", pr_rules.PO_ISSUED).execute().data or []
    except Exception:                                  # PR module not set up: bills without a PO, as before
        logger.exception("AP inbox: reading open POs failed")
        return []
    return [{**p, "billed": pr_rules.billed_against(p["id"], reqs)} for p in rows if p.get("vendor_id") == vendor_id]


def _retry_or_attention(db, item: dict, code: str, error: str) -> dict:
    if int(item.get("attempts") or 0) >= inbox.MAX_ATTEMPTS:
        why = (inbox.reason(code, error=error) if code in ("unreadable", "zoho_unavailable") else error)
        item = _set(db, item, {"status": inbox.ATTENTION, "reason_code": code, "reason": why, "last_error": error},
                    "needs_attention", why)
        _notify(db, item)
        return item
    return _set(db, item, {"status": inbox.RECEIVED, "last_error": error}, "retry", error)


# ─── Notifications ────────────────────────────────────────────────────────────

def fallback_recipients() -> list:
    return AP_INBOX_FALLBACK or [APPROVERS["final"]["email"]]


def recipients(db, entity: str | None) -> list:
    if entity and AP_INBOX_NOTIFY.get(entity):
        return list(AP_INBOX_NOTIFY[entity])
    if entity:
        try:
            people = route_rules.eligible(ap_router.approver_rows(db), entity, route_rules.EXECUTIVE)
        except Exception:
            people = []
        if people:
            return [p["email"] for p in people]
    return fallback_recipients()


def _notify(db, item: dict) -> None:
    """Email the people who prepare the entity's bills. A failed email is
    logged, never lost work: the item is on the AP Inbox page either way."""
    if item.get("status") == inbox.READY:
        title, body = "Invoice ready to submit", ("APEX has read this invoice and prepared the bill. "
                                                  "Check it, complete the purpose and approver, and submit.")
        link, button = f"{APP_URL}/ap/new?inbox={item['id']}", "Check and submit"
        sug = item.get("suggestion") or {}
        po = (json.loads(sug) if isinstance(sug, str) else sug).get("po") or {}
        if po.get("status") == "matched":
            title = f"Invoice against PO {po['label']} ready to submit"
            body = (f"APEX has read this invoice and prepared the bill against PO {po['label']} "
                    f"({po['currency']} {po['remaining']:,.2f} left on it). Check it and submit: "
                    "it needs Finance Approval only.")
        elif po.get("status") == "over":
            body += f" Note: it is more than is left on PO {po['label']}, so it takes the full approval route."
    else:
        title, body = "Invoice needs attention", item.get("reason") or "APEX could not prepare this bill on its own."
        link, button = f"{APP_URL}/ap/inbox?status=attention", "Open the AP Inbox"
    try:
        email_ap_inbox(recipients(db, item.get("entity")), item, title, body, link, button)
        db.from_(TABLE).update({"notified_at": _iso()}).eq("id", item["id"]).execute()
    except Exception:
        logger.exception("AP inbox: notification for %s failed", item.get("id"))


# ─── Used by the bill form (app/routers/ap.py) ────────────────────────────────

def for_form(db, item_id: str) -> dict:
    """The item a bill is being prepared from: must still be open."""
    item = _get(db, item_id)
    if item["status"] == inbox.RAISED:
        raise HTTPException(409, f"A bill was already raised from this email: {item.get('request_reference')}")
    if item["status"] in (inbox.RECEIVED, inbox.READING):
        raise HTTPException(409, "APEX is still reading this invoice: try again in a minute")
    if not item.get("document_data"):
        raise HTTPException(409, "The invoice file did not come through from Gmail: raise the bill by hand")
    return item


def document(item: dict) -> dict:
    return {"data": base64.b64decode(item["document_data"]), "name": item.get("document_name") or "invoice",
            "mime": item.get("document_mime") or "application/pdf"}


def mark_raised(db, item: dict, req: dict, user: dict) -> None:
    by = user.get("name") or user.get("email") or ""
    _set(db, item, {"status": inbox.RAISED, "request_id": req["id"], "request_reference": req["reference"],
                    "handled_by": by, "handled_at": _iso()}, "raised", req["reference"], by=by)


# ─── Page and actions ─────────────────────────────────────────────────────────

FILTERS = {
    "": ("Open", (inbox.READY, inbox.ATTENTION, inbox.RECEIVED, inbox.READING)),
    "ready": ("Ready to submit", (inbox.READY,)),
    "attention": ("Needs attention", (inbox.ATTENTION,)),
    "duplicate": ("Already in APEX", (inbox.DUPLICATE,)),
    "raised": ("Bill raised", (inbox.RAISED,)),
    "dismissed": ("Dismissed", (inbox.DISMISSED,)),
}


def _rows(db, status: str) -> list:
    wanted = FILTERS.get(status, FILTERS[""])[1]
    rows = []
    for s in wanted:
        rows += db.from_(TABLE).select(LIST_COLUMNS).eq("status", s).execute().data or []
    rows.sort(key=lambda r: str(r.get("received_at") or r.get("created_at") or ""), reverse=True)
    for r in rows:                                     # the list needs only the PO, not the whole draft
        sug = r.pop("suggestion", None)
        if isinstance(sug, str):
            try:
                sug = json.loads(sug)
            except ValueError:
                sug = None
        r["po"] = (sug or {}).get("po")
    return rows[:300]


def _counts(db) -> dict:
    return {k: len(db.from_(TABLE).select("id").eq("status", s).execute().data or [])
            for k, s in (("ready", inbox.READY), ("attention", inbox.ATTENTION), ("waiting", inbox.RECEIVED))}


def mailbox_health(db) -> list:
    try:
        beats = db.from_("ap_inbox_heartbeat").select("*").execute().data or []
    except Exception:
        return []
    out = []
    for b in beats:
        seen = _when(b.get("last_seen"))
        mins = int((_now() - seen).total_seconds() // 60) if seen else None
        out.append({**b, "minutes": mins, "stale": mins is None or mins > AP_INBOX_STALE_MINUTES})
    return out


def _require(user: dict, roles=None) -> None:
    if user.get("role") not in (roles or ap_router.AP_CREATE_ROLES):
        raise HTTPException(403, "Your role can't use the AP Inbox")


@router.get("/ap/inbox")
async def inbox_page(request: Request, status: str = ""):
    user = get_current_user(request)
    _require(user)
    db = _db()
    rows = _rows(db, status)
    stamp = ap_router.live_stamp([(r["id"], r["status"]) for r in rows])
    return ap_router._render(request, "inbox", {
        "user": user, "rows": rows, "status": status if status in FILTERS else "", "filters": FILTERS,
        "inbox_labels": inbox.STATUS_LABELS, "counts": _counts(db), "health": mailbox_health(db),
        "intake_on": bool(AP_INBOX_API_KEY), "reading_on": invoice_reader.enabled(),
        "live_stamp": stamp, "live_url": f"/api/ap/inbox/live?status={status}",
        "live_page": f"/ap/inbox?status={status}" if status else "/ap/inbox"})


@router.get("/api/ap/inbox/live")
async def inbox_live(request: Request, status: str = ""):
    _require(get_current_user(request))
    rows = _rows(_db(), status)
    return JSONResponse({"stamp": ap_router.live_stamp([(r["id"], r["status"]) for r in rows])})


@router.get("/api/ap/inbox/{item_id}/file")
async def inbox_file(request: Request, item_id: str):
    _require(get_current_user(request))
    item = _get(_db(), item_id, "document_data,document_name,document_mime")
    if not item.get("document_data"):
        raise HTTPException(404, "The file did not come through from Gmail")
    name = (item.get("document_name") or "invoice").replace('"', "")
    return Response(base64.b64decode(item["document_data"]), media_type=item.get("document_mime") or "application/pdf",
                    headers={"Content-Disposition": f'inline; filename="{name}"', "Cache-Control": "private, no-store"})


@router.post("/api/ap/inbox/{item_id}/dismiss")
async def inbox_dismiss(request: Request, item_id: str, reason: str = Form("")):
    user = get_current_user(request)
    _require(user)
    reason = " ".join(reason.split())
    if len(reason) < 5:
        return JSONResponse({"error": "Say why it is dismissed (e.g. 'statement, not an invoice')"}, status_code=422)
    db = _db()
    item = _get(db, item_id)
    if item["status"] in (inbox.RAISED, inbox.DISMISSED):
        return JSONResponse({"error": "This item is already closed"}, status_code=409)
    by = user.get("name") or user.get("email") or ""
    _set(db, item, {"status": inbox.DISMISSED, "handled_by": by, "handled_at": _iso(),
                    "reason": f"Dismissed: {reason}"}, "dismissed", reason, by=by)
    return JSONResponse({"ok": True})


@router.post("/api/ap/inbox/{item_id}/reopen")
async def inbox_reopen(request: Request, item_id: str):
    """Put a dismissed or 'already in APEX' item back to be read again."""
    user = get_current_user(request)
    _require(user, MANAGE_ROLES)
    db = _db()
    item = _get(db, item_id)
    if item["status"] not in (inbox.DISMISSED, inbox.DUPLICATE):
        return JSONResponse({"error": "Only a dismissed or 'already in APEX' item can be reopened"}, status_code=409)
    by = user.get("name") or user.get("email") or ""
    nxt = inbox.RECEIVED if item.get("document_data") else inbox.ATTENTION
    _set(db, item, {"status": nxt, "handled_by": None, "handled_at": None, "attempts": 0, "invoice_read": None,
                    "duplicate_of": None}, "reopened", by=by)
    if nxt == inbox.RECEIVED:
        claimed = _claim(db, {**item, "status": nxt, "attempts": 0})
        if claimed:
            await process_item(db, item_id)
    return JSONResponse({"ok": True})


@router.post("/api/ap/inbox/{item_id}/retry")
async def inbox_retry(request: Request, item_id: str):
    """Read the invoice again now (after an outage, or a vendor added in Zoho)."""
    user = get_current_user(request)
    _require(user)
    db = _db()
    item = _get(db, item_id)
    if item["status"] != inbox.ATTENTION or not item.get("document_data"):
        return JSONResponse({"error": "Only an item needing attention, with its file, can be read again"}, status_code=409)
    by = user.get("name") or user.get("email") or ""
    keep_read = item.get("reason_code") in ("vendor_unknown", "zoho_unavailable", "entity_unclear")
    item = _set(db, item, {"status": inbox.RECEIVED, "attempts": 0,
                           "invoice_read": item.get("invoice_read") if keep_read else None}, "retry", by=by)
    if _claim(db, item):
        item = await process_item(db, item_id)
    return JSONResponse({"ok": True, "status": item["status"], "reason": item.get("reason")})


# ─── Daily safety net (app/jobs/ap_daily.py) ──────────────────────────────────

async def run_daily(db, limit: int = 5) -> dict:
    """Read anything the script left waiting, and raise the alarm if a mailbox
    has stopped reporting."""
    done = 0
    for _ in range(limit):
        if not await process_next(db):
            break
        done += 1
    alerted = 0
    for h in mailbox_health(db):
        if h["stale"] and not h.get("stale_alerted_at"):
            try:
                email_ap_inbox_stale(fallback_recipients(), h["mailbox"], h["minutes"] or 0, h.get("last_error") or "")
                db.from_("ap_inbox_heartbeat").update({"stale_alerted_at": _iso()}).eq("mailbox", h["mailbox"]).execute()
                alerted += 1
            except Exception:
                logger.exception("AP inbox: stale-mailbox alert failed")
    return {"inbox_processed": done, "inbox_stale_alerts": alerted}
