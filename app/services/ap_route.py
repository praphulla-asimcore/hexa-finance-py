"""Approval routes for AP – Overheads bills and AP – PR purchase requests.
Rules only, no DB or email.

Admins keep the approver lists in APEX (AP → Approvers, table ap_approvers):
per entity — or '*' for every entity — who may be a Reviewer, a 1st Approver
and who gives Finance Approval.

  * A PR, and a bill or advance with no purchase order:
        Reviewer → 1st Approver → Finance Approval
    The preparer picks the Reviewer and the 1st Approver from those lists;
    Finance Approval is whoever is on that list for the entity.
  * A bill raised by finance against an approved PR's PO, within the PO
    (AP_PO_TOLERANCE_PCT): the spend was approved on the PR, so it needs
    Finance Approval only. Over the PO it takes the full route.

The Finance Approval step goes to everyone on that list for the entity; the
first to act decides, and the other links are withdrawn. A route with no
reviewer named (recurring bills and requests from before the reviewer could
be picked) sends the Reviewer step the same way, to the whole reviewer list. Nobody approves their own
request, and nobody takes two steps on one request — except that when the
Finance Approval list has nobody else left, whoever took an earlier step
(e.g. the 1st Approver) may give Finance Approval too (Praphulla, 28 Dec
2026: Ali's HSSB PR, Finance list Ali and Dato Thiru, Thiru 1st Approver).
The preparer never approves their own request.

The chosen route is stored on the request (approval_route). Requests from
before routes existed have none and finish on the old reviewer / final flow.
"""
from app.services.ap import PENDING_APPROVAL, PENDING_FINAL, PENDING_REVIEW

REVIEWER, APPROVER, FINANCE = "reviewer", "approver", "finance"
EXECUTIVE = "executive"                      # Finance Executive: raises bills against a PO (not an approval step)
LIST_KINDS = (EXECUTIVE, REVIEWER, APPROVER, FINANCE)
LEGACY_FINAL = "final"                       # tokens of requests from before routes
STEPS = (REVIEWER, APPROVER, FINANCE)
FULL_ROUTE = [REVIEWER, APPROVER, FINANCE]
FINANCE_ONLY = [FINANCE]
ALL_ENTITIES = "*"

STEP_LABELS = {REVIEWER: "Reviewer", APPROVER: "1st Approver", FINANCE: "Finance Approval",
               LEGACY_FINAL: "Final Approver", EXECUTIVE: "Finance Executive"}
STEP_STATUS = {REVIEWER: PENDING_REVIEW, APPROVER: PENDING_APPROVAL, FINANCE: PENDING_FINAL,
               LEGACY_FINAL: PENDING_FINAL}
# What each step writes on the request when it approves.
STEP_FIELDS = {REVIEWER: ("reviewer_name", "reviewed_at"),
               APPROVER: ("first_approver_name", "first_approved_at"),
               FINANCE: ("final_approver_name", "approved_at")}


def _email(x) -> str:
    return (x or "").strip().lower()


def eligible(rows: list, entity: str, step: str, exclude=()) -> list:
    """Active approvers for the step and entity (or every entity), one per
    email, without the people in `exclude` (emails)."""
    entity = (entity or "").upper()
    skip = {_email(e) for e in exclude if e}
    out, seen = [], set()
    for r in sorted(rows or [], key=lambda r: (r.get("entity") == ALL_ENTITIES, (r.get("name") or "").lower())):
        em = _email(r.get("email"))
        if (r.get("active", True) and r.get("step") == step and r.get("entity") in (entity, ALL_ENTITIES)
                and em and em not in skip and em not in seen):
            seen.add(em)
            out.append({"id": str(r.get("id")), "name": r.get("name") or r.get("email"), "email": r.get("email"),
                        "entity": r.get("entity")})
    return out


def may_bill_po(rows: list, entity: str, user: dict) -> bool:
    """Bills against a PO are raised by the entity's Finance Executives (or an admin)."""
    if user.get("role") == "admin":
        return True
    return any(_email(p["email"]) == _email(user.get("email")) for p in eligible(rows, entity, EXECUTIVE))


def options(rows: list, entity: str, preparer_email: str) -> dict:
    """What the bill / PR form shows: the Reviewers and 1st Approvers to pick
    from, and the Finance Approval names."""
    return {REVIEWER: eligible(rows, entity, REVIEWER, [preparer_email]),
            APPROVER: eligible(rows, entity, APPROVER, [preparer_email]),
            FINANCE: [{"name": f["name"]} for f in eligible(rows, entity, FINANCE, [preparer_email])]}


def _person(p: dict) -> dict:
    return {"name": p["name"], "email": p["email"]}


WHERE = "AP → Approvers"


