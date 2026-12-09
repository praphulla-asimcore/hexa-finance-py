from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from app.config import TEMPLATES_DIR, get_entity_currency
from app.deps import get_current_user, try_get_user
from app.services.db import get_db
from app.services.currency import currency_prefix

router = APIRouter()
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))


@router.get("/")
async def root(request: Request):
    user = try_get_user(request)
    if not user:
        return RedirectResponse("/login", status_code=302)
    return RedirectResponse("/dashboard", status_code=302)


_AP_CARD_ROLES = {"admin", "preparer", "approver", "reviewer"}


def _ap_card(db) -> dict | None:
    """Vendor bills at a glance. None when the AP tables are not there yet."""
    from datetime import date
    try:
        today = date.today().isoformat()
        def rows(table, status, cols):
            return db.from_(table).select(cols).eq("status", status).execute().data or []
        pending = [r for st in ("pending_review", "pending_approval", "pending_final")
                   for r in rows("ap_requests", st, "id")]
        unpaid = rows("ap_requests", "bill_created", "id,due_date,payment_batch_id")
        to_approve = rows("ap_payment_batches", "pending_approval", "id")
        approved = rows("ap_payment_batches", "approved", "id,payout_date")
        return {
            "pendingApproval": len(pending),
            "unpaid": len(unpaid),
            "unscheduled": sum(1 for r in unpaid if not r.get("payment_batch_id")),
            "overdue": sum(1 for r in unpaid if str(r.get("due_date") or "9999")[:10] < today),
            "batchesToApprove": len(to_approve),
            "batchesPastPayout": sum(1 for b in approved if str(b.get("payout_date") or "9999")[:10] < today),
        }
    except Exception:
        return None


