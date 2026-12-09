"""AP → Approvers: the lists the approval routes are picked from
(app/services/ap_route.py). Finance sees them; only an admin changes them.
Registered BEFORE app.routers.ap so /ap/approvers is not read as a request id.
"""
import re

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import JSONResponse

from app.config import ORGS
from app.deps import get_current_user
from app.routers.ap import FINANCE_ROLES, _audit, _db, _ip, _now, _render
from app.services import ap_route as route_rules

router = APIRouter()
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _admin(request: Request) -> dict:
    user = get_current_user(request)
    if user.get("role") != "admin":
        raise HTTPException(403, "Only an admin can change the approver lists")
    return user


@router.get("/ap/approvers")
async def approvers_page(request: Request):
    user = get_current_user(request)
    if user.get("role") not in FINANCE_ROLES:
        raise HTTPException(403, "Only finance can see the approver lists")
    db = _db()
    rows = sorted(db.from_("ap_approvers").select("*").eq("active", True).execute().data or [],
                  key=lambda r: (r.get("entity") != route_rules.ALL_ENTITIES, r.get("entity") or "",
                                 (r.get("name") or "").lower()))
    by_step = {s: [r for r in rows if r.get("step") == s] for s in route_rules.LIST_KINDS}
    users = []
    if user.get("role") == "admin":
        users = [u for u in db.from_("users").select("name,email,status").execute().data or []
                 if u.get("email") and u.get("status") != "deleted"]
    return _render(request, "approvers", {"user": user, "by_step": by_step, "orgs": ORGS, "users": users,
                                          "step_labels": route_rules.STEP_LABELS})


@router.post("/api/ap/approvers")
async def approver_add(request: Request, entity: str = Form(""), step: str = Form(""), name: str = Form(""),
                       email: str = Form("")):
    user = _admin(request)
    entity = (entity or "").strip().upper()
    name, email = " ".join((name or "").split()), (email or "").strip().lower()
    errors = []
    if entity != route_rules.ALL_ENTITIES and entity not in ORGS:
        errors.append("Choose an entity, or All entities")
    if step not in route_rules.LIST_KINDS:
        errors.append("Choose the list: Finance Executive, Reviewer, 1st Approver or Finance Approval")
    if len(name) < 2:
        errors.append("Enter the person's name")
    if not EMAIL_RE.match(email):
        errors.append("Enter a valid email: the approval links are sent there")
    if errors:
        return JSONResponse({"errors": errors}, status_code=422)
    db = _db()
    live = db.from_("ap_approvers").select("*").eq("active", True).execute().data or []
    if any(r.get("entity") == entity and r.get("step") == step and (r.get("email") or "").lower() == email
           for r in live):
        return JSONResponse({"errors": [f"{name} is already a {route_rules.STEP_LABELS[step].lower()} there"]},
                            status_code=409)
    by = user.get("name") or user.get("email", "")
    db.from_("ap_approvers").insert({"entity": entity, "step": step, "name": name, "email": email,
                                     "active": True, "created_by": by}).execute()
    _audit(db, None, "AP_APPROVER_ADDED", by, user.get("id"), _ip(request),
           {"entity": entity, "step": step, "name": name, "email": email})
    return JSONResponse({"ok": True})


@router.post("/api/ap/approvers/{approver_id}/remove")
async def approver_remove(request: Request, approver_id: str):
    """Off the list for new requests. Links already sent stay valid."""
    user = _admin(request)
    db = _db()
    rows = db.from_("ap_approvers").select("*").eq("id", approver_id).limit(1).execute().data or []
    if not rows or not rows[0].get("active"):
        raise HTTPException(404, "Approver not found")
    by = user.get("name") or user.get("email", "")
    db.from_("ap_approvers").update({"active": False, "removed_by": by, "removed_at": _now()}).eq(
        "id", approver_id).execute()
    r = rows[0]
    _audit(db, None, "AP_APPROVER_REMOVED", by, user.get("id"), _ip(request),
           {"entity": r.get("entity"), "step": r.get("step"), "name": r.get("name"), "email": r.get("email")})
    return JSONResponse({"ok": True})