def build(rows: list, entity: str, preparer_email: str, *, approver_id: str = "", reviewer_id: str = "",
          finance_only: bool = False, **_ignored) -> tuple[dict | None, list]:
    """The route for a new request → (route, errors). The Reviewer and the 1st
    Approver are picked (no reviewer picked: the whole reviewer list); Finance
    Approval comes from its list when the step starts."""
    entity = (entity or "").upper()
    if finance_only:
        route = {"steps": list(FINANCE_ONLY)}
    else:
        approvers = eligible(rows, entity, APPROVER, [preparer_email])
        ap = next((p for p in approvers if p["id"] == str(approver_id or "")), None)
        if not approvers:
            return None, [f"No 1st approver is set up for {entity} (other than you): ask an admin to add one in {WHERE}"]
        if not ap:
            return None, ["Choose the 1st approver"]
        route = {"steps": list(FULL_ROUTE), APPROVER: _person(ap)}
        if str(reviewer_id or "").strip():
            rv = next((p for p in eligible(rows, entity, REVIEWER, [preparer_email]) if p["id"] == str(reviewer_id)), None)
            if not rv:
                return None, ["Choose the reviewer"]
            if _email(rv["email"]) == _email(ap["email"]):
                return None, [f"{rv['name']} can't be both the reviewer and the 1st approver: choose someone else for one of them"]
            route[REVIEWER] = _person(rv)
    errors = recheck(rows, entity, preparer_email, route)
    return (None, errors) if errors else (route, [])


def recheck(rows: list, entity: str, preparer_email: str, route: dict) -> list:
    """Can this route run today (a new request, or a recurring bill's stored
    route)? → errors."""
    errors = []
    p = route.get(APPROVER)
    if APPROVER in route["steps"] and p and not any(
            _email(x["email"]) == _email(p["email"]) for x in eligible(rows, entity, APPROVER, [preparer_email])):
        errors.append(f"{p['name']} is no longer a 1st approver for {entity}")
    r = route.get(REVIEWER)
    if REVIEWER in route["steps"] and r and not any(
            _email(x["email"]) == _email(r["email"]) for x in eligible(rows, entity, REVIEWER, [preparer_email])):
        errors.append(f"{r['name']} is no longer a reviewer for {entity}")
    elif REVIEWER in route["steps"] and not r and not step_pool(rows, entity, {**route, REVIEWER: None}, REVIEWER, preparer_email):
        errors.append(f"No reviewer is set up for {entity} other than the people on this request: "
                      f"ask an admin to add one in {WHERE}")
    if not step_pool(rows, entity, route, FINANCE, preparer_email):
        errors.append(f"No finance approver is set up for {entity} other than the people on this request: "
                      f"ask an admin to add one in {WHERE}")
    return errors


def involved(route: dict, preparer_email: str) -> list:
    return [preparer_email] + [route[s]["email"] for s in (REVIEWER, APPROVER) if route.get(s)]


def step_pool(rows: list, entity: str, route: dict, step: str, preparer_email: str) -> list:
    """Who gets the link for a Reviewer or Finance step: everyone on that list
    for the entity except the preparer and whoever took another step. For
    Finance, if that leaves nobody, everyone on the list but the preparer."""
    pool = eligible(rows, entity, step, involved(route, preparer_email))
    if not pool and step == FINANCE:
        pool = eligible(rows, entity, step, [preparer_email])
    return [_person(p) for p in pool]


def finance_pool(rows: list, entity: str, route: dict, preparer_email: str) -> list:
    return step_pool(rows, entity, route, FINANCE, preparer_email)


def describe(route: dict) -> str:
    """'Reviewer: A → 1st Approver: B → Finance Approval', for the audit log."""
    return " → ".join(f"{STEP_LABELS[s]}: {route[s]['name']}" if route.get(s) else STEP_LABELS[s]
                      for s in route["steps"])


def first_step(route: dict) -> str:
    return route["steps"][0]


def next_step(route: dict, step: str) -> str | None:
    steps = route["steps"]
    i = steps.index(step) if step in steps else len(steps)
    return steps[i + 1] if i + 1 < len(steps) else None


def progress(req: dict, pools: dict | None = None) -> list:
    """[{step, label, who, at, state}] for the request page: done | current |
    waiting | rejected. pools: {step: "names"} for steps nobody has taken yet."""
    route = req.get("approval_route")
    if not route:
        return []
    status = req.get("status")
    out, current_seen = [], False
    for step in route["steps"]:
        name_f, at_f = STEP_FIELDS[step]
        who = (req.get(name_f) or (route.get(step) or {}).get("name") or (pools or {}).get(step)
               or STEP_LABELS[step])
        if req.get(at_f) and (step != FINANCE or req.get(name_f)):
            state = "done"
        elif status == STEP_STATUS[step] and not current_seen:
            state, current_seen = "current", True
        elif status in ("rejected", "cancelled") and not current_seen:
            state, current_seen = status, True
        else:
            state = "waiting"
        out.append({"step": step, "label": STEP_LABELS[step], "who": who, "at": req.get(at_f) if state == "done" else None,
                    "state": state})
    return out
