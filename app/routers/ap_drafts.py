"""Drafts of vendor bills, staff claims and purchase requests.

A draft is its owner's half-filled form, kept until they submit or delete it:
no reference number, no approval. Only its owner can open, change, submit or
delete it. Admins and Finance (FINANCE_ROLES) can also see everyone's
purchase-request (AP – PR) drafts, read-only (Praphulla, 27 Dec 2026), to
chase unfinished PRs; bill and staff-claim drafts stay their owner's alone. "Save as draft" sends
the form exactly as "Submit" would (all checks are left to the submit); opening
the draft fills the form in again, files included, and submitting it goes
through the normal create endpoint with draft_id, which removes the draft.

Staff claim drafts are stored as kind 'bill' with fields.kind = 'claim' (the
claim form posts kind=claim), so they need no change to the table's kinds
and are listed with the bill drafts on AP – Overheads.
"""
import base64
import json
import logging
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response

from app.deps import get_current_user
from app.routers import ap as ap_router

logger = logging.getLogger("hexa.ap.drafts")
router = APIRouter()

TABLE = "ap_drafts"
KINDS = ("bill", "pr", "claim")
OPEN_URL = {"bill": "/ap/new?draft=", "claim": "/ap/claims/new?draft=", "pr": "/ap/pr/new?draft="}
FILE_FIELD = {"bill": "document", "claim": "receipts", "pr": "documents"}
MAX_FILE_BYTES = 10 * 1024 * 1024
LIST_COLS = "id,kind,owner_id,entity,label,fields,updated_at,created_at"
# What a form posts that isn't a field to keep.
_SKIP = {"document", "documents", "receipts", "draft_id", "kind_of_draft", "files_separately"}
SETUP_MSG = "Drafts are not set up yet: run db/ap_drafts.sql on the database."


def _db():
    return ap_router._db()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _mine(user: dict, row: dict) -> bool:
    return str(row.get("owner_id")) == str(user.get("id"))


SHARED_KINDS = ("pr",)                # drafts admins and Finance can see, read-only


def sees_all(user: dict, kind: str = "pr") -> bool:
    """Admins and Finance see everyone's PR drafts, read-only."""
    return kind in SHARED_KINDS and user.get("role") in ap_router.FINANCE_ROLES


def kind_of(row: dict) -> str:
    """bill, claim or pr: claims are stored as bill drafts with fields.kind = claim."""
    if row.get("kind") == "bill" and fields_of(row).get("kind") == "claim":
        return "claim"
    return row.get("kind") or ""


def get_draft(db, draft_id: str, user: dict, kind: str | None = None) -> dict:
    """The user's own draft, or 404 (someone else's draft doesn't exist for them)."""
    try:
        rows = db.from_(TABLE).select("*").eq("id", draft_id).limit(1).execute().data or []
    except Exception:
        rows = []
    if not rows or not _mine(user, rows[0]) or (kind and kind_of(rows[0]) != kind):
        raise HTTPException(404, "Draft not found")
    return rows[0]


def viewable_draft(db, draft_id: str, user: dict) -> dict:
    """The draft, for its owner or for admins and Finance; else 404."""
    try:
        rows = db.from_(TABLE).select("*").eq("id", draft_id).limit(1).execute().data or []
    except Exception:
        rows = []
    if not rows or not (_mine(user, rows[0]) or sees_all(user, kind_of(rows[0]))):
        raise HTTPException(404, "Draft not found")
    return rows[0]


def others_drafts(db, user: dict, kind: str) -> list:
    """Everyone else's drafts of one kind, for admins and Finance; [] for
    anyone else or when the table is missing. Each opens read-only."""
    if not sees_all(user, kind):
        return []
    try:
        rows = db.from_(TABLE).select(LIST_COLS + ",owner_email").eq("kind", kind) \
                 .order("updated_at", desc=True).execute().data or []
    except Exception:
        return []
    out = [{**{k: v for k, v in r.items() if k != "fields"}, "what": kind_of(r), "open": f"/ap/drafts/{r['id']}"}
           for r in rows if not _mine(user, r)]
    return sorted(out, key=lambda r: str(r.get("updated_at") or r.get("created_at") or ""), reverse=True)


