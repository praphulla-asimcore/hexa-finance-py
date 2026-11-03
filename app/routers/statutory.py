import base64
from datetime import datetime, timezone
from fastapi import APIRouter, Request, HTTPException
from fastapi.responses import HTMLResponse, Response
from fastapi.templating import Jinja2Templates

from app.config import TEMPLATES_DIR, ORGS, STATUTORY_NOS, get_entity_country, get_entity_currency, get_entity_org
from app.deps import get_current_user
from app.services.db import get_db
from app.services.currency import currency_prefix

router = APIRouter()
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

TYPE_LABELS = {
    "EPF":       "EPF",
    "SOCSO_EIS": "SOCSO + EIS",
    "HRDF":      "HRDF",
    "MTD":       "MTD / PCB",
    # Philippines (HCI)
    "PAGIBIG":    "Pag-IBIG (HDMF)",
    "PHILHEALTH": "PhilHealth",
    "SSS":        "SSS",
    "WHT":        "Withholding Tax",
    # Singapore (HSPL)
    "CPF":        "CPF",
    "SDL":        "SDL",
    "SHG":        "SHG / FWL",
    # Myanmar (HMCL)
    "SSB":        "SSB",
    "PIT":        "PIT",
    # Indonesia (PTHIT)
    "PPH21":      "PPh 21",
    "BPJS_TK":    "BPJS Ketenagakerjaan",
    "BPJS_KES":   "BPJS Kesehatan",
}
TYPE_ORDER = ["EPF", "SOCSO_EIS", "HRDF", "MTD", "PAGIBIG", "PHILHEALTH", "SSS", "WHT",
              "CPF", "SDL", "SHG", "SSB", "PIT"]

STATUS_INFO = {
    "file_ready":  ("File Ready",   "info"),
    "submitted":   ("Submitted",    "warning"),
    "paid":        ("Paid",         "warning"),
    "zoho_posted": ("Zoho Posted",  "success"),
}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _ctx(request, user, extra: dict = None) -> dict:
    base = {"request": request, "user": user, "section": "statutory",
            "type_labels": TYPE_LABELS, "status_info": STATUS_INFO}
    if extra:
        base.update(extra)
    return base


# ─── List ─────────────────────────────────────────────────────────────────────

@router.get("/statutory")
async def statutory_list(request: Request):
    user = get_current_user(request)
    db   = get_db()
    submissions = []
    if db:
        resp = db.from_("statutory_submissions").select(
            "id,entity,entity_name,statutory_type,wage_month,contribution_month,"
            "due_date,status,total_amount,total_ee_amount,total_er_amount,created_at"
        ).order("contribution_month", desc=True).order("entity").execute()
        submissions = [{**s, "currencyPrefix": currency_prefix(get_entity_currency(s.get("entity", "")))}
                       for s in (resp.data or [])]

    ctx = _ctx(request, user, {"submissions": submissions})
    tmpl = "statutory/list.html" if request.headers.get("HX-Request") else "statutory/list_page.html"
    return templates.TemplateResponse(request, tmpl, ctx)


# ─── Detail ───────────────────────────────────────────────────────────────────

@router.get("/statutory/{sub_id}")
async def statutory_detail(sub_id: str, request: Request):
    user = get_current_user(request)
    db   = get_db()
    sub  = _fetch_sub(sub_id, db)
    if not sub:
        raise HTTPException(404, "Submission not found")
    ctx  = _ctx(request, user, {"sub": sub, "type_label": TYPE_LABELS.get(sub["statutory_type"],""),
                                "currency_prefix": currency_prefix(get_entity_currency(sub.get("entity", "")))})
    tmpl = "statutory/detail.html" if request.headers.get("HX-Request") else "statutory/detail_page.html"
    return templates.TemplateResponse(request, tmpl, ctx)


def _fetch_sub(sub_id: str, db) -> dict | None:
    if not db:
        return None
    resp = db.from_("statutory_submissions").select("*").eq("id", sub_id).single().execute()
    return resp.data


async def _refresh(sub_id: str, db, request: Request, user: dict):
    sub = _fetch_sub(sub_id, db) or {}
    ctx = _ctx(request, user, {"sub": sub, "type_label": TYPE_LABELS.get(sub.get("statutory_type",""),""),
                               "currency_prefix": currency_prefix(get_entity_currency(sub.get("entity", "")))})
    return templates.TemplateResponse(request, "statutory/detail_inner.html", ctx)


# ─── Download ─────────────────────────────────────────────────────────────────

@router.get("/statutory/{sub_id}/download")
async def download_file(sub_id: str, request: Request):
    get_current_user(request)
    db  = get_db()
    sub = _fetch_sub(sub_id, db)
    if not sub or not sub.get("submission_file"):
        raise HTTPException(404, "File not generated yet")

    raw = base64.b64decode(sub["submission_file"])
    fn  = sub.get("submission_file_name") or f"{sub['statutory_type']}.xlsx"
    if fn.endswith(".csv"):
        mt = "text/csv"
    elif fn.endswith(".txt"):
        mt = "text/plain"
    else:
        mt = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    return Response(content=raw, media_type=mt,
                    headers={"Content-Disposition": f'attachment; filename="{fn}"'})


# ─── Mark submitted ───────────────────────────────────────────────────────────

@router.post("/statutory/{sub_id}/mark-submitted")
async def mark_submitted(sub_id: str, request: Request):
    user = get_current_user(request)
    db   = get_db()
    db.from_("statutory_submissions").update({
        "status": "submitted",
    }).eq("id", sub_id).eq("status", "file_ready").execute()
    return await _refresh(sub_id, db, request, user)


# ─── Confirm payment → auto Zoho ──────────────────────────────────────────────