@router.get("/dashboard")
async def dashboard(request: Request):
    user = get_current_user(request)
    db = get_db()

    stats = {"byEntity": [], "byModule": [], "recentMonths": [], "excByMonth": [],
             "totalPosts": 0, "totalAmount": 0.0, "totalCurrencyTiles": []}
    posts = []
    recent_cases = []

    if db:
        try:
            # Recent-activity feeds (most recent cases / journal posts).
            p_resp = db.from_("payroll_cases").select(
                "id,reference,type,entity,entity_name,period,status,uploaded_by_name,uploaded_at,check_data,zoho_posted_at"
            ).order("created_at", desc=True).limit(10).execute()
            recent_cases = [{**c, "currencyPrefix": currency_prefix(get_entity_currency(c.get("entity", "")))}
                            for c in (p_resp.data or [])]

            j_resp = db.from_("journal_posts").select("*").order("posted_at", desc=True).limit(20).execute()
            posts = [{**p, "currencyPrefix": currency_prefix(get_entity_currency(p.get("entity", "")))}
                    for p in (j_resp.data or [])]

            # ── Aggregate completed work straight from the source tables ──
            # We read the cases/submissions directly (not the journal_posts ledger,
            # which only the final payment step writes to and which never receives
            # statutory at all), and bucket by the business *period* month. Only
            # the pg-shim-supported eq/order/limit are used; status sets that the
            # shim can't express with .in_() are filtered in Python.

            # CSI + Payroll: cases that finished the cycle (posted to Zoho).
            done_resp = db.from_("payroll_cases").select(
                "type,entity,entity_name,period,check_data,status"
            ).eq("status", "zoho_posted").execute()
            done_cases = done_resp.data or []

            # Statutory: submissions that are paid or posted to Zoho.
            stat_resp = db.from_("statutory_submissions").select(
                "entity,entity_name,contribution_month,total_amount,status"
            ).order("contribution_month", desc=True).execute()
            stat_subs = [s for s in (stat_resp.data or []) if s.get("status") in ("paid", "zoho_posted")]

            def _month_key(ym6) -> str:
                """'202606' or '202606-EOM' → '2026-06'."""
                ym6 = str(ym6 or "")[:6]
                return f"{ym6[:4]}-{ym6[4:6]}" if (len(ym6) == 6 and ym6.isdigit()) else ""

            by_entity: dict = {}
            by_module: dict = {}
            by_month: dict = {}
            exc_by_month: dict = {}
            # "amount"/"total" stay a blended raw sum across currencies -- used
            # ONLY as a rough visual proportion (bar width / chart height), never
            # displayed as a number. Anything actually SHOWN to the user reads
            # from byCurrency instead, since summing MYR+IDR+NPR as one figure
            # is financially meaningless without FX conversion (a separate,
            # not-yet-built gap).
            totals = {"amount": 0.0, "count": 0, "byCurrency": {}}

            def _add(module: str, entity: str, ym: str, amount: float) -> None:
                currency = get_entity_currency(entity)
                totals["amount"] += amount
                totals["count"] += 1
                totals["byCurrency"][currency] = totals["byCurrency"].get(currency, 0.0) + amount
                e = by_entity.setdefault(entity or "—", {"count": 0, "total": 0.0, "currency": currency})
                e["count"] += 1; e["total"] += amount
                m = by_module.setdefault(module, {"count": 0, "total": 0.0, "byCurrency": {}})
                m["count"] += 1; m["total"] += amount
                m["byCurrency"][currency] = m["byCurrency"].get(currency, 0.0) + amount
                if ym:
                    mo = by_month.setdefault(ym, {"count": 0, "total": 0.0, "byCurrency": {},
                                                   "csi": 0.0, "payroll": 0.0, "statutory": 0.0})
                    mo["count"] += 1; mo["total"] += amount
                    mo[module] = mo.get(module, 0.0) + amount
                    mo["byCurrency"][currency] = mo["byCurrency"].get(currency, 0.0) + amount

            for c in done_cases:
                cd = c.get("check_data") or {}
                module = "csi" if (c.get("type") or "").upper() == "CSI" else "payroll"
                amount = float(cd.get("ctcTotal") or cd.get("grossPayrollTotal") or 0)
                ym = _month_key(c.get("period"))
                _add(module, c.get("entity"), ym, amount)
                if ym:
                    flags = int(cd.get("flagCount") or 0)
                    em = exc_by_month.setdefault(ym, {"csi": 0, "payroll": 0})
                    em[module] = em.get(module, 0) + flags

            for s in stat_subs:
                amount = float(s.get("total_amount") or 0)
                ym = _month_key(s.get("contribution_month"))
                _add("statutory", s.get("entity"), ym, amount)

            def _currency_tiles(by_currency: dict) -> list:
                """[{currency, prefix, amount}], largest first, for rendering
                one KPI line per currency instead of one blended total."""
                return sorted(
                    [{"currency": k, "prefix": currency_prefix(k), "amount": v}
                     for k, v in by_currency.items() if v],
                    key=lambda x: x["amount"], reverse=True,
                )

            stats = {
                "byEntity": sorted([{"entity": k, **v} for k, v in by_entity.items()], key=lambda x: x["total"], reverse=True),
                "byModule": [{"module": k, **v, "currencyTiles": _currency_tiles(v["byCurrency"])} for k, v in by_module.items()],
                "recentMonths": sorted([{"month": k, **v, "currencyTiles": _currency_tiles(v["byCurrency"])}
                                        for k, v in by_month.items()], key=lambda x: x["month"], reverse=True)[:12],
                "excByMonth": sorted([{"month": k, **v} for k, v in exc_by_month.items()], key=lambda x: x["month"], reverse=True)[:12],
                "totalPosts": totals["count"],
                "totalAmount": totals["amount"],
                "totalCurrencyTiles": _currency_tiles(totals["byCurrency"]),
            }
        except Exception:
            recent_cases = recent_cases or []

    ctx = {"request": request, "user": user, "section": "dashboard", "stats": stats, "posts": posts,
           "recent_cases": recent_cases, "ap": _ap_card(db) if db and user.get("role") in _AP_CARD_ROLES else None}
    if request.headers.get("HX-Request"):
        return templates.TemplateResponse(request, "dashboard.html", ctx)
    return templates.TemplateResponse(request, "dashboard_page.html", ctx)


@router.get("/consultants")
async def consultants_page(request: Request):
    user = get_current_user(request)
    ctx = {"request": request, "user": user, "section": "beneficiaries"}
    if request.headers.get("HX-Request"):
        return templates.TemplateResponse(request, "consultants/list.html", ctx)
    return templates.TemplateResponse(request, "consultants/list_page.html", ctx)


@router.get("/reporting")
async def reporting_page(request: Request):
    user = get_current_user(request)
    ctx = {"request": request, "user": user, "section": "reporting"}
    if request.headers.get("HX-Request"):
        return templates.TemplateResponse(request, "reporting/list.html", ctx)
    return templates.TemplateResponse(request, "reporting/list_page.html", ctx)


@router.get("/reporting/reconciliation")
async def reconciliation_report(request: Request, period: str | None = None, entity: str | None = None):
    user = get_current_user(request)
    from app.services.reconciliation import fetch_reconciliation
    report = fetch_reconciliation(get_db(), period or None, entity or None)
    ctx = {"request": request, "user": user, "section": "reporting", "report": report}
    if request.headers.get("HX-Request"):
        return templates.TemplateResponse(request, "reporting/reconciliation.html", ctx)
    return templates.TemplateResponse(request, "reporting/reconciliation_page.html", ctx)