def my_drafts(db, user: dict, kind: str) -> list:
    """The user's drafts of one kind (bill: with their staff claims), newest
    first, each with the URL that opens it. [] if the table is missing."""
    try:
        rows = db.from_(TABLE).select(LIST_COLS).eq("owner_id", str(user.get("id") or "")).eq("kind", kind) \
                 .order("updated_at", desc=True).execute().data or []
    except Exception:
        return []
    out = [{**{k: v for k, v in r.items() if k != "fields"}, "what": kind_of(r), "open": OPEN_URL[kind_of(r)] + str(r["id"])}
           for r in rows]
    return sorted(out, key=lambda r: str(r.get("updated_at") or r.get("created_at") or ""), reverse=True)


def consume(db, draft_id: str, user: dict) -> None:
    """The draft was submitted: remove it. Never fails the submit."""
    if not draft_id:
        return
    try:
        get_draft(db, draft_id, user)
        db.from_(TABLE).delete().eq("id", draft_id).execute()
    except Exception:
        logger.warning("Draft %s could not be removed after submitting", draft_id)


def fields_of(draft: dict) -> dict:
    f = draft.get("fields") or {}
    return f if isinstance(f, dict) else {}


def files_meta(draft: dict) -> list:
    return [{"name": d.get("name"), "mime": d.get("mime"), "size": d.get("size")} for d in draft.get("documents") or []]


def bill_prefill(draft: dict) -> dict:
    """The draft in the shape the bill form's prefill reads."""
    f = fields_of(draft)
    return {**f, "id": None, "total_amount": f.get("amount") or "", "lines": f.get("lines") or [], "tags": f.get("tags") or []}


@router.post("/api/ap/drafts")
async def save_draft(request: Request):
    """Create or update a draft from the form as posted."""
    user = get_current_user(request)
    if user.get("role") not in ap_router.AP_CREATE_ROLES:
        return JSONResponse({"errors": ["Your role can't raise AP requests"]}, status_code=403)
    form = await request.form()
    kind = str(form.get("kind_of_draft") or "")
    if kind not in KINDS:
        return JSONResponse({"errors": ["Unknown kind of draft"]}, status_code=422)
    fields = {}
    for k in form.keys():
        if k in _SKIP:
            continue
        v = form.get(k)
        if isinstance(v, str):
            fields[k] = v[:20000]
    for k in ("lines", "tags"):
        try:
            v = json.loads(fields.get(k) or "[]")
            fields[k] = v if isinstance(v, list) else []
        except ValueError:
            fields[k] = []
    if kind == "claim":
        fields["kind"] = "claim"
    docs = []
    # files_separately: the page sends the attachments one by one afterwards
    # (/api/ap/drafts/{id}/files), so no single request goes over Vercel's
    # 4.5 MB request limit (27 Dec 2026). The draft's files are reset here.
    separately = str(form.get("files_separately") or "") == "1"
    for f in ([] if separately else form.getlist(FILE_FIELD[kind])):
        if getattr(f, "filename", None):
            data = await f.read()
            if len(data) > MAX_FILE_BYTES:
                return JSONResponse({"errors": [f"{f.filename} is over 10 MB"]}, status_code=422)
            docs.append({"name": f.filename[:255], "mime": (f.content_type or "").lower(), "size": len(data),
                         "data": base64.b64encode(data).decode()})
    label = str(form.get("draft_label") or "").strip()[:200]
    fields.pop("draft_label", None)
    row = {"kind": "bill" if kind == "claim" else kind, "entity": str(fields.get("entity") or "").upper() or None, "label": label,
           "fields": fields, "documents": docs, "updated_at": _now()}
    db = _db()
    draft_id = str(form.get("draft_id") or "")
    try:
        if draft_id:
            get_draft(db, draft_id, user, kind)
            db.from_(TABLE).update(row).eq("id", draft_id).execute()
            return JSONResponse({"ok": True, "id": draft_id})
        created = db.from_(TABLE).insert({**row, "owner_id": str(user.get("id") or ""),
                                          "owner_email": user.get("email", "")}).execute().data or []
    except HTTPException:
        raise
    except Exception:
        logger.exception("AP drafts: saving failed")
        return JSONResponse({"errors": [SETUP_MSG]}, status_code=503)
    return JSONResponse({"ok": True, "id": created[0]["id"]})