@router.post("/statutory/{sub_id}/confirm-payment")
async def confirm_payment(sub_id: str, request: Request):
    user = get_current_user(request)
    db   = get_db()
    body = await request.form()
    payment_ref  = str(body.get("paymentRef", "")).strip()
    payment_date = str(body.get("paymentDate", "")).strip()

    def _err(msg):
        return HTMLResponse(msg, headers={"HX-Retarget": "#stat-error", "HX-Reswap": "textContent"})

    if not payment_ref:
        return _err("Payment reference is required.")
    if not payment_date:
        return _err("Payment date is required.")

    sub = _fetch_sub(sub_id, db)
    if not sub:
        return _err("Submission not found.")
    if sub.get("status") in ("paid", "zoho_posted"):
        return await _refresh(sub_id, db, request, user)

    now = _now()
    db.from_("statutory_submissions").update({
        "status":       "paid",
        "payment_ref":  payment_ref,
        "payment_date": payment_date,
        "confirmed_by": user.get("name") or user.get("email"),
        "confirmed_at": now,
    }).eq("id", sub_id).execute()

    # Auto-post Zoho clearing entry — non-blocking on failure
    zoho_err = None
    try:
        j_id = await _post_zoho(sub, payment_ref, payment_date)
        if j_id:
            db.from_("statutory_submissions").update({
                "status":         "zoho_posted",
                "zoho_journal_id": j_id,
                "zoho_posted_at":  now,
            }).eq("id", sub_id).execute()
    except Exception as e:
        zoho_err = str(e)

    return await _refresh(sub_id, db, request, user)


async def _post_zoho(sub: dict, payment_ref: str, payment_date: str) -> str | None:
    """Remittance: DR Statutory Liabilities - <scheme> / CR bank — clears what
    the CSI and Payroll accruals credited (see payroll_cases._CSI_ACCOUNTS)."""
    from app.services.zoho import post_journal_entry
    from app.routers.payroll_cases import _CSI_ACCOUNTS, _STATUTORY_TYPE_COMPONENT

    org_cfg = get_entity_org(sub["entity"])
    org_id  = org_cfg.get("id")
    if not org_id:
        raise ValueError(f"No Zoho org for entity {sub['entity']}")

    if get_entity_country(sub["entity"]) == "ID":
        return await _post_zoho_id(sub, org_id, payment_ref, payment_date)

    accts = _CSI_ACCOUNTS.get(org_id)
    if not accts:
        raise ValueError(f"Add {org_id} to _CSI_ACCOUNTS first.")
    bank_id = accts["bank"]

    statutory_type = sub.get("statutory_type", "")
    component      = _STATUTORY_TYPE_COMPONENT.get(statutory_type)
    if not component:
        raise ValueError(f"Unknown statutory type: {statutory_type}")
    payable_id = accts["statutory"].get(component)
    if not payable_id:
        raise ValueError(f"No Statutory Liabilities account for {component} in org {org_id}.")

    amount = float(sub.get("total_amount") or 0)
    if amount <= 0:
        raise ValueError("Zero amount — nothing to post.")

    lbl    = TYPE_LABELS.get(statutory_type, statutory_type)
    entity = sub["entity"]
    wm     = sub.get("wage_month", "")
    desc   = f"{entity}_Statutory_{lbl.replace(' ','_')}_{wm}"

    journal = await post_journal_entry(org_id, {
        "journal_date":     payment_date,
        "reference_number": f"STAT-{statutory_type}-{entity}-{wm}",
        "notes":            f"{lbl} Remittance – {wm} – {entity} – Ref: {payment_ref}",
        "line_items": [
            {"account_id": payable_id, "debit_or_credit": "debit",  "amount": amount, "description": desc},
            {"account_id": bank_id,    "debit_or_credit": "credit", "amount": amount, "description": desc},
        ],
    })
    return journal.get("journal_id")


async def _post_zoho_id(sub: dict, org_id: str, payment_ref: str, payment_date: str) -> str | None:
    """PTHIT remittance: PTHIT keeps employee and employer BPJS in separate
    liability accounts, so DR each side's account for its own total, CR
    Bank_Mandiri_IDR (see id_accounting.ID_REMITTANCE)."""
    from app.services.zoho import post_journal_entry
    from app.services.id_accounting import ID_ACCOUNT_IDS, ID_REMITTANCE

    statutory_type = sub.get("statutory_type", "")
    if statutory_type not in ID_REMITTANCE:
        raise ValueError(f"Unknown PTHIT statutory type: {statutory_type}")
    ee_key, er_key = ID_REMITTANCE[statutory_type]
    ee = round(float(sub.get("total_ee_amount") or 0), 2)
    er = round(float(sub.get("total_er_amount") or 0), 2) if er_key else 0.0
    if ee + er <= 0:
        raise ValueError("Zero amount — nothing to post.")
    lbl = TYPE_LABELS.get(statutory_type, statutory_type)
    entity, wm = sub["entity"], sub.get("wage_month", "")
    desc = f"{entity}_Statutory_{lbl.replace(' ', '_')}_{wm}"
    lines = [{"account_id": ID_ACCOUNT_IDS[k], "debit_or_credit": "debit", "amount": a, "description": desc}
             for k, a in ((ee_key, ee), (er_key, er)) if k and a > 0]
    lines.append({"account_id": ID_ACCOUNT_IDS["bank_idr"], "debit_or_credit": "credit",
                  "amount": round(ee + er, 2), "description": desc})
    journal = await post_journal_entry(org_id, {
        "journal_date":     payment_date,
        "reference_number": f"STAT-{statutory_type}-{entity}-{wm}",
        "notes":            f"{lbl} Remittance – {wm} – {entity} – Ref: {payment_ref}",
        "line_items":       lines,
    })
    return journal.get("journal_id")