MAX_FILES = 10


@router.post("/api/ap/drafts/{draft_id}/files")
async def add_draft_file(request: Request, draft_id: str):
    """One attachment added to the user's own draft (sent one at a time)."""
    user = get_current_user(request)
    form = await request.form()
    db = _db()
    d = get_draft(db, draft_id, user)
    f = form.get("file")
    if not getattr(f, "filename", None):
        return JSONResponse({"errors": ["No file was sent"]}, status_code=422)
    data = await f.read()
    if len(data) > MAX_FILE_BYTES:
        return JSONResponse({"errors": [f"{f.filename} is over 10 MB"]}, status_code=422)
    docs = list(d.get("documents") or [])
    if len(docs) >= MAX_FILES:
        return JSONResponse({"errors": [f"A draft can keep at most {MAX_FILES} files"]}, status_code=422)
    docs.append({"name": f.filename[:255], "mime": (f.content_type or "").lower(), "size": len(data),
                 "data": base64.b64encode(data).decode()})
    try:
        db.from_(TABLE).update({"documents": docs, "updated_at": _now()}).eq("id", draft_id).execute()
    except Exception:
        logger.exception("AP drafts: adding a file failed")
        return JSONResponse({"errors": [f"{f.filename} could not be saved: try again"]}, status_code=503)
    return JSONResponse({"ok": True, "files": len(docs)})


@router.get("/api/ap/drafts/{draft_id}/files/{index}")
async def draft_file(request: Request, draft_id: str, index: int):
    user = get_current_user(request)
    docs = viewable_draft(_db(), draft_id, user).get("documents") or []
    if not 0 <= index < len(docs):
        raise HTTPException(404, "File not found")
    d = docs[index]
    return Response(base64.b64decode(d["data"]), media_type=d.get("mime") or "application/octet-stream",
                    headers={"Content-Disposition": f'inline; filename="{d.get("name") or "file"}"'})


@router.post("/api/ap/drafts/{draft_id}/delete")
async def delete_draft(request: Request, draft_id: str):
    user = get_current_user(request)
    db = _db()
    get_draft(db, draft_id, user)
    db.from_(TABLE).delete().eq("id", draft_id).execute()
    return JSONResponse({"ok": True})


# Read-only view of a draft: what the owner has filled in so far.
_LABELS = {"entity": "Entity", "title": "Title", "vendor_name": "Vendor", "vendor_id": "Vendor ID",
           "currency": "Currency", "amount": "Amount", "invoice_number": "Invoice number", "invoice_date": "Invoice date",
           "due_date": "Due date", "business_purpose": "Business purpose", "department": "Department",
           "fund_type": "Fund type", "required_by": "Required by", "justification": "Justification"}
_HIDDEN = {"kind", "lines", "tags", "approver_id", "reviewer_id", "inbox_id"}


@router.get("/ap/drafts/{draft_id}")
async def view_draft(request: Request, draft_id: str):
    user = get_current_user(request)
    d = viewable_draft(_db(), draft_id, user)
    f = fields_of(d)
    rows = [(_LABELS.get(k, k.replace("_", " ").capitalize()), v) for k, v in f.items()
            if k not in _HIDDEN and str(v or "").strip()]
    lines = [ln for ln in (f.get("lines") or []) if isinstance(ln, dict)]
    cols = [k for k in ("description", "item_name", "quantity", "rate", "amount", "account_name", "account_id")
            if any(str(ln.get(k) or "").strip() for ln in lines)]
    ctx = {"user": user, "d": d, "what": kind_of(d), "rows": rows, "lines": lines, "cols": cols,
           "files": files_meta(d), "mine": _mine(user, d), "open": OPEN_URL[kind_of(d)] + str(d["id"])}
    return ap_router._render(request, "draft_view", ctx)
