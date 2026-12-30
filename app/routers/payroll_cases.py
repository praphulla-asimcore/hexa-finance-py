import secrets
import hashlib
import base64
import bcrypt
import httpx
import calendar
import logging
import re as _re
import time
import asyncio
import psycopg
from datetime import datetime, timezone, date
from fastapi import APIRouter, Request, UploadFile, File, Form, HTTPException
from fastapi.responses import JSONResponse, HTMLResponse, Response, RedirectResponse
from fastapi.templating import Jinja2Templates

from app.config import TEMPLATES_DIR, APP_URL, APPROVERS, CASE_REVIEWER, PAYROLL_REVIEWER, REVIEWER_BY_ENTITY, ORGS, STATUTORY_NOS, ARIA_WEBHOOK_URL, get_entity_country, get_entity_currency, get_entity_org
from app.services.currency import fmt_currency, currency_prefix
from app.deps import get_current_user
from app.services.db import get_db
from app.services.parser import (parse_excel_buffer, parse_payroll_excel_buffer, np_entities_for_case,
                                 parse_id_deduction_kinds)
from html import escape as html_escape
from app.services.statutory import get_statutory_module
from app.services.zoho import (
    post_journal_entry, create_expense, attach_journal_document,
    delete_journal_entry, delete_expense, fetch_contacts, create_contact,
    fetch_reporting_tags, fetch_tag_options, create_tag_option, fetch_accounts,
)
from app.services.np_accounting import NP_ACCOUNT_IDS, np_journal_lines, resolve_np_accounts
from app.services.id_accounting import (
    ID_NONTAX_DEDUCTION_TYPES, ID_USD_CURRENCY_ID, account_label as _id_account_label, id_accrual_journals, id_person_lines,
    id_revenue_journals, billing_required as id_billing_required, is_pinned as _id_is_pinned, journal_fx, resolve_id_accounts,
)
from app.services.bank_files import (
    generate_and_store_bank_files_payroll, get_bank_file_generator,
    fetch_airtable_consultants, build_consultant_list, match_consultant,
    id_conflict, DOC_GATE_CODES,
)
from app.services.pdf import build_check_report_pdf, build_audit_package_pdf
from app.services.email import (
    email_check_approval, email_payment_approval, email_notify,
    email_return_to_preparer, email_arranger_exceptions,
)

router = APIRouter()
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
logger = logging.getLogger("hexa.payroll_cases")


# ─── Helpers ──────────────────────────────────────────────────────────────────

def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _get_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _round2(n) -> float:
    return round(float(n or 0), 2)


def _with_currency_prefix(cases: list[dict]) -> list[dict]:
    """Tag each case row with its own entity's currency prefix, for list
    views spanning multiple entities/currencies at once (a per-row prefix,
    not a blended total, so it stays correct regardless of mix)."""
    out = []
    for c in cases:
        cur = (c.get("check_data") or {}).get("currency") or get_entity_currency(c.get("entity", ""))
        out.append({**c, "currencyPrefix": currency_prefix(cur)})
    return out


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


async def _audit_log(db, case_id: str, event_type: str, by: str, user_id=None, ip=None, meta=None):
    try:
        db.from_("payroll_audit_log").insert({
            "case_id": case_id, "event_type": event_type, "performed_by": by,
            "user_id": str(user_id) if user_id else None,
            "ip_address": ip, "metadata": meta,
        }).execute()
    except Exception:
        pass


def _record_journal_post(db, kase: dict, *, org_id=None, journal_id=None,
                         journal_date: str = "", posted_count: int = 0,
                         total_amount=None, posted_by_email: str = "",
                         posted_by_name: str = "") -> bool:
    """Write the journal_posts ledger row for a posted case.

    journal_posts is the single source of truth the reconciliation report reads
    for 'Zoho actual', so EVERY path that flips a case to ``zoho_posted`` must
    call this — otherwise the case shows RM0 actual against a non-zero accrual.
    Idempotent on the case reference, so the confirm/director double-path, manual
    re-posts, and the backfill script never double-count. Returns True if a row
    was written. Failures are logged (not swallowed) but never abort the caller,
    since the money has already posted to Zoho by the time we get here."""
    ref = (kase.get("reference") or "").strip()
    if not ref:
        return False
    cd = kase.get("check_data") or {}
    if total_amount is None:
        # The same accrual figure the dashboard sums, so the two views agree.
        total_amount = cd.get("ctcTotal") or cd.get("grossPayrollTotal") or 0
    try:
        dup = db.from_("journal_posts").select("id").eq("reference_number", ref).limit(1).execute()
        if dup.data:
            return False
        db.from_("journal_posts").insert({
            "module":           (kase.get("type", "csi") or "csi").lower(),
            "entity":           kase.get("entity"),
            "org_id":           org_id or kase.get("zoho_org_id"),
            "journal_id":       journal_id,
            "reference_number": ref,
            "journal_date":     journal_date or (kase.get("payment_date") or _now()[:10]),
            "total_amount":     _round2(total_amount),
            "notes":            f"{kase.get('type', '')} – {kase.get('period', '')} – "
                                f"{kase.get('entity_name') or kase.get('entity')} – Ref: {ref} – "
                                f"{posted_count} consultants posted",
            "posted_by_email":  posted_by_email,
            "posted_by_name":   posted_by_name or posted_by_email,
        }).execute()
        return True
    except Exception:
        logger.exception("journal_posts ledger insert failed for case ref %s", ref)
        return False


async def fire_aria_webhook(db, case_id: str) -> None:
    """Notify ARIA that a CSI run posted to Zoho. Best-effort: never blocks or
    reverses the posting (called AFTER the status flip, outside the Zoho work).
    Failures are recorded in the audit trail only."""
    if not ARIA_WEBHOOK_URL:
        return
    try:
        kase = db.from_("payroll_cases").select("*").eq("id", case_id).single().execute().data
        if not kase:
            return
        ref  = (kase.get("reference") or "").strip()
        docs = db.from_("consultant_documents").select("*").eq("case_id", case_id).execute().data or []

        by_consultant: dict = {}
        for d in docs:
            cid = d.get("consultant_id")
            g = by_consultant.setdefault(cid, {
                "consultant_id": cid, "name": d.get("consultant_name") or cid,
                "net_pay": None, "documents": [],
            })
            g["documents"].append({
                "type": d.get("document_type"),
                "file_url": d.get("file_url"),
                "file_hash": d.get("file_hash"),
                "client_signed": bool(d.get("client_signed")),
                "fe_sighted": bool(d.get("fe_sighted")),
                "fe_sighted_by": d.get("fe_sighted_by"),
                "fe_sighted_at": d.get("fe_sighted_at"),
            })

        payload = {
            "run_ref": ref,
            "entity": kase.get("entity"),
            "period_month": kase.get("period"),
            "amount": (kase.get("check_data") or {}).get("netSalaryTotal"),
            "currency": "MYR",
            "payout_date": kase.get("payment_date"),
            "payroll_report_signed": True,
            "invoiced": bool(kase.get("invoiced", False)),
            "consultants": list(by_consultant.values()),
        }
        headers = {"X-Source": "APEX", "X-Run-Ref": ref}

        async with httpx.AsyncClient(timeout=15) as client:
            r = await client.post(ARIA_WEBHOOK_URL, json=payload, headers=headers)

        if r.status_code == 200:
            await _audit_log(db, case_id, "ARIA_WEBHOOK_FIRED", "ARIA Webhook", None, None, {
                "url": ARIA_WEBHOOK_URL, "run_ref": ref,
                "consultantCount": len(by_consultant), "documentCount": len(docs), "status_code": 200,
            })
        else:
            await _audit_log(db, case_id, "ARIA_WEBHOOK_FAILED", "ARIA Webhook", None, None, {
                "url": ARIA_WEBHOOK_URL, "run_ref": ref,
                "status_code": r.status_code, "error": (r.text or "")[:300],
            })
    except Exception as e:
        try:
            await _audit_log(db, case_id, "ARIA_WEBHOOK_FAILED", "ARIA Webhook", None, None,
                             {"error": str(e)[:300]})
        except Exception:
            pass


def _resolve_reviewer(kase: dict) -> dict | None:
    """Entity-specific reviewer wins — None when the entity has no reviewer
    step at all (HNPL: straight to the final approver); otherwise Payroll
    keeps Asim as the reviewer (temporary override), CSI uses Ikhram. Single
    source of truth for both the actual approval-token/email logic
    (send_check_approval) and the Step 3 display (approvers context in
    _case_detail_ctx) -- these drifted apart once already (display kept
    showing the global APPROVERS["reviewer"] even for entities with an
    override), so route both through here instead of duplicating the
    selection logic."""
    if CASE_REVIEWER:              # 26 Dec 2026: Ali reviews CSI and Payroll for every entity
        return CASE_REVIEWER
    entity = kase.get("entity", "")
    if entity in REVIEWER_BY_ENTITY:
        return REVIEWER_BY_ENTITY[entity]
    return PAYROLL_REVIEWER if kase.get("type") == "PAYROLL" else APPROVERS["reviewer"]


async def _skip_removed_reviewer(db, kase: dict, actor: str) -> dict:
    """A case sent for check approval BEFORE its entity's reviewer step was
    removed (REVIEWER_BY_ENTITY -> None) is still parked at "check_approval_sent"
    with a pending reviewer token. Move it on to the final approver as if it had
    been sent today: supersede the reviewer's link, issue the final approver's,
    email them. No-op (returns kase unchanged) for every other case.

    The status flip is a conditional UPDATE, so of two concurrent callers (the
    3s detail poller, the old email link, Resend) only the one that wins it
    issues the token and email."""
    if kase.get("status") != "check_approval_sent" or _resolve_reviewer(kase) is not None:
        return kase
    claimed = (db.from_("payroll_cases").update({"status": "check_reviewer_approved"})
               .eq("id", kase["id"]).eq("status", "check_approval_sent").execute()).data
    if not claimed:
        return kase
    now = _now()
    stale = (db.from_("payroll_approval_tokens").update({"status": "superseded", "action_at": now})
             .eq("case_id", kase["id"]).eq("step", 3).eq("approver_role", "reviewer")
             .eq("status", "pending").execute()).data or []
    final = APPROVERS["final"]
    token = secrets.token_hex(32)
    db.from_("payroll_approval_tokens").insert({
        "case_id": kase["id"], "step": 3,
        "approver_email": final["email"], "approver_name": final["name"],
        "approver_role": "final", "token": token, "status": "pending",
    }).execute()
    await _audit_log(db, kase["id"], "CHECK_REVIEWER_STEP_REMOVED", actor, None, None, {
        "entity": kase.get("entity"), "supersededReviewers": [t.get("approver_name") for t in stale],
        "sentTo": final["email"],
    })
    base_url = f"{APP_URL}/api/payroll-cases/approve/{token}"
    try:
        email_check_approval(final["email"], final["name"], "Final Approver", kase,
                             f"{base_url}?action=approve", f"{base_url}?action=reject")
        await _audit_log(db, kase["id"], "CHECK_APPROVAL_EMAIL_SENT", actor, None, None, {"to": final["email"], "role": "final"})
    except Exception as e:
        logger.exception("Failed to send final-approver email for case %s after reviewer step removal", kase["id"])
        await _audit_log(db, kase["id"], "CHECK_APPROVAL_EMAIL_FAILED", actor, None, None, {"to": final["email"], "role": "final", "error": str(e)})
    return {**kase, **claimed[0]}


def _get_arranger_emails(db, country: str = "") -> list:
    """Active arrangers, filtered to those scoped to `country` plus any
    unscoped arranger (country_scope NULL/empty -> receives every country's
    notifications, same as the pre-scoping behavior)."""
    try:
        resp = db.from_("users").select("email, country_scope").eq("role", "arranger").eq("status", "active").execute()
        return [
            u["email"] for u in (resp.data or [])
            if not (u.get("country_scope") or "").strip() or u["country_scope"] == country
        ]
    except Exception:
        return []


async def _create_or_update_statutory(kase: dict, db, triggered_by: str) -> None:
    """Called on CSI check_approved: create/update statutory submissions for EPF/SOCSO_EIS/HRDF/MTD."""
    from app.services.statutory_files import get_statutory_file_generators

    try:
        yr, mo, _cycle = _parse_period(kase.get("period", ""))
    except ValueError:
        return
    wage_month = f"{yr:04d}{mo:02d}"
    contribution_month = f"{yr+1}01" if mo == 12 else f"{yr:04d}{mo+1:02d}"
    due_date           = f"{contribution_month[:4]}-{contribution_month[4:6]}-15"

    entity      = kase.get("entity", "")
    entity_name = kase.get("entity_name", "")
    case_id     = kase["id"]

    # Fetch Airtable for statutory reference numbers (EPF No, SOCSO No, TIN) —
    # consultant_master/overrides don't carry these fields, so merging them in
    # would add nothing here while still risking an ambiguous-ID conflict
    # against stale Airtable rows (see build_consultant_list's docstring).
    try:
        airtable_list = await fetch_airtable_consultants()
    except Exception:
        airtable_list = []

    # Build enriched employee list — amounts taken EXACTLY from CSI data
    entities_data = (kase.get("parsed_data") or {}).get("entities", [])
    enriched = []
    for ent in entities_data:
        for emp in ent.get("employees", []):
            matched = match_consultant(emp, airtable_list)
            enriched.append({
                "employeeId":    emp.get("employeeId", ""),
                "name":          emp.get("name", ""),
                "idNumber":      (matched.get("idNumber") if matched else None) or emp.get("idNumber", ""),
                "epfNumber":     matched.get("epfNumber", "") if matched else "",
                "socsoNumber":   matched.get("socsoNumber", "") if matched else "",
                "taxRefNumber":  matched.get("taxRefNumber", "") if matched else "",
                "grossSalary":   float(emp.get("grossSalary") or 0),
                "netSalary":     float(emp.get("netSalary") or 0),
                "epfEmployee":   float(emp.get("epfEmployee") or 0),
                "epfEmployer":   float(emp.get("epfEmployer") or 0),
                "eisEmployee":   float(emp.get("eisEmployee") or 0),
                "eisEmployer":   float(emp.get("eisEmployer") or 0),
                "socsoEmployee": float(emp.get("socsoEmployee") or 0),
                "socsoEmployer": float(emp.get("socsoEmployer") or 0),
                "socsoLindung":  float(emp.get("socsoLindung") or 0),
                "hrdf":          float(emp.get("hrdf") or 0),
                "mtd":           float(emp.get("mtd") or 0),
                "healthEmployee": float(emp.get("healthEmployee") or 0),
                "healthEmployer": float(emp.get("healthEmployer") or 0),
                "shg":           float(emp.get("shg") or 0),
            })

    # Malaysia's 4 statutory bodies (EPF/SOCSO/EIS/HRDF/MTD) don't map 1:1 onto
    # other countries' schemes (e.g. Indonesia's BPJS Kesehatan/Ketenagakerjaan
    # + PPh21), so the employer-number kwargs stay MY-shaped here; other
    # countries simply have no entries in get_statutory_file_generators() yet,
    # so the loop below produces zero submissions for them rather than erroring.
    available = get_statutory_file_generators(get_entity_country(entity))
    employer_nos = STATUTORY_NOS.get(entity, {})
    all_generators = {
        "EPF":       (available.get("EPF"),       {"employer_epf_no":    employer_nos.get("epf", "")}),
        "SOCSO_EIS": (available.get("SOCSO_EIS"), {"employer_socso_no":  employer_nos.get("socso", "")}),
        "HRDF":      (available.get("HRDF"),      {"employer_hrdf_code": employer_nos.get("hrdf", "")}),
        "MTD":       (available.get("MTD"),       {"employer_mtd_no":    employer_nos.get("mtd", "")}),
    }
    generators = {k: (fn, kw) for k, (fn, kw) in all_generators.items() if fn}
    # PH / SG / MM contribution schedules take no employer-number kwargs.
    generators.update({k: (fn, {}) for k, fn in available.items() if k not in all_generators})

    for stat_type, (gen_fn, gen_kwargs) in generators.items():
        try:
            sub_for_gen = {
                "entity": entity, "entity_name": entity_name,
                "statutory_type": stat_type,
                "wage_month": wage_month,
                "contribution_month": contribution_month,
                "due_date": due_date,
            }

            existing_resp = db.from_("statutory_submissions").select("*").eq("entity", entity).eq("statutory_type", stat_type).eq("wage_month", wage_month).limit(1).execute()
            existing = (existing_resp.data or [None])[0]

            if existing:
                # Merge employees — no duplicates by employeeId
                existing_ids = {e["employeeId"] for e in (existing.get("employee_data") or [])}
                merged       = (existing.get("employee_data") or []) + [
                    e for e in enriched if e["employeeId"] not in existing_ids
                ]
                case_ids = list({*list(existing.get("case_ids") or []), case_id})
                result   = gen_fn({**sub_for_gen, "employee_data": merged}, **gen_kwargs)
                db.from_("statutory_submissions").update({
                    "case_ids":             case_ids,
                    "employee_data":        merged,
                    "total_ee_amount":      result["total_ee_amount"],
                    "total_er_amount":      result["total_er_amount"],
                    "total_amount":         result["total_amount"],
                    "submission_file":      result["file_data"],
                    "submission_file_name": result["file_name"],
                }).eq("id", existing["id"]).execute()
            else:
                result = gen_fn({**sub_for_gen, "employee_data": enriched}, **gen_kwargs)
                db.from_("statutory_submissions").insert({
                    **sub_for_gen,
                    "status":               "file_ready",
                    "case_ids":             [case_id],
                    "employee_data":        enriched,
                    "total_ee_amount":      result["total_ee_amount"],
                    "total_er_amount":      result["total_er_amount"],
                    "total_amount":         result["total_amount"],
                    "submission_file":      result["file_data"],
                    "submission_file_name": result["file_name"],
                    "created_by":           triggered_by,
                }).execute()
        except Exception:
            pass   # Non-blocking — statutory failure never blocks CSI approval


async def _generate_ref(db, case_type: str, entity: str, period: str) -> tuple[str, int]:
    resp = db.from_("payroll_cases").select("id", count="exact").eq("type", case_type).eq("entity", entity).eq("period", period).execute()
    seq = (resp.count or 0) + 1
    ref = f"{case_type}-{entity}-{period}-{str(seq).zfill(3)}"
    return ref, seq


def _sighting_rows(db, case_id: str, kase: dict | None = None) -> list[dict]:
    """consultant_documents for a case, grouped per consultant for the FE-sighting
    panel. Each group: {consultant_id, consultant_name, cost_centre, entity, docs,
    all_sighted, required_docs, missing_docs, ready_to_complete}. required_docs/
    missing_docs derive from the consultant's client profile (client_document_profiles
    by cost_centre).

    The consultant roster is seeded from the case's parsed_data.entities (the payroll
    file's consultant rows) so every consultant appears even before any supporting
    document is uploaded — this is what lets a *manually* uploaded CSI case go through
    the same FE-sighting gate as a HexaFlow-ingested one. Uploaded documents are then
    merged in by consultant id. Ingested cases carry the same id on both sides (APEX
    consultant_id), so the str-normalised key prevents double rows.

    Read-only; returns [] on any error."""
    try:
        rows = db.from_("consultant_documents").select("*").eq(
            "case_id", case_id).execute().data or []
    except Exception:
        rows = []

    grouped: dict = {}
    order: list = []  # preserve roster order, then any doc-only consultants

    def _ensure(cid, name=None, cost_centre=None, entity=None) -> dict:
        key = str(cid)
        g = grouped.get(key)
        if g is None:
            g = {"consultant_id": key, "consultant_name": name or key,
                 "cost_centre": cost_centre, "entity": entity, "docs": []}
            grouped[key] = g
            order.append(key)
        else:
            if name and (not g["consultant_name"] or g["consultant_name"] == key):
                g["consultant_name"] = name
            if cost_centre and not g.get("cost_centre"):
                g["cost_centre"] = cost_centre
            if entity and not g.get("entity"):
                g["entity"] = entity
        return g

    # Seed the roster from the payroll file's consultant rows.
    for ent in ((kase or {}).get("parsed_data") or {}).get("entities", []):
        sheet = ent.get("sheetName", "")
        for emp in ent.get("employees", []):
            cid = emp.get("employeeId") or emp.get("name") or ""
            if not cid:
                continue
            _ensure(cid, emp.get("name") or str(cid),
                    (emp.get("costCentre") or "").strip() or None, sheet)

    # Merge in uploaded documents (doc cost_centre wins — it is the authoritative copy).
    for r in rows:
        g = _ensure(r.get("consultant_id"), r.get("consultant_name"),
                    r.get("cost_centre"), r.get("entity"))
        g["docs"].append(r)
        if r.get("cost_centre"):
            g["cost_centre"] = r.get("cost_centre")

    # Resolve the active client profile per cost centre (cached — several consultants
    # often share one client, so this is one query per distinct client, not per row).
    _profile_cache: dict = {}

    def _profile_for(cost_centre):
        if cost_centre in _profile_cache:
            return _profile_cache[cost_centre]
        profile = None
        try:
            prows = db.from_("client_document_profiles").select("*").eq(
                "client_name_csi", cost_centre).execute().data or []
            active = [p for p in prows if p.get("effective_to") is None]
            profile = active[0] if active else None
        except Exception:
            profile = None
        _profile_cache[cost_centre] = profile
        return profile

    groups = [grouped[k] for k in order]
    for g in groups:
        docs = g["docs"]
        # Vacuously sighted when there are no documents yet — readiness is then
        # decided purely by missing required docs below (a roster consultant with
        # no profile requirements and no uploads has nothing to sight).
        g["all_sighted"] = all(d.get("fe_sighted") for d in docs)

        profile = _profile_for(g["cost_centre"])
        if profile is None:
            g["required_docs"] = []
            g["missing_docs"] = []
            g["ready_to_complete"] = g["all_sighted"]
            continue

        required = []
        if profile.get("work_order_required"):       required.append("WORK_ORDER")
        if profile.get("timesheet_required"):        required.append("TIMESHEET")
        if profile.get("payroll_report_required"):   required.append("APPROVED_PAYROLL_REPORT")
        if profile.get("po_required"):               required.append("PO")
        if profile.get("hiring_note_required"):      required.append("HIRING_NOTE")
        if profile.get("letter_to_hire_required"):   required.append("LETTER_TO_HIRE")
        if profile.get("wcn_required"):              required.append("WCN")
        if profile.get("approved_costing_required"): required.append("APPROVED_COSTING")

        uploaded_types = {d.get("document_type") for d in docs}
        missing = [r for r in required if r not in uploaded_types]
        g["required_docs"] = required
        g["missing_docs"] = missing
        g["ready_to_complete"] = g["all_sighted"] and not missing

    return groups


_DOC_LABELS = {"WORK_ORDER": "Work order", "TIMESHEET": "Timesheet", "APPROVED_PAYROLL_REPORT": "Payroll report",
               "PO": "PO", "HIRING_NOTE": "Hiring note", "LETTER_TO_HIRE": "Letter to hire", "WCN": "WCN",
               "APPROVED_COSTING": "Approved costing"}


def _csi_table(kase: dict, sighting_map: dict, consultant_docs: list) -> dict:
    """Every consultant in the case as one table row with the amounts finance
    checks before sighting, plus totals. Read-only; built from parsed_data,
    so it shows exactly what the check file will be generated from."""
    docs_by_id = {str(g.get("consultant_id")): g for g in (consultant_docs or [])}
    f = lambda v: float(v or 0)
    rows, totals = [], {"gross": 0.0, "net": 0.0, "ctc": 0.0, "billing": 0.0, "count": 0,
                         "sighted": 0, "missing": 0, "entities": {}}
    for ent in (kase.get("parsed_data") or {}).get("entities", []):
        sheet = ent.get("sheetName", "")
        for emp in ent.get("employees", []):
            cid = str(emp.get("employeeId") or "").strip()
            if not cid:
                continue
            g = docs_by_id.get(cid) or {}
            sr = (sighting_map or {}).get(cid)
            status = (sr or {}).get("status") or ""
            row = {
                "id": cid, "name": emp.get("name") or cid, "entity": sheet,
                "client": (emp.get("costCentre") or "").strip(),
                "clientType": emp.get("clientType") or "", "category": emp.get("category") or "",
                "gross": f(emp.get("grossSalary")), "net": f(emp.get("netSalary")),
                "ctc": f(emp.get("ctcHexa")), "billing": f(emp.get("totalBilling")),
                "bank": bool(emp.get("bankAccountNumber") or emp.get("bankAccount")),
                "docCount": len(g.get("docs") or []),
                "missingDocs": [_DOC_LABELS.get(d, d) for d in (g.get("missing_docs") or [])],
                "status": status, "by": (sr or {}).get("sighted_by") or "",
                "at": str((sr or {}).get("sighted_at") or "")[:16].replace("T", " "),
            }
            # USD-paid (PTHIT): show the salary advice's own USD figures too —
            # every amount in the case is IDR at the file's MoF rate (28 Dec 2026).
            fx = f(emp.get("fxRate"))
            if (emp.get("payCurrency") or "").upper() == "USD" and fx > 0:
                row.update(usd=True, fx=fx, usdGross=round(row["gross"] / fx, 2),
                           usdNet=round(f(emp.get("payNet")) or row["net"] / fx, 2),
                           usdCtc=round(row["ctc"] / fx, 2))
                totals["usdNet"] = round(totals.get("usdNet", 0.0) + row["usdNet"], 2)
                totals["usdCount"] = totals.get("usdCount", 0) + 1
            rows.append(row)
            for k in ("gross", "net", "ctc", "billing"):
                totals[k] += row[k]
            totals["count"] += 1
            if status == "sighted":
                totals["sighted"] += 1
            elif status == "missing":
                totals["missing"] += 1
            e = totals["entities"].setdefault(sheet or "—", {"count": 0, "net": 0.0, "ctc": 0.0})
            e["count"] += 1; e["net"] += row["net"]; e["ctc"] += row["ctc"]
    return {"rows": rows, "totals": totals}


def _excluded_consultants(db, case_id: str, kase: dict | None = None) -> list[dict]:
    """Consultants excluded from the bank file due to missing documents,
    not yet resubmitted. Returns [] on any error."""
    try:
        excl_rows = db.from_("payroll_audit_log").select("*").eq(
            "case_id", case_id).eq("event_type", "CONSULTANTS_EXCLUDED").execute().data or []
    except Exception:
        return []

    excluded_names: dict[str, str] = {}   # name → excluded_at timestamp
    for row in excl_rows:
        ts = row.get("created_at", "")
        for name in (row.get("metadata") or {}).get("excluded", []):
            if name not in excluded_names:
                excluded_names[name] = ts

    if not excluded_names:
        return []

    try:
        resub_rows = db.from_("payroll_audit_log").select("*").eq(
            "case_id", case_id).eq("event_type", "CONSULTANT_RESUBMITTED").execute().data or []
    except Exception:
        resub_rows = []

    resubmitted = {(r.get("metadata") or {}).get("consultant_name", "") for r in resub_rows}
    pending = {n: ts for n, ts in excluded_names.items() if n not in resubmitted}
    if not pending:
        return []

    try:
        docs = db.from_("consultant_documents").select(
            "consultant_id,consultant_name,cost_centre").eq(
            "case_id", case_id).execute().data or []
    except Exception:
        docs = []
    by_name: dict[str, dict] = {}
    for d in docs:
        n = d.get("consultant_name", "")
        if n and n not in by_name:
            by_name[n] = d

    flags = ((kase or {}).get("check_data") or {}).get("flags") or []
    gate_by_name: dict[str, list[str]] = {}
    for f in flags:
        if f.get("code") in DOC_GATE_CODES:
            n = f.get("employee", "")
            gate_by_name.setdefault(n, []).append(f["code"])

    result = []
    for name, ts in pending.items():
        d = by_name.get(name, {})
        result.append({
            "consultant_id":   d.get("consultant_id", ""),
            "consultant_name": name,
            "cost_centre":     d.get("cost_centre") or "",
            "missing_docs":    gate_by_name.get(name, []),
            "excluded_at":     ts,
        })
    return sorted(result, key=lambda x: x["consultant_name"])


def _document_exception_flags(db, case_id: str) -> list[dict]:
    """Per-consultant supporting-document exceptions for a case.

    Loads consultant_documents for the case once and evaluates each consultant
    in Python — the PgClient shim supports only equality filters, so the IN /
    date comparisons are done here. The consultant set is exactly the distinct
    consultant_id values on the case's documents (ingest guarantees >=1 document
    per consultant). Flags mirror the in-memory shape: {code, employee, entity,
    employeeId, ...}."""
    today = date.today().isoformat()        # ISO date strings compare lexically
    try:
        rows = db.from_("consultant_documents").select("*").eq(
            "case_id", case_id).execute().data or []
    except Exception:
        return []

    by_consultant: dict = {}
    for r in rows:
        by_consultant.setdefault(r.get("consultant_id"), []).append(r)

    flags: list[dict] = []
    for cid, docs in by_consultant.items():
        name   = docs[0].get("consultant_name") or cid
        entity = docs[0].get("entity", "")
        base   = {"employee": name, "entity": entity, "employeeId": cid}

        # ── Look up the active client profile by cost centre (client name) ──────
        cost_centre = docs[0].get("cost_centre")
        try:
            profile_rows = db.from_("client_document_profiles").select("*").eq(
                "client_name_csi", cost_centre).execute().data or []
        except Exception:
            profile_rows = []
        active = [p for p in profile_rows if p.get("effective_to") is None]
        profile = active[0] if active else None

        # ── No profile → warn and fall back to the fixed default checks ─────────
        if profile is None:
            logger.warning("No client profile found for: %s", cost_centre)
            timesheet = next((d for d in docs if d.get("document_type") == "TIMESHEET"), None)
            po        = next((d for d in docs if d.get("document_type") in ("PO", "CONTRACT")), None)
            if timesheet is None:
                flags.append({**base, "code": "MISSING_TIMESHEET"})
            active_po = next(
                (d for d in docs
                 if d.get("document_type") in ("PO", "CONTRACT")
                 and (d.get("valid_to") is None or d.get("valid_to") >= today)),
                None,
            )
            if active_po is None:
                flags.append({**base, "code": "MISSING_CONTRACT"})
            if timesheet is not None and not timesheet.get("client_signed", False):
                flags.append({**base, "code": "TIMESHEET_NOT_CLIENT_SIGNED",
                              "documentType": "TIMESHEET"})
            if po is not None and po.get("valid_to") is not None and po.get("valid_to") < today:
                flags.append({**base, "code": "PO_EXPIRED",
                              "documentType": po.get("document_type"), "validTo": po.get("valid_to")})
            if timesheet is not None and not timesheet.get("fe_sighted", False):
                flags.append({**base, "code": "SIGHTING_INCOMPLETE", "documentType": "TIMESHEET"})
            continue

        # ── Profile found → client-aware checks for the documents IT requires ───
        doc_types = {d.get("document_type") for d in docs}

        if profile.get("work_order_required") and "WORK_ORDER" not in doc_types:
            flags.append({**base, "code": "MISSING_WORK_ORDER"})

        if profile.get("timesheet_required"):
            if "TIMESHEET" not in doc_types:
                flags.append({**base, "code": "MISSING_TIMESHEET"})
            else:
                timesheet = next((d for d in docs if d.get("document_type") == "TIMESHEET"), None)
                if timesheet and not timesheet.get("client_signed"):
                    flags.append({**base, "code": "TIMESHEET_NOT_CLIENT_SIGNED",
                                  "documentType": "TIMESHEET"})

        if profile.get("payroll_report_required") and "APPROVED_PAYROLL_REPORT" not in doc_types:
            flags.append({**base, "code": "MISSING_PAYROLL_REPORT"})

        if profile.get("po_required"):
            po = next((d for d in docs if d.get("document_type") == "PO"), None)
            if po is None:
                flags.append({**base, "code": "MISSING_PO"})
            elif po.get("valid_to") and po.get("valid_to") < date.today().isoformat():
                flags.append({**base, "code": "PO_EXPIRED",
                              "documentType": "PO", "validTo": po.get("valid_to")})

        if profile.get("hiring_note_required") and "HIRING_NOTE" not in doc_types:
            flags.append({**base, "code": "MISSING_HIRING_NOTE"})

        if profile.get("letter_to_hire_required") and "LETTER_TO_HIRE" not in doc_types:
            flags.append({**base, "code": "MISSING_LETTER_TO_HIRE"})

        if profile.get("wcn_required") and "WCN" not in doc_types:
            flags.append({**base, "code": "MISSING_WCN"})

        if profile.get("approved_costing_required") and "APPROVED_COSTING" not in doc_types:
            flags.append({**base, "code": "MISSING_APPROVED_COSTING"})

        # SIGHTING_INCOMPLETE — any required document present but not FE-sighted.
        required_types = set()
        if profile.get("timesheet_required"):
            required_types.add("TIMESHEET")
        if profile.get("work_order_required"):
            required_types.add("WORK_ORDER")
        if profile.get("payroll_report_required"):
            required_types.add("APPROVED_PAYROLL_REPORT")
        for d in docs:
            if d.get("document_type") in required_types and not d.get("fe_sighted"):
                flags.append({**base, "code": "SIGHTING_INCOMPLETE",
                              "documentType": d.get("document_type")})
                break  # one flag per consultant is enough

    return flags


# Statutory breakdown shown on the check summary -- country-specific labels
# and source fields (see the matching per-country employee dict shape in
# app.services.parser). MY keeps its exact original 5 fields/labels. NP uses
# SSF (employer-side contribution)/CIT/SST/TDS, extracted as-is from the file
# by _parse_employee_np since Nepal's statutory calc isn't confirmed yet.
# Any other/unconfigured country gets an empty breakdown rather than a
# guessed one (see app.services.statutory's own "fail loud" convention).
_STAT_FIELDS: dict = {
    "MY": {"epf": "epfEmployer", "eis": "eisEmployer", "socso": "socsoEmployer", "hrdf": "hrdf", "mtd": "mtd"},
    "NP": {"ssf": "ssfContribution", "cit": "cit", "sst": "sst", "tds": "tds"},
    # PTHIT: read as-is from the pay file (_parse_employee_id), in IDR.
    "ID": {"pph21": "pph21", "bpjs_tk_employee": "bpjsTkEmployee", "bpjs_tk_employer": "bpjsTkEmployer",
           "bpjs_kes_employee": "bpjsKesEmployee", "bpjs_kes_employer": "bpjsKesEmployer"},
    # APEX-ingested only (see ingest._STAT_ALIASES for the payload names).
    "PH": {"sss": "socsoEmployer", "philhealth": "healthEmployer", "pagibig": "epfEmployer", "wht": "mtd"},
    "SG": {"cpf": "epfEmployer", "sdl": "hrdf", "shg": "shg"},
    "MM": {"ssb": "socsoEmployer", "pit": "mtd"},
}


def _build_check_data(entities: list[dict], airtable_list: list | None = None,
                      case_id: str | None = None, db=None, currency: str = "MYR",
                      country: str = "MY") -> dict:
    flags = []
    consultants = gross = ctc = net = 0
    total_billing = total_mgmt_fee = total_ctc_client = 0.0
    fees_derived = 0
    stat_fields = _STAT_FIELDS.get(country, {})
    stat = {k: 0.0 for k in stat_fields}
    cats = {"Local": 0, "Foreign": 0, "Contractor": 0}
    seen_ids: set = set()

    for ent in entities:
        consultants += len(ent.get("employees", []))

        if ent.get("missingColumns"):
            flags.append({"code": "MISSING_COLUMNS", "entity": ent["sheetName"],
                          "columns": ent["missingColumns"]})

        for emp in ent.get("employees", []):
            name   = emp.get("name") or emp.get("employeeId", "")
            emp_id = emp.get("employeeId", "")
            entity = ent["sheetName"]

            g   = float(emp.get("grossSalary", 0) or 0)
            n   = float(emp.get("netSalary", 0) or 0)
            c   = float(emp.get("ctcHexa", 0) or 0)
            epf = float(emp.get("epfEmployer", 0) or 0)
            eis = float(emp.get("eisEmployer", 0) or 0)
            soc = float(emp.get("socsoEmployer", 0) or 0)
            hrd = float(emp.get("hrdf", 0) or 0)
            mtd = float(emp.get("mtd", 0) or 0)
            clm = float(emp.get("claim", 0) or 0)
            ctc_client = float(emp.get("ctcClient", 0) or 0)
            # File's own CTC Hexa (pre-recompute). The margin check must compare
            # CTC Client against this — NOT the rate-table-recomputed ctcHexa
            # (``c``), which uses a different cost basis and produces spurious
            # "client < cost" flags. Falls back to ``c`` if the file omitted it.
            ctc_hexa_file = float(emp.get("ctcHexaFile") or 0) or c
            cc  = (emp.get("costCentre") or "").strip()
            cats[emp.get("category", "Local")] = cats.get(emp.get("category", "Local"), 0) + 1
            gross += g; ctc += c; net += n
            for stat_key, src_field in stat_fields.items():
                stat[stat_key] += float(emp.get(src_field, 0) or 0)
            billing = float(emp.get("totalBilling", 0) or 0)
            fee = float(emp.get("mgmtFee", 0) or 0)
            # HexaFlow's feed sends billing and CTC Client but no management
            # fee, which showed a 0.0% margin on a positive GP. With no
            # fee given, the fee is Billing − CTC Client: the same figure APEX
            # shows as GP (Praphulla, 2026-12-30).
            if fee <= 0 and billing > 0 and 0 < ctc_client < billing:
                fee = billing - ctc_client
                fees_derived += 1
            total_billing  += billing
            total_mgmt_fee += fee
            total_ctc_client += ctc_client

            # ── Duplicate employee ID ─────────────────────────────────────────
            if emp_id:
                if emp_id in seen_ids:
                    flags.append({"code": "DUPLICATE_EMPLOYEE", "employee": name,
                                  "entity": entity, "employeeId": emp_id})
                seen_ids.add(emp_id)

            # ── Inconsistent Employee ID (resolves to a DIFFERENT consultant) ──
            # The CSI Employee ID points at a different-named person in the
            # consultant DB — the failure mode that paid one consultant's salary
            # into another's account. Flag it here, at check time, so it is
            # corrected long before the bank file is built.
            # MY only -- Airtable is Malaysia's consultant DB; matching a Nepal
            # (or any non-MY) employee's ID against it is meaningless, not a
            # real conflict.
            if country == "MY" and airtable_list:
                conflict = id_conflict(emp, airtable_list)
                if conflict is not None:
                    resolved_id = conflict.get("employeeNumber") or conflict.get("employeeId", "")
                    flags.append({"code": "ID_MISMATCH", "employee": name, "entity": entity,
                                  "employeeId": emp_id,
                                  "resolvedName": conflict.get("name", ""),
                                  "resolvedEmployeeId": resolved_id,
                                  "reason": f"Employee ID {emp_id} belongs to "
                                            f"{conflict.get('name', '')} ({resolved_id}) in the "
                                            f"consultant database — verify the correct Employee ID"})

            # ── Negative values ───────────────────────────────────────────────
            # Gross/Net checked for every country; statutory fields checked
            # per-country against that country's own extracted figures.
            neg_check_fields = [("Gross", g), ("Net", n)]
            if country == "MY":
                neg_check_fields += [("EPF Employer", epf), ("EIS Employer", eis),
                                      ("SOCSO Employer", soc), ("HRDF", hrd), ("MTD", mtd)]
            elif country == "ID":
                neg_check_fields += [(lbl, float(emp.get(f, 0) or 0)) for lbl, f in (
                    ("PPh 21", "pph21"), ("Employee BPJS TK", "bpjsTkEmployee"),
                    ("Employee BPJS Kesehatan", "bpjsKesEmployee"), ("Employer BPJS TK", "bpjsTkEmployer"),
                    ("Employer BPJS Kesehatan", "bpjsKesEmployer"))]
            elif country == "NP":
                neg_check_fields += [
                    ("SSF Contribution", float(emp.get("ssfContribution", 0) or 0)),
                    ("CIT", float(emp.get("cit", 0) or 0)),
                    ("SST", float(emp.get("sst", 0) or 0)),
                    ("TDS", float(emp.get("tds", 0) or 0)),
                ]
            for field, val in neg_check_fields:
                if val < 0:
                    flags.append({"code": "NEGATIVE_VALUE", "employee": name,
                                  "entity": entity, "field": field, "diff": _round2(val)})

            # ── HNPL: the row must book as a balanced accrual ─────────────────
            # Caught here rather than after payment, when the accrual would
            # refuse the whole case (e.g. Total Deduction ≠ the deductions listed).
            if country == "NP":
                _lines, problem = np_journal_lines(emp, internal=False)
                if problem:
                    flags.append({"code": "CANNOT_ACCRUE", "employee": name,
                                  "entity": entity, "reason": problem})

            # ── PTHIT: accrual-ready row, carried negatives, bank details ─────
            if country == "ID":
                _lines, carried, problem = id_person_lines(emp)
                if problem:
                    flags.append({"code": "CANNOT_ACCRUE", "employee": name,
                                  "entity": entity, "reason": problem})
                elif carried:
                    flags.append({"code": "NET_CARRIED_FORWARD", "employee": name, "entity": entity,
                                  "diff": carried,
                                  "reason": "Net is negative — booked to Other Receivable "
                                            "(refundable from the resource), CR Consultant Salaries"})
                if emp.get("bankProblem") and float(emp.get("netSalary") or 0) > 0:
                    # No account → not paid; an account that reads oddly is
                    # still listed for payment, with the reason beside it.
                    flags.append({"code": "BANK_DETAILS_CHECK" if emp.get("bankAccountNumber") else "MISSING_BANK_ACCOUNT",
                                  "employee": name, "entity": entity,
                                  "employeeId": emp_id, "reason": emp["bankProblem"]})
                if ID_REVENUE_ACCRUAL_ON and id_billing_required(emp) and float(emp.get("totalBilling") or 0) <= 0:
                    flags.append({"code": "MISSING_BILLING", "employee": name, "entity": entity,
                                  "employeeId": emp_id,
                                  "reason": "No Total Billing — this client's revenue is accrued from billing, "
                                            "so the revenue accrual will stop until it is added"})
                if not emp.get("bankProblem") and float(emp.get("netSalary") or 0) > 0:
                    from app.services.bank_files import fix_mandiri_account
                    _acct, note = fix_mandiri_account(emp.get("bankName") or "", emp.get("bankAccountNumber") or "")
                    if note:
                        flags.append({"code": "BANK_ACCOUNT_CORRECTED", "employee": name, "entity": entity,
                                      "employeeId": emp_id, "reason": note})

            # ── Zero gross ────────────────────────────────────────────────────
            if g == 0:
                flags.append({"code": "ZERO_GROSS", "employee": name, "entity": entity})

            # ── Net exceeds gross ─────────────────────────────────────────────
            # PTHIT pays non-taxable additions (e.g. a refunded penalty) on top
            # of Gross Income; a negative row it zeroes is NET_CARRIED_FORWARD.
            limit = g + (float(emp.get("nonTaxableAddition") or 0) if country == "ID" else 0)
            if n > limit + 0.01 and not (country == "ID" and n == 0):
                flags.append({"code": "NET_EXCEEDS_GROSS", "employee": name,
                               "entity": entity,
                               "diff": _round2(n - g)})

            # ── Zero net salary ───────────────────────────────────────────────
            if n == 0 and g > 0:
                flags.append({"code": "ZERO_NET", "employee": name, "entity": entity})

            # ── CTC Hexa variance (Gross + employer statutory + Claims ≠ CTC) ─
            # MY only -- Nepal's ctcHexa is simply Gross Income (which already
            # holds the employer SSF; see _parse_employee_np), so there is no
            # separate formula to variance-check it against.
            if country == "MY" and g > 0:
                expected_ctc = g + epf + eis + soc + hrd + clm
                if abs(c - expected_ctc) > 0.01:
                    flags.append({"code": "CTC_VARIANCE", "employee": name,
                                  "entity": entity,
                                  "expected": _round2(expected_ctc),
                                  "actual": c, "diff": _round2(abs(c - expected_ctc))})

            # ── EPF employer rate sanity check (MY only) ──────────────────────
            # Foreign workers (2%) and 60+ locals (6–6.5%) legitimately fall
            # below the under-60 local band, so only check the standard case.
            if country == "MY" and emp.get("category") not in (None, "Contractor") and g > 0 and epf > 0 and emp.get("epfBasis", "local_under_60") == "local_under_60":
                rate = epf / g
                if rate < 0.10 or rate > 0.145:
                    flags.append({"code": "EPF_RATE_VARIANCE", "employee": name,
                                  "entity": entity,
                                  "rate_pct": _round2(rate * 100),
                                  "diff": _round2(epf)})

            # ── SOCSO ceiling (RM 104.15 / month employer, RM6,000 wage, MY only) ─
            if country == "MY" and emp.get("category") not in (None, "Contractor") and soc > 104.15 + 0.01:
                flags.append({"code": "SOCSO_CEILING", "employee": name,
                               "entity": entity, "diff": _round2(soc - 104.15)})

            # ── EIS ceiling (RM 11.90 / month employer, RM6,000 wage, MY only) ────
            if country == "MY" and emp.get("category") not in (None, "Contractor") and eis > 11.90 + 0.01:
                flags.append({"code": "EIS_CEILING", "employee": name,
                               "entity": entity, "diff": _round2(eis - 11.90)})

            # ── MTD = 0 for high earner (Gross > RM 5,000, MY only) ───────────
            # Contractors legitimately have MTD = 0, so exclude them.
            if country == "MY" and emp.get("category") not in (None, "Contractor") and mtd == 0 and g > 5000:
                flags.append({"code": "MTD_ZERO_HIGH_EARNER", "employee": name,
                               "entity": entity, "gross": _round2(g)})

            # ── Missing cost centre / client ──────────────────────────────────
            if not cc:
                flags.append({"code": "MISSING_COST_CENTRE", "employee": name,
                               "entity": entity})

            # ── CTC Client < CTC Hexa (billing less than cost) ───────────────
            # Compare against the file's CTC Hexa so both sides share the same
            # costing basis (the recomputed ctcHexa would over-flag).
            if ctc_client > 0 and ctc_client < ctc_hexa_file - 0.01:
                flags.append({"code": "CTC_CLIENT_LESS_THAN_HEXA", "employee": name,
                               "entity": entity,
                               "ctcHexa": _round2(ctc_hexa_file), "ctcClient": _round2(ctc_client),
                               "diff": _round2(ctc_hexa_file - ctc_client)})

            # ── Claims > Gross ────────────────────────────────────────────────
            if clm > 0 and clm > g:
                flags.append({"code": "HIGH_CLAIM", "employee": name,
                               "entity": entity,
                               "claim": _round2(clm), "gross": _round2(g)})

            # ── Missing bank account: not in Airtable DB or account blank ──────
            # MY only -- Airtable is Malaysia's consultant DB. Nepal has no
            # equivalent lookup wired up yet (nepal_employee_master has no
            # reliable key to match a CSI-parsed employee against yet --
            # employee_ledger_code is still NULL for everyone), so this check
            # is skipped rather than false-flagging every Nepal consultant or
            # guessing a fuzzy name match on a payment-critical field.
            if country == "MY" and airtable_list is not None:
                matched = match_consultant(emp, airtable_list)
                if matched is None:
                    flags.append({"code": "MISSING_BANK_ACCOUNT", "employee": name,
                                  "entity": entity, "employeeId": emp_id,
                                  "reason": "Consultant not found in database"})
                elif not (matched.get("accountNo") or "").strip():
                    flags.append({"code": "MISSING_BANK_ACCOUNT", "employee": name,
                                  "entity": entity, "employeeId": emp_id,
                                  "reason": "Bank account number not on file"})

    # ── Per-consultant supporting-document exceptions (APEX-ingested cases) ───
    # Sourced from consultant_documents, NOT the Excel `entities` (which are
    # empty for ingested cases). Gated on case_id + db so the pre-insert upload
    # path — where no case row exists yet — simply skips these checks.
    if case_id and db is not None:
        flags.extend(_document_exception_flags(db, case_id))

    # Revenue / profitability (Total Revenue = Total Billing). Uses CTC Client
    # (the file's own "CTC Client" column, i.e. what the client is actually
    # billed as cost) as the cost basis, NOT the recomputed CTC Hexa (`ctc`) —
    # GP/margin measure Hexa's take against what the client is charged, not
    # against Hexa's internal statutory-recomputed cost:
    #   GP        = Total Billing − CTC Client
    #   GP Margin = Total Mgmt Fee / Total Billing
    #   Mark Up   = Total Mgmt Fee / CTC Client
    gp          = _round2(total_billing - total_ctc_client) if total_billing > 0 else None
    gp_margin   = _round2((total_mgmt_fee / total_billing) * 100) if total_billing > 0 else None
    markup      = _round2((total_mgmt_fee / total_ctc_client) * 100) if total_ctc_client > 0 else None
    return {
        "currency":          currency,
        "consultantCount":   consultants, "entityCount": len(entities),
        "localCount":        cats.get("Local", 0),
        "foreignCount":      cats.get("Foreign", 0),
        "contractorCount":   cats.get("Contractor", 0),
        "grossPayrollTotal": _round2(gross), "ctcTotal": _round2(ctc), "netSalaryTotal": _round2(net),
        "totalRevenue":      _round2(total_billing) if total_billing > 0 else None,
        "totalBilling":      _round2(total_billing) if total_billing > 0 else None,
        "totalMgmtFee":      _round2(total_mgmt_fee) if total_mgmt_fee > 0 else None,
        "mgmtFeeDerivedCount": fees_derived,
        "totalCtcClient":    _round2(total_ctc_client) if total_ctc_client > 0 else None,
        "totalGP":           gp,
        "gpMarginPct":       gp_margin,
        "markupPct":         markup,
        "statutory": {k: _round2(v) for k, v in stat.items()},
        "flagCount": len(flags), "flags": flags,
        "generatedAt": _now(), "generatedBy": "Hexa Check Engine v1.0",
    }


# ─── Journal date from period cycle ─────────────────────────────────────────

def _parse_period(period_str: str) -> tuple[int, int, str]:
    """Parse a payroll_cases.period value into (year, month, cycle).

    Two formats are in use, from two different upload paths:
      - Manual upload (Step 1 form, period_ym + period_cycle):  '202506-25th',
        '202506-EOM', '202506-7th', '202506-15th'.
      - HexaFlow / APEX auto-ingest (period_month, validated as YYYY-MM):
        '2026-06' — carries no cycle, always treated as EOM.

    Raises ValueError on anything else, rather than silently falling back to
    today's date — a wrong period must fail loudly, since a silent fallback
    previously caused accruals to post on today's date instead of the actual
    payroll period (e.g. a HexaFlow '2026-06' case posted on 2026-07-31)."""
    s = (period_str or "").strip()
    m = _re.match(r"^(\d{4})-(\d{2})$", s)          # HexaFlow: YYYY-MM, no cycle
    if m:
        return int(m.group(1)), int(m.group(2)), "EOM"
    m = _re.match(r"^(\d{4})(\d{2})-(25th|EOM|7th|15th)$", s)   # manual upload
    if m:
        return int(m.group(1)), int(m.group(2)), m.group(3)
    raise ValueError(f"Unrecognised period format: {period_str!r}")


def _accrual_date(kase: dict) -> str:
    """Journal date for BOTH the cost and the revenue accrual of a case: the
    25th payout books on the 25th of the period month; EOM, 7th and 15th book
    on the period month's last day (7th/15th are paid the following month but
    belong to the period). APEX cases carry the cycle in cycle_code, since
    their period is plain YYYY-MM."""
    yr, mo, _cycle = _parse_period(kase.get("period", ""))
    if _payout_cycle(kase) == "25TH":
        return f"{yr:04d}-{mo:02d}-25"
    return f"{yr:04d}-{mo:02d}-{calendar.monthrange(yr, mo)[1]:02d}"


def _compute_journal_date(period_str: str) -> str:
    """
    period_str: e.g. '202506-25th' | '202506-EOM' | '202506-7th' | '202506-15th'
    (manual upload) or '2026-06' (HexaFlow auto-ingest). Returns ISO date
    string for Zoho — the journal date always lands on the period month
    (wages belong to that month even when paid on the 7th/15th of the next).
    """
    yr, mo, cycle = _parse_period(period_str)
    if cycle == "25th":
        return f"{yr:04d}-{mo:02d}-25"
    last = calendar.monthrange(yr, mo)[1]
    return f"{yr:04d}-{mo:02d}-{last:02d}"


def _id_accrual_date(kase: dict, month_end: bool) -> str:
    """PTHIT: the case's accrual date, except that Link Net, Applications
    (Amdocs) and Huawei IC journals of a 25th payout go on the month's last
    day (id_accounting.month_end_accrual)."""
    date = _accrual_date(kase)
    if month_end and date.endswith("-25"):
        yr, mo = int(date[:4]), int(date[5:7])
        return f"{yr:04d}-{mo:02d}-{calendar.monthrange(yr, mo)[1]:02d}"
    return date


def _period_mmm_yy(period_str: str) -> str:
    try:
        yr, mo, _cycle = _parse_period(period_str)
        return datetime(yr, mo, 1).strftime("%b'%y")   # e.g. Jun'26
    except ValueError:
        return period_str


# ─── CSI account maps (per Zoho org) ─────────────────────────────────────────
# Posting rules follow "APEX Required Accounting Entries vr.1" — see
# docs/apex-accounting-entries.md. Account IDs are hardcoded because the Zoho
# chartofaccounts list endpoint silently omits most sub-accounts (2.6.x.x).
#
#   Salary components (basic incl. claims, bonus, ca_dedn):
#       DR APC-/CC- expense            CR Consultant Salary Payable
#   Statutory components (epf, socso_eis incl. Lindung L24, hrdf, mtd):
#       DR APC-/CC- statutory expense  CR Statutory Liabilities - <same scheme>
#   Payment (net salary):  DR Consultant Salary Payable  CR bank
#   Remittance (statutory.py):  DR Statutory Liabilities - <scheme>  CR bank

# Components whose accrual credit goes to a Statutory Liabilities account
# rather than the salary payable. Keys match the "statutory" map below.
_STATUTORY_COMPONENTS = ("epf", "health", "socso_eis", "hrdf", "shg", "mtd",
                         "hmo")   # HMO is not statutory, but credits its own payable (HMO Payable)

# statutory_submissions.statutory_type → component key
_STATUTORY_TYPE_COMPONENT = {
    "EPF": "epf", "SOCSO_EIS": "socso_eis", "HRDF": "hrdf", "MTD": "mtd",
    # PH / SG / MM (statutory_files.SCHEDULES)
    "PAGIBIG": "epf", "PHILHEALTH": "health", "SSS": "socso_eis", "WHT": "mtd",
    "CPF": "epf", "SDL": "hrdf", "SHG": "shg",
    "SSB": "socso_eis", "PIT": "mtd",
    # ID (PTHIT) — remitted by statutory._post_zoho_id, EE and ER accounts apart
    "PPH21": "mtd", "BPJS_TK": "socso_eis", "BPJS_KES": "health",
}

# Statutory component → APEX scheme heads (2.6.x.10.y / Statutory Liabilities):
#   epf       10.1  EPF, SSF, CPF, Pag-IBIG/HDMF
#   health    10.2  BPJS Kesehatan, PhilHealth
#   socso_eis 10.3  BPJS TK, SSC, SSS, SOCSO, EIS
#   hrdf      10.4  HRDF, SDL
#   shg       10.5  CDAC, SINDA, MBMF, FWL
#   mtd       10.7  TDS, PCB/MTD, PIT

_CSI_ACCOUNTS: dict = {
    # HSSB — Hexamatics Servcomm Sdn Bhd
    "762447369": {
        "apc": {
            "basic":     "2877958000012773826",  # 2.6.1.1     APC - Consultant Salaries and Benefits
            "bonus":     "2877958000012773834",  # 2.6.1.3     APC - Bonus, Commission, Incentive…
            "ca_dedn":   "2877958000012773846",  # 2.6.1.6     APC - Cash Advance Deduction
            "epf":       "2877958000012773866",  # 2.6.1.10.1  APC - EPF, SSF, CPF, Pag-IBIG/HDMF
            "socso_eis": "2877958000012773874",  # 2.6.1.10.3  APC - BPJS TK, SSC, SSS, SOCSO, EIS
            "hrdf":      "2877958000012773878",  # 2.6.1.10.4  APC - HRDF, SDL
            "mtd":       "2877958000012773890",  # 2.6.1.10.7  APC - TDS, PCB/MTD, PIT
        },
        "cc": {
            "basic":     "2877958000012773902",  # 2.6.2.1     CC - Consultant Salaries and Benefits
            "bonus":     "2877958000012773910",  # 2.6.2.3     CC - Bonus, Commission, Incentive…
            "ca_dedn":   "2877958000012773922",  # 2.6.2.6     CC - Cash Advance Deduction
            "epf":       "2877958000012773942",  # 2.6.2.10.1  CC - EPF, SSF, CPF, Pag-IBIG/HDMF
            "socso_eis": "2877958000012773950",  # 2.6.2.10.3  CC - BPJS TK, SSC, SSS, SOCSO, EIS
            "hrdf":      "2877958000012773954",  # 2.6.2.10.4  CC - HRDF, SDL
            "mtd":       "2877958000012773966",  # 2.6.2.10.7  CC - TDS, PCB/MTD, PIT
        },
        "statutory": {
            "epf":       "2877958000015466002",  # Statutory Liabilities - EPF, SSF, CPF, Pag-IBIG/HDMF
            "socso_eis": "2877958000015466007",  # Statutory Liabilities - BPJS TK, SSC, SSS, SOCSO, EIS
            "hrdf":      "2877958000015466012",  # Statutory Liabilities - HRDF, SDL
            "mtd":       "2877958000015466017",  # Statutory Liabilities - TDS, PCB/MTD, PIT
        },
        "payable": "2877958000005041061",  # HSSB-041  Consultant Salary Payable
        "bank":    "2877958000000096397",  # HSSB-003  Cash at Bank - MBB_MYR
    },
    # HCSSB — Hexa Consulting Services Sdn Bhd
    "897668064": {
        "apc": {
            "basic":     "7046319000000462243",
            "bonus":     "7046319000000462251",
            "ca_dedn":   "7046319000000462263",
            "epf":       "7046319000000462283",
            "socso_eis": "7046319000000462291",
            "hrdf":      "7046319000000462295",
            "mtd":       "7046319000000462307",
        },
        "cc": {
            "basic":     "7046319000000462319",
            "bonus":     "7046319000000462327",
            "ca_dedn":   "7046319000000462339",
            "epf":       "7046319000000462359",
            "socso_eis": "7046319000000462367",
            "hrdf":      "7046319000000462371",
            "mtd":       "7046319000000462383",
        },
        "statutory": {
            "epf":       "7046319000000756006",
            "socso_eis": "7046319000000756011",
            "hrdf":      "7046319000000756016",
            "mtd":       "7046319000000756021",
        },
        "payable": "7046319000000756002",  # Consultant Salary Payable
        "bank":    "7046319000000123108",  # Cash at Bank - MBB_MYR (564128827049)
    },
    # HEDU — Karya Indah Sdn. Bhd. (KISB)
    "761483650": {
        "apc": {
            "basic":     "2866569000003947030",
            "bonus":     "2866569000003947035",
            "ca_dedn":   "2866569000003947040",
            "epf":       "2866569000003947050",
            "socso_eis": "2866569000003947055",
            "hrdf":      "2866569000003947060",
            "mtd":       "2866569000003947065",
        },
        "cc": {
            "basic":     "2866569000003947070",
            "bonus":     "2866569000003947075",
            "ca_dedn":   "2866569000003947080",
            "epf":       "2866569000003947090",
            "socso_eis": "2866569000003947095",
            "hrdf":      "2866569000003947100",
            "mtd":       "2866569000003947105",
        },
        "statutory": {
            "epf":       "2866569000003947010",
            "socso_eis": "2866569000003947015",
            "hrdf":      "2866569000003947020",
            "mtd":       "2866569000003947025",
        },
        "payable": "2866569000003947002",  # Consultant Salary Payable
        "bank":    "2866569000000291110",  # Bank_MBB
    },
    # DATACRATS — Datacrats Sdn Bhd
    "853265884": {
        "apc": {
            "basic":     "5216911000000400044",
            "bonus":     "5216911000000400049",
            "ca_dedn":   "5216911000000400054",
            "epf":       "5216911000000400064",
            "socso_eis": "5216911000000400069",
            "hrdf":      "5216911000000400074",
            "mtd":       "5216911000000400079",
        },
        "cc": {
            "basic":     "5216911000000400084",
            "bonus":     "5216911000000400089",
            "ca_dedn":   "5216911000000400094",
            "epf":       "5216911000000400104",
            "socso_eis": "5216911000000400109",
            "hrdf":      "5216911000000400114",
            "mtd":       "5216911000000400119",
        },
        "statutory": {
            "epf":       "5216911000000400010",
            "socso_eis": "5216911000000400015",
            "hrdf":      "5216911000000400020",
            "mtd":       "5216911000000400025",
        },
        "payable": "5216911000000400002",  # Consultant Salary Payable
        "bank":    "5216911000000091003",  # Cash at Bank - MBB
    },
    # Philippines / Singapore / Myanmar (APEX push from 2026-10-02). Each maps
    # only the statutory schemes that exist in its country, so an unexpected
    # one (e.g. SDL on a PH run) stops the accrual instead of mis-posting.
    # Liabilities reuse the payables finance already books PH/MM payroll to.
    # HCI — Hexamatics Consulting Inc. (PHP)
    "768663054": {
        "apc": {
            "basic":     "2981447000004015630",  # 2.6.1.1     APC - Consultant Salaries and Benefits
            "bonus":     "2981447000004015638",  # 2.6.1.3     APC - Bonus, Commission, Incentive…
            "ca_dedn":   "2981447000004015650",  # 2.6.1.6     APC - Cash Advance Deduction
            "epf":       "2981447000004015670",  # 2.6.1.10.1  APC - EPF, SSF, CPF, Pag-IBIG/HDMF
            "health":    "2981447000004015674",  # 2.6.1.10.2  APC - BPJS Kesehatan, PhilHealth
            "socso_eis": "2981447000004015678",  # 2.6.1.10.3  APC - BPJS TK, SSC, SSS, SOCSO, EIS
            "mtd":       "2981447000004015694",  # 2.6.1.10.7  APC - TDS, PCB/MTD, PIT
            # HexaFlow THIRTEENTH_MONTH / LEAVE_ACCRUAL / HMO (Praphulla, 2026-12-30)
            "aws":       "2981447000002634720",  # 13th Month Salary (no APC/CC split)
            "leave":     "2981447000004015658",  # 2.6.1.8     APC - Leave Encashment
            "hmo":       "2981447000004015698",  # 2.6.1.11    Insurance Expense - Consultant - APC
        },
        "cc": {
            "basic":     "2981447000004015706",  # 2.6.2.1     CC - Consultant Salaries and Benefits
            "bonus":     "2981447000004015714",  # 2.6.2.3     CC - Bonus, Commission, Incentive…
            "ca_dedn":   "2981447000004015726",  # 2.6.2.6     CC - Cash Advance Deduction
            "epf":       "2981447000004015746",  # 2.6.2.10.1  CC - EPF, SSF, CPF, Pag-IBIG/HDMF
            "health":    "2981447000004015750",  # 2.6.2.10.2  CC - BPJS Kesehatan, PhilHealth
            "socso_eis": "2981447000004015754",  # 2.6.2.10.3  CC - BPJS TK, SSC, SSS, SOCSO, EIS
            "mtd":       "2981447000004015770",  # 2.6.2.10.7  CC - TDS, PCB/MTD, PIT
            "aws":       "2981447000002634720",  # 13th Month Salary (no APC/CC split)
            "leave":     "2981447000004015734",  # 2.6.2.8     CC - Leave Encashment
            "hmo":       "2981447000004015774",  # 2.6.2.11    Insurance Expense - Consultant - CC
        },
        "statutory": {
            "epf":       "2981447000001597033",  # HDMF Payable (Pag-IBIG)
            "health":    "2981447000001597021",  # PHIC Payable (PhilHealth)
            "socso_eis": "2981447000001597027",  # SSS Payable
            "mtd":       "2981447000001597039",  # PIT Payable (withholding tax on compensation)
            "hmo":       "2981447000001748185",  # HMO Payable (Other payables)
        },
        "payable": "2981447000002302007",  # Accrued Consultant Salary
        "bank":    "2981447000001539001",  # Cash at Bank - MayBank (PHP; RCMS debit a/c 00885004416)
    },
    # HSPL — Hexamatics Singapore Pte. Ltd (SGD)
    "753289306": {
        "apc": {
            "basic":     "2725179000005306659",  # 2.6.1.1
            "bonus":     "2725179000005306667",  # 2.6.1.3
            "ca_dedn":   "2725179000005306679",  # 2.6.1.6
            "epf":       "2725179000005306699",  # 2.6.1.10.1  APC - EPF, SSF, CPF, Pag-IBIG/HDMF
            "hrdf":      "2725179000005306711",  # 2.6.1.10.4  APC - HRDF, SDL
            "shg":       "2725179000005306715",  # 2.6.1.10.5  APC - CDAC, SINDA, MBMF, FWL
            "mtd":       "2725179000005306723",  # 2.6.1.10.7  APC - TDS, PCB/MTD, PIT
        },
        "cc": {
            "basic":     "2725179000005306735",  # 2.6.2.1
            "bonus":     "2725179000005306743",  # 2.6.2.3
            "ca_dedn":   "2725179000005306755",  # 2.6.2.6
            "epf":       "2725179000005306775",  # 2.6.2.10.1  CC - EPF, SSF, CPF, Pag-IBIG/HDMF
            "hrdf":      "2725179000005306787",  # 2.6.2.10.4  CC - HRDF, SDL
            "shg":       "2725179000005306791",  # 2.6.2.10.5  CC - CDAC, SINDA, MBMF, FWL
            "mtd":       "2725179000005306799",  # 2.6.2.10.7  CC - TDS, PCB/MTD, PIT
            # CC - Consultant 13th Month Salary, created by Finance 2026-12-21
            # (they gave its code as 2.6.2.1, which is Consultant Salaries and
            # Benefits above — ID still to confirm). Unset: an HSPL accrual with
            # AWS refuses rather than drop the 13th month. No APC version:
            # Finance says no APC consultant has a 13th month.
            "aws":       None,
        },
        "statutory": {   # created 2026-10-02 under "Statutory Liabilities"
            "epf":       "2725179000005894002",  # Statutory Liabilities - EPF, SSF, CPF, Pag-IBIG/HDMF
            "hrdf":      "2725179000005895002",  # Statutory Liabilities - HRDF, SDL
            "shg":       "2725179000005896002",  # Statutory Liabilities - CDAC, SINDA, MBMF, FWL
            "mtd":       "2725179000005897002",  # Statutory Liabilities - TDS, PCB/MTD, PIT
        },
        "payable": "2725179000003330011",  # Accrued Consultant Salary
        "bank":    "2725179000000083058",  # HSPL-AC015  Cash at Bank - SC SGD
    },
    # HMCL — Hexamatics Myanmar Company Ltd (MMK)
    "768663052": {
        "apc": {
            "basic":     "2981047000002801633",  # 2.6.1.1
            "bonus":     "2981047000002801641",  # 2.6.1.3
            "ca_dedn":   "2981047000002801653",  # 2.6.1.6
            "socso_eis": "2981047000002801681",  # 2.6.1.10.3  APC - BPJS TK, SSC, SSS, SOCSO, EIS
            "mtd":       "2981047000002801697",  # 2.6.1.10.7  APC - TDS, PCB/MTD, PIT
        },
        "cc": {
            "basic":     "2981047000002801709",  # 2.6.2.1
            "bonus":     "2981047000002801717",  # 2.6.2.3
            "ca_dedn":   "2981047000002801729",  # 2.6.2.6
            "socso_eis": "2981047000002801757",  # 2.6.2.10.3  CC - BPJS TK, SSC, SSS, SOCSO, EIS
            "mtd":       "2981047000002801773",  # 2.6.2.10.7  CC - TDS, PCB/MTD, PIT
        },
        "statutory": {
            "socso_eis": "2981047000000173189",  # HMCL-021  SSC Payable (Social Security Board)
            "mtd":       "2981047000003233002",  # Statutory Liabilities - TDS, PCB/MTD, PIT (created 2026-10-02)
        },
        "payable": "2981047000001594001",  # Accrued Consultant Salary
        "bank":    "2981047000000158001",  # Cash at Bank_CB Bank_MMK
    },
}


def _csi_components(emp: dict) -> list:
    """Per-consultant accrual split. Claims sit inside 'basic' (Consultant
    Salaries & Benefits) — APEX rectification #1, no separate claims head.
    E-SOCSO Lindung (L24) is added to socso_eis — rectification #2."""
    return [
        ("basic",     _round2((emp.get("netSalary") or 0) - (emp.get("bonus") or 0))),
        ("bonus",     _round2(emp.get("bonus", 0))),
        ("ca_dedn",   _round2(emp.get("caDedn", 0))),
        ("epf",       _round2((emp.get("epfEmployee") or 0) + (emp.get("epfEmployer") or 0))),
        ("health",    _round2((emp.get("healthEmployee") or 0) + (emp.get("healthEmployer") or 0))),
        ("socso_eis", _round2((emp.get("socsoEmployee") or 0) + (emp.get("socsoEmployer") or 0)
                              + (emp.get("eisEmployee") or 0) + (emp.get("eisEmployer") or 0)
                              + (emp.get("socsoLindung") or 0))),
        ("hrdf",      _round2(emp.get("hrdf", 0))),
        ("shg",       _round2(emp.get("shg", 0))),
        ("mtd",       _round2(emp.get("mtd", 0))),
        # SG 13th month (AWS) provision, HexaFlow statutory[] code AWS: DR
        # 13th Month Salary / CR the salary payable (Accrued Consultant Salary
        # in HSPL). Booked from January 2027 (_HSPL_APEX_COA_FROM).
        ("aws",       _round2(emp.get("awsAccrual", 0))),
        # PH (HCI) 13th month also arrives as awsAccrual (HexaFlow
        # THIRTEENTH_MONTH). Leave accrual: DR Leave Encashment / CR the salary
        # payable. HMO: DR Insurance Expense – Consultant / CR HMO Payable.
        ("leave",     _round2(emp.get("leaveAccrual", 0))),
        ("hmo",       _round2((emp.get("hmoEmployee") or 0) + (emp.get("hmoEmployer") or 0))),
    ]


# HSPL stays on its old chart of accounts (Nokia cost to Consultancy fees)
# for 2026: Finance books its accruals by hand and APEX posts none before
# January 2027, when HSPL moves to the APC/CC heads (Finance, 2026-12-21).
_HSPL_ORG = "753289306"
_HSPL_APEX_COA_FROM = (2027, 1)


def _aws_payout(emp: dict, components: list) -> dict | None:
    """The 13th month paid this month (HexaFlow aws_payout), or None.

    The payout is already inside net and the CPF / SDL statutory lines, so the
    accrual must not cost it again: its wage, employer CPF and SDL come off
    the salary, CPF and SDL cost lines and are debited to Accrued Consultant
    Salary instead, up to the provision accrued (Finance, 2026-12-21). The
    credits stay whole, so the payable and CPF liability are unchanged.
      * paid more than accrued: the shortfall is cost of the month, DR 13th
        Month Salary;
      * paid less: the leftover is reversed, DR Accrued Consultant Salary /
        CR 13th Month Salary — never to income (credit notes are approved by
        the regional directors, outside APEX).
    Either difference waits for Finance's review (_aws_review_problem).

    The wage comes off the salary line, then bonus; whatever it exceeds them
    by is the employee CPF on a payout-only month, taken off the CPF line.

    Returns {reductions: {component: amount}, release, shortfall, leftover,
    problem}."""
    p = emp.get("awsPayout")
    if not p:
        return None
    amounts = dict(components)
    wage, er_cpf, sdl = (_round2(p.get(k) or 0) for k in ("wage", "employerCpf", "sdl"))
    balance = _round2(p.get("provisionBalance") or 0)
    red, rest = {}, wage
    for k in ("basic", "bonus"):
        red[k] = min(rest, amounts.get(k, 0))
        rest = _round2(rest - red[k])
    red["epf"] = _round2(rest + er_cpf)
    red["hrdf"] = sdl
    problem = None
    for k, label in (("epf", "CPF"), ("hrdf", "SDL")):
        if red[k] > amounts.get(k, 0) + 0.005:
            problem = (f"13th month payout needs {red[k]:,.2f} off the {label} line, which is only "
                       f"{amounts.get(k, 0):,.2f} — HexaFlow's aws_payout and statutory[] disagree")
    payout = _round2(wage + er_cpf + sdl)
    return {"reductions": {k: _round2(v) for k, v in red.items() if v > 0},
            "payout": payout, "balance": balance,
            "release": min(payout, balance),
            "shortfall": _round2(max(payout - balance, 0)),
            "leftover": _round2(max(balance - payout, 0)),
            "problem": problem}


def _aws_differences(employees: list) -> dict:
    """{employeeId: {name, paid, accrued, shortfall, leftover}} for every
    13th month payout that differs from its provision. Finance reviews these
    before the accrual posts."""
    out = {}
    for emp in employees:
        aws = _aws_payout(emp, _csi_components(emp))
        if aws and (aws["shortfall"] or aws["leftover"]):
            out[str(emp.get("employeeId") or emp.get("name") or "?")] = {
                "name": emp.get("name") or emp.get("employeeId") or "?",
                "paid": aws["payout"], "accrued": aws["balance"],
                "shortfall": aws["shortfall"], "leftover": aws["leftover"]}
    return out


def _aws_review_problem(kase: dict, employees: list, db) -> tuple[str | None, dict]:
    """Refusal text while a 13th month difference is unreviewed. A review
    (AWS_DIFF_APPROVED) covers exactly the differences it saw: a re-pushed run
    with other figures needs a new one."""
    diffs = _aws_differences(employees)
    if not diffs:
        return None, {}
    logs = (db.from_("payroll_audit_log").select("event_type,metadata")
            .eq("case_id", kase["id"]).execute().data or [])
    if any(l.get("event_type") == "AWS_DIFF_APPROVED" and (l.get("metadata") or {}).get("differences") == diffs
           for l in logs):
        return None, diffs
    parts = [f"{d['name']}: paid {d['paid']:,.2f}, accrued {d['accrued']:,.2f} → "
             + (f"shortfall {d['shortfall']:,.2f} booked as cost" if d["shortfall"]
                else f"leftover {d['leftover']:,.2f} reversed to 13th Month Salary")
             for d in diffs.values()]
    return ("13th month paid differs from the amount accrued — Finance must review before posting: "
            + "; ".join(parts) + ". Nothing posted."), diffs


def _accrual_lines(components: list, expense_map: dict, salary_payable: str,
                   statutory_map: dict, line_extra: dict, aws: dict | None = None) -> tuple[list, list]:
    """Balanced DR/CR pairs for one person's accrual journal. Statutory
    components credit their Statutory Liabilities account; everything else
    credits the salary payable. Returns (line_items, unmapped component keys);
    callers count unmapped keys as skipped.

    aws (_aws_payout) moves the 13th month paid this month off the cost
    debits onto Accrued Consultant Salary (= salary_payable), plus any
    shortfall / leftover against the 13th Month Salary account."""
    lines, unmapped = [], []
    red = (aws or {}).get("reductions") or {}
    for comp_key, amount in components:
        if amount <= 0:
            continue
        dr_id = expense_map.get(comp_key)
        cr_id = statutory_map.get(comp_key) if comp_key in _STATUTORY_COMPONENTS else salary_payable
        if not dr_id or not cr_id:
            unmapped.append(comp_key)
            continue
        dr_amount = _round2(amount - red.get(comp_key, 0))
        if dr_amount > 0:
            lines.append({"account_id": dr_id, "debit_or_credit": "debit", "amount": dr_amount, **line_extra})
        lines.append({"account_id": cr_id, "debit_or_credit": "credit", "amount": amount, **line_extra})
    if aws:
        if aws["release"] > 0:
            lines.append({"account_id": salary_payable, "debit_or_credit": "debit",
                          "amount": aws["release"], **line_extra})
        for amount, dr_id, cr_id in ((aws["shortfall"], expense_map.get("aws"), None),
                                     (aws["leftover"], salary_payable, expense_map.get("aws"))):
            if amount <= 0:
                continue
            if not expense_map.get("aws"):
                unmapped.append("aws")
                continue
            lines.append({"account_id": dr_id, "debit_or_credit": "debit", "amount": amount, **line_extra})
            if cr_id:
                lines.append({"account_id": cr_id, "debit_or_credit": "credit", "amount": amount, **line_extra})
    return lines, unmapped


# ─── HNPL (Nepal) accrual — CSI and internal payroll ─────────────────────────
# Rules and account names: app/services/np_accounting.py.

async def _np_accounts(org_id: str, keys) -> tuple[dict, str | None]:
    """HNPL account IDs: pinned ones, else by name from the org's chart."""
    accounts = []
    if any(not NP_ACCOUNT_IDS.get(k) for k in keys):
        try:
            accounts = await fetch_accounts(org_id)
        except Exception as e:
            return {}, f"Could not read the HNPL chart of accounts: {e}"
    ids, problems = resolve_np_accounts(accounts, keys)
    if problems:
        return {}, ("HNPL Zoho account(s) not found (nothing posted): " + "; ".join(problems)
                    + ". Check the account names in Zoho, or pin the ID in np_accounting.NP_ACCOUNT_IDS.")
    return ids, None


async def _auto_book_accruals_np(kase: dict, db, internal: bool) -> dict:
    """One balanced journal per person (consultant or HNPL staff) — see
    np_accounting. Everything is checked before anything is posted: every row
    must balance, every account must resolve, every person needs a contact."""
    org_id = get_entity_org(kase.get("entity", "")).get("id")
    if not org_id:
        return {"success": False, "error": f"No Zoho org ID for entity {kase.get('entity')}"}
    try:
        yr, mo, _cycle = _parse_period(kase.get("period", ""))
        journal_date = _compute_journal_date(kase.get("period", "")) if internal else _accrual_date(kase)
    except ValueError as e:
        return {"success": False, "error": str(e)}
    mmm_yy, entity_code = _period_mmm_yy(kase.get("period", "")), kase.get("entity", "HNPL")

    people = [{**emp, "entityName": ent["sheetName"]}
              for ent in (kase.get("parsed_data") or {}).get("entities", []) for emp in ent.get("employees", [])]
    if not people:
        return {"success": False, "error": "No employees in the case data."}

    planned, problems = [], []
    for emp in people:
        lines, problem = np_journal_lines(emp, internal)
        if problem:
            problems.append(problem)
        elif lines:
            planned.append((emp, lines))
    if problems:
        return {"success": False, "error": "Accrual not posted — " + "; ".join(problems[:6])
                + (f" (+{len(problems) - 6} more)" if len(problems) > 6 else "")}

    ids, err = await _np_accounts(org_id, {k for _e, lines in planned for k, *_ in lines})
    if err:
        return {"success": False, "error": err}

    # Contacts are mandatory (as for every entity); the Customer reporting tag
    # is used when HNPL's Zoho has one.
    try:
        contacts = await fetch_contacts(org_id)
        tags = await fetch_reporting_tags(org_id)
    except Exception as e:
        return {"success": False, "error": f"Could not read Zoho contacts/tags: {e}"}
    cust_tag = next((t for t in tags if t["tag_name"].lower() == "customer"), None)
    tag_options = {}
    if cust_tag:
        try:
            tag_options = await fetch_tag_options(org_id, cust_tag["tag_id"])
        except Exception as e:
            return {"success": False, "error": f"Could not read Customer tag options: {e}"}

    def tag_label(emp):
        return _payroll_tag_option(emp, f"{yr:04d}{mo:02d}") if internal else (emp.get("costCentre") or "").strip()

    errors = []
    for emp, _lines in planned:
        cons = (emp.get("name") or emp.get("employeeId") or "").strip()
        if cons.lower() not in contacts:
            try:
                contacts[cons.lower()] = await create_contact(org_id, cons, "vendor")
            except Exception as e:
                errors.append(f"contact '{cons}': {e}")
        label = tag_label(emp)
        if cust_tag and label and label.lower() not in tag_options:
            try:
                tag_options[label.lower()] = await create_tag_option(org_id, cust_tag["tag_id"], label)
            except Exception as e:
                errors.append(f"Customer tag '{label}': {e}")
    if errors:
        return {"success": False, "error": "Pre-resolution failed (nothing posted): " + "; ".join(errors[:6])}

    journal_ids, failed = [], []
    for emp, lines in planned:
        cons   = (emp.get("name") or emp.get("employeeId") or "").strip()
        client = (emp.get("costCentre") or "").strip()
        desc   = (f"{entity_code}_Salary_Internal_{cons.replace(' ', '_')}_{mmm_yy}" if internal
                  else f"{entity_code}_CSI_{client}_{cons}_{mmm_yy}")
        option = tag_options.get(tag_label(emp).lower()) if cust_tag else None
        extra  = {"customer_id": contacts.get(cons.lower()),
                  **({"tags": [{"tag_id": cust_tag["tag_id"], "tag_option_id": option}]} if option else {})}
        emp_ref = _re.sub(r"[^A-Za-z0-9]", "", str(emp.get("employeeId") or cons))[:16]
        try:
            journal = await post_journal_entry(org_id, {
                "journal_date":     journal_date,
                "reference_number": f"ACCR-{kase['period']}-{entity_code}-{emp_ref}-{str(kase['id'])[-8:]}",
                "notes": (f"{'Payroll' if internal else 'CSI Payroll'} Accrual – {kase.get('period')} – "
                          f"{'Internal' if internal else client} – {cons} – Ref: {kase['reference']}"),
                "line_items": [{"account_id": ids[k], "debit_or_credit": dc, "amount": amt,
                                "description": f"{desc} – {label}", **extra} for k, dc, amt, label in lines],
            })
            if journal.get("journal_id"):
                journal_ids.append(journal["journal_id"])
        except Exception as e:
            failed.append({"employee": cons, "error": str(e)})

    if not journal_ids:
        return {"success": False, "failed": failed,
                "error": f"No accrual journals posted. First failure: {failed[0] if failed else 'none'}"}
    db.from_("payroll_cases").update({
        "zoho_org_id":      org_id,
        "zoho_journal_ids": journal_ids,
    }).eq("id", kase["id"]).execute()
    return {"success": not failed, "journal_ids": journal_ids, "posted": len(journal_ids),
            "failed": failed, "skipped": 0, "journal_date": journal_date}


# ─── PTHIT (Indonesia) — client-wise accrual and payment ────────────────────
# Rules and account IDs: app/services/id_accounting.py.

async def _id_accounts(org_id: str, keys) -> tuple[dict, str | None]:
    """PTHIT account IDs: pinned ones, else 'Salary CTC - <Client>' etc. by name."""
    accounts = []
    if not all(_id_is_pinned(k) for k in keys):
        try:
            accounts = await fetch_accounts(org_id)
        except Exception as e:
            return {}, f"Could not read the PTHIT chart of accounts: {e}"
    ids, problems = resolve_id_accounts(accounts, keys)
    if problems:
        return {}, ("PTHIT Zoho account(s) not found (nothing posted): " + "; ".join(problems)
                    + ". Create the account in Zoho, or pin it in id_accounting.")
    return ids, None


async def _id_customer_tag(org_id: str, labels) -> tuple[dict | None, dict, str | None]:
    """Customer reporting tag + its options, creating options for new clients.
    No Customer tag in the org → lines go untagged (as for HNPL)."""
    try:
        tags = await fetch_reporting_tags(org_id)
        cust = next((t for t in tags if t["tag_name"].lower() == "customer"), None)
        if not cust:
            return None, {}, None
        options = await fetch_tag_options(org_id, cust["tag_id"])
        for label in labels:
            if label and label.lower() not in options:
                options[label.lower()] = await create_tag_option(org_id, cust["tag_id"], label)
        return cust, options, None
    except Exception as e:
        return None, {}, f"Customer tag resolution failed (nothing posted): {e}"


# One journal per consultant means a few hundred Zoho posts for a PTHIT run:
# more than one request allows (300 s on Vercel) and more than Zoho's 100
# requests a minute. Every journal is recorded the moment Zoho accepts it
# (audit event ZOHO_ID_JOURNAL, keyed by its reference), posting stops before
# the time limit, and a retry posts only what is not recorded — never twice.
ID_POST_TIME_BUDGET = 240          # seconds of posting per request
ID_RATE_LIMIT_WAIT = 20            # seconds to wait when Zoho says too many requests


def _id_posted_refs(db, case_id: str, stage: str) -> dict:
    """{reference_number: journal_id} already posted for this case and stage."""
    rows = (db.from_("payroll_audit_log").select("metadata").eq("case_id", case_id)
            .eq("event_type", "ZOHO_ID_JOURNAL").execute().data or [])
    out = {}
    for r in rows:
        m = r.get("metadata") or {}
        if m.get("stage") == stage and m.get("ref") and m.get("journal_id"):
            out[m["ref"]] = m["journal_id"]
    return out


async def _id_post_journals(db, kase: dict, org_id: str, stage: str, items: list,
                            started: float | None = None) -> dict:
    """Post [(label, payload)] one by one, skipping references already
    posted. → {"done": {ref: journal_id} (all, in item order), "failed": [...],
    "left": n not reached before the time budget, "new": n posted now}.
    started: when the request's work began (time.monotonic()), so time spent
    before posting — creating contacts — counts against the same budget."""
    start = time.monotonic() if started is None else started
    done = _id_posted_refs(db, str(kase["id"]), stage)
    failed, new, left = [], 0, 0
    for i, (label, payload) in enumerate(items):
        ref = payload["reference_number"]
        if ref in done:
            continue
        if time.monotonic() - start > ID_POST_TIME_BUDGET:
            left = sum(1 for _l, p in items[i:] if p["reference_number"] not in done)
            break
        journal, err = None, None
        for attempt in range(4):
            try:
                journal = await post_journal_entry(org_id, payload)
                break
            except Exception as e:
                err = str(e)
                if attempt < 3 and _re.search(r"too many requests|\[44\]|rate limit|429", err, _re.I) \
                        and time.monotonic() - start + ID_RATE_LIMIT_WAIT < ID_POST_TIME_BUDGET + 30:
                    await asyncio.sleep(ID_RATE_LIMIT_WAIT)
                    continue
                break
        jid = (journal or {}).get("journal_id")
        if not jid:
            failed.append({"consultant": label, "error": err or "Zoho returned no journal id"})
            continue
        try:
            db.from_("payroll_audit_log").insert({
                "case_id": str(kase["id"]), "event_type": "ZOHO_ID_JOURNAL", "performed_by": "System",
                "metadata": {"stage": stage, "ref": ref, "journal_id": jid, "consultant": label}}).execute()
        except Exception as e:
            # Can't record it: stop, so a retry can't post it a second time unseen.
            failed.append({"consultant": label, "error": f"posted as journal {jid} but not recorded ({e}) — "
                                                         "check Zoho before retrying"})
            done[ref] = jid
            left = sum(1 for _l, p in items[i + 1:] if p["reference_number"] not in done)
            break
        done[ref] = jid
        new += 1
    order = [p["reference_number"] for _l, p in items]
    return {"done": {r: done[r] for r in order if r in done}, "failed": failed, "left": left, "new": new}


def _id_merge_journal_ids(db, case_id: str, ids: list) -> list:
    """The case's zoho_journal_ids with these added (no duplicates, nothing lost)."""
    fresh = db.from_("payroll_cases").select("zoho_journal_ids").eq("id", case_id).single().execute()
    existing = [str(j) for j in ((fresh.data or {}).get("zoho_journal_ids") or [])]
    return existing + [str(j) for j in ids if str(j) not in existing]


def _id_progress_error(stage: str, res: dict, total: int) -> str:
    parts = [f"{len(res['done'])} of {total} consultant {stage} journals are in Zoho"]
    if res["left"]:
        parts.append(f"{res['left']} not posted yet (time limit) — press Retry to post them")
    if res["failed"]:
        f = res["failed"][0]
        parts.append(f"{len(res['failed'])} failed, e.g. {f['consultant']}: {f['error']}")
    return "; ".join(parts) + ". Journals already posted are never posted again."


def _id_person_name(emp: dict) -> str:
    return (emp.get("name") or emp.get("employeeId") or "").strip()


def _id_ref(emp: dict) -> str:
    """The consultant's part of a journal reference: their KTP / passport
    number (unique), else their name."""
    return _id_slug(str(emp.get("employeeId") or "") or _id_person_name(emp))


async def _id_contacts(org_id: str, people: list, deadline: float | None = None) -> tuple[dict, str | None]:
    """Every consultant as a Zoho vendor contact (created when missing), as
    HSSB does — {lower(name): contact_id}. Nothing posts if one fails.

    A first run for a client can mean hundreds of new contacts at about one a
    second — more than one request allows. Past deadline (time.monotonic())
    it stops and says to retry: contacts created so far are found next time
    (26 Dec 2026, the Huawei Dec run stopped mid-way without this)."""
    try:
        contacts = await fetch_contacts(org_id)
        names = [_id_person_name(emp) for emp in people]
        if not all(names):
            return {}, "A consultant row has no name for the Zoho contact (nothing posted)"
        todo = [n for n in dict.fromkeys(names) if n.lower() not in contacts]
        for i, n in enumerate(todo):
            if deadline is not None and time.monotonic() > deadline:
                return {}, (f"Creating Zoho contacts for the consultants: {i} of {len(todo)} created, "
                            f"{len(todo) - i} still to create (time limit) — press Retry to continue. "
                            "No journal has been posted yet; contacts already created are reused.")
            contacts[n.lower()] = await create_contact(org_id, n, "vendor")
    except Exception as e:
        return {}, f"Contact resolution failed (nothing posted): {e}"
    return contacts, None


def _id_slug(text: str) -> str:
    return _re.sub(r"[^A-Za-z0-9]", "", str(text or ""))[:16] or "X"


def _id_people_keyed(kase: dict) -> list:
    """[(row key, employee)] in file order; the key ('e<entity>_<row>') names
    the row for the held-consultants form."""
    return [(f"e{ei}_{pi}", emp)
            for ei, ent in enumerate((kase.get("parsed_data") or {}).get("entities", []))
            for pi, emp in enumerate(ent.get("employees", []))]


def _id_held_entry(keys: dict, emp: dict, reason: str, fix: str | None) -> dict:
    """A held consultant as stored in the audit log. fix: what the held
    form can supply ('kind' = Non-Taxable Deduction kind, 'billing' = Total
    Billing), or None when only a corrected file can fix it."""
    return {"key": keys.get(id(emp), ""), "name": _id_person_name(emp),
            "client": (emp.get("costCentre") or "").strip(), "reason": reason, "fix": fix,
            "amount": _round2(emp.get("nonTaxableDeduction")) if fix == "kind" else None}


def _id_held_text(held: list) -> str:
    names = ", ".join(f"{h['name']} ({h['reason'].split(': ', 1)[-1][:60]})" for h in held[:4])
    return (f"{len(held)} consultant(s) held — {names}{' …' if len(held) > 4 else ''}. "
            "Supply what is missing under 'Held consultants' (or upload a corrected file for the others) "
            "and press Retry; the rest are not affected.")


async def _auto_book_accruals_id(kase: dict, db) -> dict:
    """One balanced journal per consultant — see id_accounting. A consultant
    with a problem is held and the others post (partial posting, 26 Dec
    2026); once the problem is fixed, Retry posts the held ones. Every
    journal is recorded as it posts, so none is ever posted twice."""
    org_id = get_entity_org(kase.get("entity", "")).get("id")
    if not org_id:
        return {"success": False, "error": f"No Zoho org ID for entity {kase.get('entity')}"}
    try:
        journal_date = _accrual_date(kase)
    except ValueError as e:
        return {"success": False, "error": str(e)}
    mmm_yy, entity_code = _period_mmm_yy(kase.get("period", "")), kase.get("entity", "PTHIT")

    started = time.monotonic()
    keyed = _id_people_keyed(kase)
    people = [emp for _k, emp in keyed]
    if not people:
        return {"success": False, "error": "No employees in the case data."}
    keys = {id(emp): k for k, emp in keyed}
    raw_held: list = []
    journals, _problems = id_accrual_journals(people, held=raw_held)
    held = [_id_held_entry(keys, h["person"], h["reason"],
                           "kind" if h["person"].get("nonTaxableDeductionProblem") else None) for h in raw_held]
    if not journals:
        return {"success": False, "held": held, "posted": 0, "total": 0,
                "error": "Accrual not posted — " + (_id_held_text(held) if held else "nothing to post.")}

    ids, err = await _id_accounts(org_id, {k for j in journals for k, _dc, _a in j["lines"]})
    if err:
        return {"success": False, "error": err}

    contacts, err = await _id_contacts(org_id, [j["person"] for j in journals],
                                       deadline=started + ID_POST_TIME_BUDGET)
    if err:
        return {"success": False, "error": err, "held": held}
    cust_tag, tag_options, err = await _id_customer_tag(org_id, {j["client"] for j in journals})
    if err:
        return {"success": False, "error": err}

    items, dates = [], set()
    for j in journals:
        client, person = j["client"], j["person"]
        usd = j.get("currency") == "USD"
        who = _id_person_name(person)
        ic = person.get("isIC") or any(k == "expense:huawei ic" for k, _dc, _a in j["lines"])
        desc = (f"{entity_code}_CSI_{client}{'_IC' if ic else ''}_{who}_{mmm_yy}" + ("_USD" if usd else ""))
        option = tag_options.get(client.lower()) if cust_tag else None
        extra = {"customer_id": contacts.get(who.lower()),
                 **({"tags": [{"tag_id": cust_tag["tag_id"], "tag_option_id": option}]} if option else {})}
        date = _id_accrual_date(kase, j.get("monthEnd", False))
        dates.add(date)
        payload = {
            "journal_date":     date,
            "reference_number": (f"ACCR-{kase['period']}-{entity_code}-{_id_ref(person)}"
                                 f"{'-USD' if usd else ''}-{str(kase['id'])[-8:]}"),
            "notes": (f"CSI Payroll Accrual – {kase.get('period')} – {client}{' IC' if ic else ''} – {who}"
                      + (f" – USD at MoF rate {j['fx']:,.4f}" if usd else "")
                      + f" – Ref: {kase['reference']}"),
            "line_items": [{"account_id": ids[k], "debit_or_credit": dc, "amount": amt,
                            "description": f"{desc} – {_id_account_label(k)}", **extra}
                           for k, dc, amt in j["lines"]],
        }
        if usd:
            payload.update({"currency_id": ID_USD_CURRENCY_ID, "exchange_rate": j["fx"]})
        items.append((f"{who} ({client})", payload))
    refs = [p["reference_number"] for _l, p in items]
    dupes = {r for r in refs if refs.count(r) > 1}
    if dupes:
        # Two consultants would share a reference (same KTP / passport number):
        # hold both — which journal is whose can't be told apart in Zoho.
        for j, (_l, p) in zip(journals, items):
            if p["reference_number"] in dupes:
                held.append(_id_held_entry(keys, j["person"], "shares a KTP / passport number with another "
                                           "consultant — correct it in the pay file", None))
        keep = [p["reference_number"] not in dupes for _l, p in items]
        items = [it for it, k in zip(items, keep) if k]
        journals = [j for j, k in zip(journals, keep) if k]
    if not items:
        return {"success": False, "held": held, "posted": 0, "total": 0,
                "error": "Accrual not posted — " + _id_held_text(held)}

    res = await _id_post_journals(db, kase, org_id, "accrual", items, started=started)
    journal_ids = list(res["done"].values())
    if journal_ids:
        db.from_("payroll_cases").update({
            "zoho_org_id":      org_id,
            "zoho_journal_ids": _id_merge_journal_ids(db, kase["id"], journal_ids),
        }).eq("id", kase["id"]).execute()
    complete = not res["failed"] and not res["left"] and not held
    out = {"success": complete, "journal_ids": journal_ids, "posted": len(journal_ids), "total": len(items),
           "posted_now": res["new"], "failed": res["failed"], "left": res["left"], "skipped": 0,
           "held": held,
           "journal_date": max(dates) if dates else journal_date, "journal_dates": sorted(dates),
           # IDR-equivalent, whatever currency each journal was posted in
           "carriedToNextMonth": _round2(sum(j["carried"] * j.get("fx", 1.0) for j in journals))}
    if not complete:
        parts = []
        if res["failed"] or res["left"]:
            parts.append(_id_progress_error("accrual", res, len(items)))
        else:
            parts.append(f"{len(res['done'])} of {len(items) + len(held)} consultant accrual journals are in Zoho.")
        if held:
            parts.append(_id_held_text(held))
        out["error"] = " ".join(parts)
    return out


# PTHIT revenue accrual: off by Praphulla's decision (26 Dec 2026) — APEX
# posts cost of sales (salary accrual and payment) only, and Finance accrues
# revenue outside APEX. The revenue logic below is kept: set this to True to
# turn it back on (it then needs Total Billing in the pay file again).
ID_REVENUE_ACCRUAL_ON = False


def _id_person_key(emp: dict) -> str:
    """Who a revenue line belongs to, as recorded in posted_people."""
    return f"{emp.get('employeeId') or ''}|{_id_person_name(emp)}"


async def _auto_book_revenue_accrual_id(kase: dict, db, already_posted: set = frozenset(),
                                        posted_people: set = frozenset()) -> dict:
    """PTHIT revenue accrual (id_accounting.id_revenue_journals): one journal
    per accrual client — DR Accrued Sales | SOFP / CR Revenue - <client> —
    dated like the cost accrual. Invoiced clients get none. A pay file
    carries billing in its Total Billing column.

    Partial posting (26 Dec 2026): someone whose revenue is accrued from
    billing but who carries none is held and the rest of their client's
    journal posts. Once their billing is supplied, Retry posts a top-up
    journal for the held people only. posted_people holds who is already
    in a posted journal; already_posted the labels ("HUAWEI", …) of journals
    posted before people were recorded — those are complete."""
    keyed = _id_people_keyed(kase)
    people = [emp for _k, emp in keyed]
    keys = {id(emp): k for k, emp in keyed}
    raw_missing: list = []
    try:
        yr, mo, _cycle = _parse_period(kase.get("period", ""))
        journals, other, seen = id_revenue_journals(people, f"{yr:04d}-{mo:02d}", missing_out=raw_missing)
    except ValueError as e:
        return {"success": False, "error": f"Revenue accrual not posted — {e}"}
    held = [_id_held_entry(keys, h["person"], h["reason"], "billing" if h["reason"] == "no Total Billing" else None)
            for h in raw_missing]
    other_note = ("Billing for client(s) not on finance's accrual or invoiced list, not accrued: "
                  + ", ".join(f"{c} {a:,.2f}" for c, a in sorted(other.items()))) if other else ""
    if not seen and not held:
        return {"success": True, "not_applicable": True,
                "note": "No billing amounts in this PTHIT run — revenue accrual not posted."}
    todo = []
    for j in journals:
        recorded = {_id_person_key(e) for e, _a in j["items"]} & set(posted_people)
        if j["label"] in already_posted and not recorded:
            continue                   # posted whole before people were recorded
        items = [(e, a) for e, a in j["items"] if _id_person_key(e) not in posted_people]
        if not items:
            continue
        todo.append({**j, "items": items, "amount": _round2(sum(a for _e, a in items)), "count": len(items),
                     "topup": bool(recorded)})
    journals = todo
    if not journals:
        if held:
            return {"success": False, "held": held, "posted": 0, "journal_ids": [], "posted_clients": [],
                    "posted_people": [], "failed": [], "error": "Revenue accrual not posted — " + _id_held_text(held)}
        return {"success": True, "posted": 0, "journal_ids": [], "posted_clients": [], "failed": [],
                "note": "Nothing (left) to accrue — invoiced clients, and Huawei consultants not "
                        "leaving this month, are not accrued."
                        + (f" {other_note}" if other_note else "")}

    org_id = get_entity_org(kase.get("entity", "")).get("id")
    if not org_id:
        return {"success": False, "error": f"No Zoho org ID for entity {kase.get('entity')}"}
    try:
        journal_date = _accrual_date(kase)
    except ValueError as e:
        return {"success": False, "error": str(e)}
    ids, err = await _id_accounts(org_id, {"accrued_sales"} | {j["key"] for j in journals})
    if err:
        return {"success": False, "error": err}
    cust_tag, tag_options, err = await _id_customer_tag(org_id, {j["client"] for j in journals})
    if err:
        return {"success": False, "error": err}

    mmm_yy, entity_code = _period_mmm_yy(kase.get("period", "")), kase.get("entity", "PTHIT")
    journal_ids, posted_clients, posted_now, failed = [], [], [], []
    for j in journals:
        client, label = j["client"], j["label"]
        who = sorted(_id_person_key(e) for e, _a in j["items"])
        # A top-up for people held earlier gets its own reference.
        suffix = ("-" + hashlib.sha1("\n".join(who).encode()).hexdigest()[:6]) if j["topup"] else ""
        option = tag_options.get(client.lower()) if cust_tag else None
        extra = {"description": f"{entity_code}_EOR_Revenue_Accrual_{label}_{mmm_yy}",
                 **({"tags": [{"tag_id": cust_tag["tag_id"], "tag_option_id": option}]} if option else {})}
        try:
            journal = await post_journal_entry(org_id, {
                # Same date as the client's cost accrual.
                "journal_date":     _id_accrual_date(kase, j["monthEnd"]),
                "reference_number": f"REVACCR-{kase['period']}-{entity_code}-{_id_slug(label)}-{str(kase['id'])[-8:]}{suffix}",
                "notes": (f"Revenue Accrual – {kase.get('period')} – {label} – {j['count']} consultant(s)"
                          + (" (held earlier)" if j["topup"] else "") + f" – Ref: {kase['reference']}"),
                "line_items": [
                    {"account_id": ids["accrued_sales"], "debit_or_credit": "debit",  "amount": j["amount"], **extra},
                    {"account_id": ids[j["key"]],        "debit_or_credit": "credit", "amount": j["amount"], **extra},
                ],
            })
            if journal.get("journal_id"):
                journal_ids.append(journal["journal_id"])
                posted_clients.append(label)
                posted_now += who
        except Exception as e:
            failed.append({"client": label, "error": str(e)})

    if journal_ids and db is not None:
        fresh = db.from_("payroll_cases").select("zoho_journal_ids").eq("id", kase["id"]).single().execute()
        existing = (fresh.data or {}).get("zoho_journal_ids") or []
        db.from_("payroll_cases").update({
            "zoho_org_id":      org_id,
            "zoho_journal_ids": existing + journal_ids,
        }).eq("id", kase["id"]).execute()
    if failed and not journal_ids:
        return {"success": False, "failed": failed, "posted_clients": [], "posted_people": [], "held": held,
                "error": f"No revenue accrual journals posted. First failure: {failed[0]}"}
    errors = ([f"{len(failed)} client journal(s) failed: {failed[0]}"] if failed else []) \
        + ([_id_held_text(held)] if held else [])
    return {"success": not failed and not held, "journal_ids": journal_ids, "posted": len(journal_ids),
            "posted_clients": posted_clients, "posted_people": posted_now, "held": held,
            "journal_date": journal_date, "failed": failed,
            "total": _round2(sum(j["amount"] for j in journals if j["label"] in posted_clients)),
            **({"note": other_note} if other_note else {}),
            **({"error": " ".join(errors)} if errors else {})}


def _payment_excluded_ids(kase: dict) -> set:
    """Employee IDs the bank file left out (sighting, document gate, ID
    conflict, no bank account) — they are not paid, so not cleared either."""
    check = kase.get("check_data") or {}
    out: set = set()
    for key, field in (("excludedNoFavourite", "employeeId"), ("excludedDocGate", "employeeId"),
                       ("idConflicts", "csiEmployeeId"), ("excludedMissing", "employeeId"),
                       ("excludedNoBank", "employeeId")):
        for fl in (check.get(key) or []):
            out.add(str(fl.get(field, "")))
    return out


async def _auto_book_payment_id(kase: dict, db) -> dict:
    """PTHIT payment, consultant-wise like the accrual: DR Accrued Salaries and
    Wages / CR Bank_Mandiri_IDR per consultant for IDR payees; USD payees (paid
    from Bank_Mandiri_USD) in a USD journal at the MoF rate the accrual used
    (id_accounting.journal_fx)."""
    org_id = get_entity_org(kase.get("entity", "")).get("id") or kase.get("zoho_org_id")
    if not org_id:
        return {"success": False, "error": f"No Zoho org ID for entity {kase.get('entity')}"}
    payment_date = kase.get("payment_date") or (kase.get("payment_approved_at") or _now())[:10]
    mmm_yy, entity_code = _period_mmm_yy(kase.get("period", "")), kase.get("entity", "PTHIT")
    excluded = _payment_excluded_ids(kase)

    # One payment journal per consultant, like the accrual (25 Dec 2026).
    # Partial posting (26 Dec 2026): a consultant whose accrual journal is
    # still held has their payment held too, so Accrued Salaries never goes
    # below zero for them; Retry posts it once their accrual is in. (Only
    # when this case recorded accrual journals at all — older cases didn't.)
    accrued = _id_posted_refs(db, str(kase["id"]), "accrual") if db is not None else {}
    case_tail = str(kase["id"])[-8:]
    paid, waiting = [], []
    for ent in (kase.get("parsed_data") or {}).get("entities", []):
        for emp in ent.get("employees", []):
            if str(emp.get("employeeId", "")) in excluded or _round2(emp.get("netSalary")) <= 0:
                continue
            ccy = (emp.get("payCurrency") or "IDR").upper()
            ref = f"ACCR-{kase['period']}-{entity_code}-{_id_ref(emp)}{'-USD' if ccy == 'USD' else ''}-{case_tail}"
            if accrued and ref not in accrued:
                waiting.append(_id_person_name(emp))
                continue
            paid.append((emp, (emp.get("costCentre") or "").strip(), ccy,
                         (journal_fx(emp) or 1.0) if ccy != "IDR" else 1.0))
    wait_note = (f"{len(waiting)} payment(s) held until their accrual posts: {', '.join(waiting[:4])}"
                 f"{' …' if len(waiting) > 4 else ''} — press Retry once it has.") if waiting else ""
    if not paid:
        return {"success": False, "waiting": waiting,
                "error": wait_note or "No payment rows found (no paid consultant with net salary > 0)"}
    if any(ccy not in ("IDR", "USD") for _e, _c, ccy, _fx in paid):
        return {"success": False, "error": "PTHIT pays in IDR or USD only — check the pay currency."}

    keys = {"accrued_salaries"} | {("bank_usd" if ccy == "USD" else "bank_idr") for _e, _c, ccy, _fx in paid}
    ids, err = await _id_accounts(org_id, keys)
    if err:
        return {"success": False, "error": err}
    cust_tag, tag_options, err = await _id_customer_tag(org_id, {c for _e, c, _ccy, _fx in paid})
    if err:
        return {"success": False, "error": err}
    contacts, err = await _id_contacts(org_id, [e for e, _c, _ccy, _fx in paid],
                                       deadline=time.monotonic() + ID_POST_TIME_BUDGET / 2)
    if err:
        return {"success": False, "error": err}

    items = []
    for emp, client, ccy, fx in paid:
        who = _id_person_name(emp)
        amount = _round2(float(emp.get("payNet") or emp.get("netSalary") or 0) if ccy == "USD"
                         else float(emp.get("netSalary") or 0))
        desc = f"{entity_code}_CSI_Payment_{client}_{who}_{mmm_yy}" + ("_USD" if ccy == "USD" else "")
        option = tag_options.get(client.lower()) if cust_tag else None
        extra = {"description": desc, "customer_id": contacts.get(who.lower()),
                 **({"tags": [{"tag_id": cust_tag["tag_id"], "tag_option_id": option}]} if option else {})}
        payload = {
            "journal_date":     payment_date,
            "reference_number": f"PMT-{kase['period']}-{entity_code}-{_id_ref(emp)}{'-USD' if ccy == 'USD' else ''}-{str(kase['id'])[-8:]}",
            "notes": f"CSI Salary Payment – {kase.get('period')} – {client} – {who} – {ccy} – Ref: {kase['reference']}",
            "line_items": [
                {"account_id": ids["accrued_salaries"], "debit_or_credit": "debit", "amount": amount, **extra},
                {"account_id": ids["bank_usd" if ccy == "USD" else "bank_idr"], "debit_or_credit": "credit",
                 "amount": amount, **extra},
            ],
        }
        if ccy == "USD":
            payload.update({"currency_id": ID_USD_CURRENCY_ID, "exchange_rate": fx})
        items.append((f"{who} ({client})", payload))

    res = await _id_post_journals(db, kase, org_id, "payment", items)
    journal_ids = list(res["done"].values())
    complete = not res["failed"] and not res["left"] and not waiting
    if not journal_ids:
        return {"success": False, "waiting": waiting,
                "error": " ".join(x for x in (_id_progress_error("payment", res, len(items)), wait_note) if x)}
    update = {"zoho_org_id": org_id, "zoho_journal_ids": _id_merge_journal_ids(db, kase["id"], journal_ids)}
    if complete:
        update.update({"zoho_posted_at": _now(), "status": "zoho_posted"})
    db.from_("payroll_cases").update(update).eq("id", kase["id"]).execute()
    if not complete:
        progress = _id_progress_error("payment", res, len(items)) if (res["failed"] or res["left"]) else \
            f"{len(journal_ids)} of {len(items) + len(waiting)} consultant payment journals are in Zoho."
        return {"success": False, "posted": len(journal_ids), "total": len(items), "journal_ids": journal_ids,
                "failed": len(res["failed"]), "left": res["left"], "results": res["failed"], "waiting": waiting,
                "error": " ".join(x for x in (progress, wait_note) if x)}
    _record_journal_post(
        db, kase, org_id=org_id, journal_id=journal_ids[0], journal_date=payment_date,
        posted_count=len(paid), posted_by_name=kase.get("payment_approved_by") or "",
    )
    await fire_aria_webhook(db, kase["id"])
    return {"success": True, "posted": len(journal_ids), "total": len(items), "failed": 0,
            "journal_ids": journal_ids, "results": []}


# ─── Payroll (internal employee) account IDs (HSSB org 762447369) ────────────
# Sourced from Chart_of_Accounts.csv (verified active in Zoho). The payroll
# accrual mirrors the CSI logic: one journal PER employee, each component
# debited to its own Internal-* expense account and credited to Internal Salary
# Payable (statutory components: Statutory Liabilities), with the employee tagged as a Zoho contact
# and the "Customer" reporting tag.

# DR side — per-component Internal expense accounts (parallels the CSI APC/CC maps)
_HSSB_INTERNAL_EXPENSE = {
    "basic":     "2877958000012773978",  # 3.1.1     Internal - Salaries and Benefits
    "claim":     "2877958000012773982",  # 3.1.2     Internal - Claims and Reimbursements
    "bonus":     "2877958000012773986",  # 3.1.3     Internal - Bonus, Commission, Incentive…
    "ca_dedn":   "2877958000012773998",  # 3.1.6     Internal - Cash Advance Deduction
    "epf":       "2877958000012774018",  # 3.1.10.1  Internal - EPF, SSF, CPF, Pag-IBIG/HDMF
    "socso_eis": "2877958000012774026",  # 3.1.10.3  Internal - BPJS TK, SSC, SSS, SOCSO, EIS
    "hrdf":      "2877958000012774030",  # 3.1.10.4  Internal - HRDF, SDL
    "mtd":       "2877958000012774042",  # 3.1.10.7  Internal - TDS, PCB/MTD, PIT
}

_HSSB_PAYROLL = {
    "expense_map":   _HSSB_INTERNAL_EXPENSE,    # DR per component (mirrors CSI)
    # CR payable (and DR'd back on payment) — Internal Salary Payable
    "net_pay":       "2877958000005041067",  # HSSB-043  Internal Salary Payable
    # Bank (same as CSI)
    "bank":          "2877958000000096397",  # HSSB-003  Cash at Bank - MBB_MYR
    # CR for statutory components — the same Statutory Liabilities accounts the
    # CSI accrual uses, since statutory remittances (statutory.py) combine CSI
    # and internal payroll per entity/month and debit these to clear them.
    "statutory":     _CSI_ACCOUNTS["762447369"]["statutory"],
}

_PAYROLL_ORG_MAP: dict = {
    "762447369": _HSSB_PAYROLL,
}


# ─── Payroll check builder ────────────────────────────────────────────────────

def _build_check_data_payroll(entities: list[dict]) -> dict:
    flags = []
    employees = gross = ctc = net = 0
    stat: dict = {"epf": 0.0, "eis": 0.0, "socso": 0.0, "hrdf": 0.0, "mtd": 0.0}
    cats = {"Local": 0, "Foreign": 0, "Contractor": 0}

    for ent in entities:
        employees += len(ent.get("employees", []))
        for emp in ent.get("employees", []):
            g = float(emp.get("grossSalary", 0) or 0)
            n = float(emp.get("netSalary", 0) or 0)
            gross += g
            ctc   += float(emp.get("ctcHexa", 0) or 0)
            net   += n
            cats[emp.get("category", "Local")] = cats.get(emp.get("category", "Local"), 0) + 1

            # Statutory totals (employee + employer where applicable)
            stat["epf"]   += float(emp.get("epfEmployee", 0) or 0) + float(emp.get("epfEmployer", 0) or 0)
            stat["eis"]   += float(emp.get("eisEmployee", 0) or 0) + float(emp.get("eisEmployer", 0) or 0)
            stat["socso"] += float(emp.get("socsoEmployee", 0) or 0) + float(emp.get("socsoEmployer", 0) or 0)
            stat["hrdf"]  += float(emp.get("hrdf", 0) or 0)
            stat["mtd"]   += float(emp.get("mtd", 0) or 0)

            if n > g + 0.01:
                flags.append({"code": "NET_EXCEEDS_GROSS",
                              "employee": emp.get("name") or emp.get("employeeId"),
                              "entity": ent["sheetName"], "diff": _round2(n - g)})
            if n == 0:
                flags.append({"code": "ZERO_NET", "employee": emp.get("name"), "entity": ent["sheetName"]})
            if not emp.get("bankAccount"):
                flags.append({"code": "MISSING_BANK_ACCOUNT", "employee": emp.get("name") or emp.get("employeeId"), "entity": ent["sheetName"]})

        if ent.get("missingColumns"):
            flags.append({"code": "MISSING_COLUMNS", "entity": ent["sheetName"], "columns": ent["missingColumns"]})

    return {
        "currency": "MYR",  # PAYROLL (internal employees) is Malaysia-only today
        "consultantCount": employees,
        "entityCount": len(entities),
        "localCount":      cats.get("Local", 0),
        "foreignCount":    cats.get("Foreign", 0),
        "contractorCount": cats.get("Contractor", 0),
        "grossPayrollTotal": _round2(gross),
        "ctcTotal": _round2(ctc),
        "netSalaryTotal": _round2(net),
        "statutory": {k: _round2(v) for k, v in stat.items()},
        "flagCount": len(flags),
        "flags": flags,
        "generatedAt": _now(),
        "generatedBy": "Hexa Check Engine v1.0 (Payroll)",
    }


# ─── Payroll accrual booking ──────────────────────────────────────────────────

def _payroll_components(emp: dict) -> list:
    """Per-employee expense breakdown — mirrors the CSI components_for split.
    'basic' = net less bonus/claim; the employee-side deduction portions inside
    epf/socso/mtd offset that, so the per-employee total nets to CTC."""
    return [
        ("basic",     _round2((emp.get("netSalary") or 0) - (emp.get("bonus") or 0) - (emp.get("claim") or 0))),
        ("claim",     _round2(emp.get("claim", 0))),
        ("bonus",     _round2(emp.get("bonus", 0))),
        ("ca_dedn",   _round2(emp.get("caDedn", 0))),
        ("epf",       _round2((emp.get("epfEmployee") or 0) + (emp.get("epfEmployer") or 0))),
        ("socso_eis", _round2((emp.get("socsoEmployee") or 0) + (emp.get("socsoEmployer") or 0)
                              + (emp.get("eisEmployee") or 0) + (emp.get("eisEmployer") or 0))),
        ("hrdf",      _round2(emp.get("hrdf", 0))),
        ("mtd",       _round2(emp.get("mtd", 0))),
    ]


def _payroll_tag_option(emp: dict, yyyymm: str) -> str:
    """Customer reporting-tag option for an internal employee: Internal_<Name>_<YYYYMM>."""
    name = (emp.get("name") or emp.get("employeeId") or "").strip()
    return f"Internal_{name}_{yyyymm}"


async def _auto_book_accruals_payroll(kase: dict, db) -> dict:
    """
    Posts ONE Zoho journal PER internal employee (mirrors the CSI accrual):
    each pay component is debited to its own Internal-* expense account and
    credited to Internal Salary Payable (statutory components: to Statutory
    Liabilities - <scheme>), with every line tagged to the
    employee's Zoho contact (customer_id) and the "Customer" reporting tag
    option "Internal_<Employee Name>_<YYYYMM>".
    """
    if get_entity_country(kase.get("entity", "")) == "NP":
        return await _auto_book_accruals_np(kase, db, internal=True)
    org_cfg = get_entity_org(kase.get("entity", ""))
    org_id  = org_cfg.get("id")
    if not org_id:
        return {"success": False, "error": f"No Zoho org ID for entity {kase.get('entity')}"}

    maps = _PAYROLL_ORG_MAP.get(org_id)
    if not maps:
        return {"success": False, "error": f"Payroll account map not configured for org {org_id}. Add it to _PAYROLL_ORG_MAP."}

    exp_map      = maps["expense_map"]
    payable_id   = maps["net_pay"]
    try:
        _yr, _mo, _cycle = _parse_period(kase.get("period", ""))
    except ValueError as e:
        return {"success": False, "error": str(e)}
    journal_date = _compute_journal_date(kase.get("period", ""))
    mmm_yy       = _period_mmm_yy(kase.get("period", ""))
    yyyymm       = f"{_yr:04d}{_mo:02d}"
    entity_code  = kase.get("entity", "HSSB")

    entities = (kase.get("parsed_data") or {}).get("entities", [])
    all_employees = [emp for ent in entities for emp in ent.get("employees", [])]
    if not all_employees:
        return {"success": False, "error": "No employees in payroll data."}

    # ── Resolve the "Customer" reporting tag (mandatory, like CSI) ────────────
    CUSTOMER_TAG = "Customer"
    try:
        tags = await fetch_reporting_tags(org_id)
    except Exception as e:
        return {"success": False, "error": f"Could not read Zoho reporting tags: {e}"}
    cust_tag = next((t for t in tags if t["tag_name"].lower() == CUSTOMER_TAG.lower()), None)
    if not cust_tag:
        return {"success": False, "error": f"Reporting tag '{CUSTOMER_TAG}' not found in Zoho."}
    tag_id = cust_tag["tag_id"]
    try:
        tag_options = await fetch_tag_options(org_id, tag_id)   # lower(name) -> option_id
    except Exception as e:
        return {"success": False, "error": f"Could not read Customer tag options: {e}"}

    try:
        contacts = await fetch_contacts(org_id)   # lower(name) -> contact_id
    except Exception as e:
        return {"success": False, "error": f"Could not read Zoho contacts: {e}"}

    # Pre-resolve a Zoho contact (employee) and a per-employee Customer tag
    # option BEFORE posting anything. If any can't be resolved, post nothing.
    errors = []
    for emp in all_employees:
        cons = (emp.get("name") or emp.get("employeeId") or "").strip()
        if not cons:
            errors.append(f"employee {emp.get('employeeId','?')}: missing name for Contact")
            continue
        if cons.lower() not in contacts:
            try:
                contacts[cons.lower()] = await create_contact(org_id, cons, "vendor")
            except Exception as e:
                errors.append(f"contact '{cons}': {e}")
        opt = _payroll_tag_option(emp, yyyymm)
        if opt.lower() not in tag_options:
            try:
                tag_options[opt.lower()] = await create_tag_option(org_id, tag_id, opt)
            except Exception as e:
                errors.append(f"reporting tag '{opt}': {e}")
    if errors:
        return {"success": False, "error": "Pre-resolution failed (nothing posted): " + "; ".join(errors[:6])}

    # ── Post one balanced JV per employee, with Contact + Customer tag ────────
    journal_ids, failed, skipped = [], [], 0
    for emp in all_employees:
        cons       = (emp.get("name") or emp.get("employeeId") or "").strip()
        contact_id = contacts.get(cons.lower())
        option_id  = tag_options.get(_payroll_tag_option(emp, yyyymm).lower())
        line_tags  = [{"tag_id": tag_id, "tag_option_id": option_id}]
        desc       = f"{entity_code}_Salary_Internal_{cons.replace(' ', '_')}_{mmm_yy}"

        line_items, unmapped = _accrual_lines(
            _payroll_components(emp), exp_map, payable_id, maps["statutory"],
            {"description": desc, "customer_id": contact_id, "tags": line_tags},
        )
        skipped += len(unmapped)

        if not line_items:
            continue
        try:
            journal = await post_journal_entry(org_id, {
                "journal_date":     journal_date,
                "reference_number": f"ACCR-{kase['period']}-{kase['entity']}-{emp.get('employeeId', '')}-{str(kase['id'])[-8:]}",
                "notes": f"Payroll Accrual – {kase.get('period')} – Internal – {cons} – Ref: {kase['reference']}",
                "line_items": line_items,
            })
            jid = journal.get("journal_id")
            if jid:
                journal_ids.append(jid)
        except Exception as e:
            failed.append({"employee": cons, "error": str(e)})

    if not journal_ids:
        first = failed[0] if failed else "none"
        return {"success": False, "skipped": skipped,
                "error": f"No accrual journals posted (skipped components: {skipped}). First failure: {first}"}

    db.from_("payroll_cases").update({
        "zoho_org_id":      org_id,
        "zoho_journal_ids": journal_ids,
    }).eq("id", kase["id"]).execute()
    return {"success": len(failed) == 0, "journal_ids": journal_ids,
            "posted": len(journal_ids), "failed": failed, "skipped": skipped}


# ─── Payroll payment booking ──────────────────────────────────────────────────

async def _auto_book_payment_payroll(kase: dict, db) -> dict:
    """
    Posts ONE Zoho expense PER internal employee (mirrors the CSI payment):
    DR Internal Salary Payable / CR Bank for the employee's net salary, tagged
    to the employee's Vendor contact. Statutory liabilities stay accrued and are
    cleared by the statutory workflow (statutory.py).
    Uses payment_date (actual payment date) NOT the period cycle date.
    """
    org_cfg = get_entity_org(kase.get("entity", ""))
    org_id  = org_cfg.get("id") or kase.get("zoho_org_id")
    if not org_id:
        return {"success": False, "error": f"No Zoho org ID for entity {kase.get('entity')}"}

    if get_entity_country(kase.get("entity", "")) == "NP":
        np_ids, err = await _np_accounts(org_id, ("payable", "bank"))
        if err:
            return {"success": False, "error": err}
        maps = {"net_pay": np_ids["payable"], "bank": np_ids["bank"]}
    else:
        maps = _PAYROLL_ORG_MAP.get(org_id)
    if not maps:
        return {"success": False, "error": f"Payroll account map not configured for org {org_id}."}

    payable_id = maps["net_pay"]
    bank_id    = maps["bank"]
    payment_date = (
        kase.get("payment_date")
        or (kase.get("payment_approved_at") or _now())[:10]
    )
    mmm_yy      = _period_mmm_yy(kase.get("period", ""))
    entity_code = kase.get("entity", "HSSB")

    # Build per-employee payment rows (net salary).
    entities = (kase.get("parsed_data") or {}).get("entities", [])
    payment_rows = []  # (amount, description, reference, vendor_name)
    for ent in entities:
        for emp in ent.get("employees", []):
            amount = _round2(emp.get("netSalary", 0))
            if amount <= 0:
                continue
            cons = (emp.get("name") or emp.get("employeeId") or "").strip()
            desc = f"{entity_code}_Salary_Internal_{cons.replace(' ', '_')}_{mmm_yy}"
            ref  = f"PMT-{kase['period']}-{kase['entity']}-{emp.get('employeeId', '')}-{str(kase['id'])[-8:]}"
            payment_rows.append((amount, desc, ref, cons))

    if not payment_rows:
        return {"success": False, "error": "No payment rows found (no employees with net salary > 0)."}

    # Resolve a Vendor contact for every row — the SAME contact the accrual
    # tagged — creating any that are missing. Mandatory: if any can't resolve,
    # post nothing.
    try:
        contacts = await fetch_contacts(org_id)
    except Exception as e:
        return {"success": False, "error": f"Could not read Zoho contacts: {e}"}
    vendor_errs = []
    for _amt, _desc, _ref, vendor_name in payment_rows:
        if not vendor_name:
            vendor_errs.append("a payroll row has no name for the Vendor")
            continue
        if vendor_name.lower() not in contacts:
            try:
                contacts[vendor_name.lower()] = await create_contact(org_id, vendor_name, "vendor")
            except Exception as e:
                vendor_errs.append(f"vendor '{vendor_name}': {e}")
    if vendor_errs:
        return {"success": False, "error": "Vendor resolution failed (nothing posted): " + "; ".join(vendor_errs[:6])}

    results = []
    for amount, description, reference, vendor_name in payment_rows:
        vendor_id = contacts.get(vendor_name.lower())
        if not vendor_id:
            results.append({"ref": reference, "error": f"no vendor_id for '{vendor_name}'", "success": False})
            continue
        try:
            expense = await create_expense(org_id, {
                "account_id":              payable_id,
                "paid_through_account_id": bank_id,
                "vendor_id":               vendor_id,
                "date":                    payment_date,
                "amount":                  amount,
                "description":             description,
                "reference_number":        reference,
                "currency_code":           get_entity_currency(kase.get("entity", "")),
                "exchange_rate":           1,
                "is_billable":             False,
            })
            results.append({"ref": reference, "expense_id": expense.get("expense_id"), "success": True})
        except Exception as e:
            results.append({"ref": reference, "error": str(e), "success": False})

    posted  = [r for r in results if r["success"]]
    failed  = [r for r in results if not r["success"]]
    exp_ids = [r["expense_id"] for r in posted if r.get("expense_id")]

    if not posted:
        return {"success": False, "error": f"All {len(results)} payment entries failed. First: {results[0].get('error')}", "results": results}

    existing = kase.get("zoho_journal_ids") or []
    db.from_("payroll_cases").update({
        "zoho_org_id":      org_id,
        "zoho_journal_ids": existing + exp_ids,
        "zoho_posted_at":   _now(),
        "status":           "zoho_posted",
    }).eq("id", kase["id"]).execute()
    _record_journal_post(
        db, kase, org_id=org_id, journal_id=(exp_ids[0] if exp_ids else None),
        journal_date=payment_date, posted_count=len(posted),
        posted_by_name=kase.get("payment_approved_by") or "",
    )
    return {"success": len(failed) == 0, "posted": len(posted), "failed": len(failed), "expense_ids": exp_ids, "results": results}


# ─── Client type (APC / CC) ──────────────────────────────────────────────────
# Settings → Client Document Profiles is the source of truth for whether a
# client is APC (advance paying) or CC (credit). HexaFlow's per-consultant
# client_type is the fallback for a client with no profile (or no type set on
# it), then CC. Decides the APC-/CC- expense accounts and whether revenue is
# accrued (APC clients are billed in advance, so they never are).

_ENTITY_PROFILE_ALIASES = {"HEDU": "KISB", "KISB": "HEDU"}


def _profile_client_types(db, entity: str) -> dict:
    """lower(client_name_csi) → 'APC' | 'CC' from active profiles. A profile
    for the case's own entity wins over one for another entity; a name that
    only other entities define, with conflicting types, is left out (falls
    back to HexaFlow) rather than guessed."""
    if db is None:
        return {}
    try:
        rows = db.from_("client_document_profiles").select("*").execute().data or []
    except Exception:
        return {}
    ent = (entity or "").upper()
    own_entities = {ent, _ENTITY_PROFILE_ALIASES.get(ent, ent)}
    own, other = {}, {}
    for r in (rows if isinstance(rows, list) else []):
        if not isinstance(r, dict):
            continue
        ctype = (r.get("client_type") or "").strip().upper()
        name = (r.get("client_name_csi") or "").strip().lower()
        if r.get("effective_to") is not None or ctype not in ("APC", "CC") or not name:
            continue
        bucket = own if (r.get("entity") or "").upper() in own_entities else other
        bucket.setdefault(name, set()).add(ctype)
    out = {n: t.pop() for n, t in other.items() if len(t) == 1}
    out.update({n: t.pop() for n, t in own.items() if len(t) == 1})
    return out


def _with_client_types(employees: list, db, entity: str) -> list:
    """Copies of the employee dicts with clientType resolved — Settings →
    Client Document Profiles first, then what the pay data says — and
    clientTypeSource recorded for the audit trail. A client neither names
    stays clientType '' (source 'unset'); the accruals refuse it rather than
    book it as CC, which is how every APC client's COGS ended up under CC
    (finance, 2026-12-17).

    Cases built before that fix stored CC whenever HexaFlow or the file was
    silent, so a CC in their data isn't trusted; they are recognised by the
    missing socsoLindungSent key, which every newer case carries."""
    profiles = _profile_client_types(db, entity)
    out = []
    for emp in employees:
        client = (emp.get("costCentre") or "").strip().lower()
        if client in profiles:
            out.append({**emp, "clientType": profiles[client], "clientTypeSource": "profile"})
            continue
        ctype = (emp.get("clientType") or "").strip().upper()
        if ctype == "CC" and "socsoLindungSent" not in emp:
            ctype = ""                       # legacy default, not a real answer
        if ctype in ("APC", "CC"):
            out.append({**emp, "clientType": ctype, "clientTypeSource": "pay data"})
        else:
            out.append({**emp, "clientType": "", "clientTypeSource": "unset"})
    return out


def _client_type_problem(employees: list) -> str | None:
    """Refusal text when any client has no APC/CC type (see _with_client_types)."""
    unset = sorted({(e.get("costCentre") or "").strip() or "(no client)"
                    for e in employees if e.get("clientType") not in ("APC", "CC")})
    if not unset:
        return None
    return ("APC/CC client type not set for " + ", ".join(unset) + " — set Client Type in "
            "Settings → Client Document Profiles (or have HexaFlow send client_type), then retry. "
            "Nothing posted.")


def _lindung_problem(kase: dict, employees: list) -> str | None:
    """Malaysia: refusal text when SOCSO-covered consultants came without
    E-SOCSO Lindung 24 Jam. It is deducted from their pay, so booking without
    it leaves the COGS accrual short (finance, 2026-12-17)."""
    if get_entity_country(kase.get("entity", "")) != "MY":
        return None
    missing = [e for e in employees
               if float(e.get("socsoEmployee") or 0) > 0
               and not e.get("socsoLindungSent") and not float(e.get("socsoLindung") or 0)]
    if not missing:
        return None
    names = ", ".join(sorted({(e.get("name") or e.get("employeeId") or "?") for e in missing})[:5])
    return (f"SOCSO Lindung 24 Jam missing for {len(missing)} SOCSO-covered consultant(s) (e.g. {names}) — "
            "HexaFlow must send socso_lindung per consultant (the CSI file: the 'SOCSO Lindung 24 Jam' "
            "column). Re-push or re-upload the run, then retry. Nothing posted.")


# ─── Auto accrual booking (Step 2 → 3) ───────────────────────────────────────

async def _auto_book_accruals(kase: dict, db) -> dict:
    """
    Posts ONE Zoho journal PER consultant. DR: APC-/CC- expense per component.
    CR: Consultant Salary Payable for salary components, Statutory Liabilities
    - <scheme> for statutory ones (see _CSI_ACCOUNTS / _accrual_lines).
    Returns {"success": bool, "journal_ids": list, "error": str|None, "skipped": int}
    """
    if get_entity_country(kase.get("entity", "")) == "NP":
        return await _auto_book_accruals_np(kase, db, internal=False)
    if get_entity_country(kase.get("entity", "")) == "ID":
        return await _auto_book_accruals_id(kase, db)
    org_cfg = get_entity_org(kase.get("entity", ""))
    org_id  = org_cfg.get("id")
    if not org_id:
        return {"success": False, "error": f"No Zoho org ID for entity {kase.get('entity')}"}

    try:
        journal_date = _accrual_date(kase)
    except ValueError as e:
        return {"success": False, "error": str(e)}
    mmm_yy       = _period_mmm_yy(kase.get("period", ""))
    entity_code  = kase.get("entity", "HSSB")

    accts = _CSI_ACCOUNTS.get(org_id)
    if not accts:
        return {"success": False, "error": f"CSI account map not configured for org {org_id}. Add it to _CSI_ACCOUNTS."}

    if org_id == _HSPL_ORG:
        try:
            yr, mo, _cycle = _parse_period(kase.get("period", ""))
        except ValueError as e:
            return {"success": False, "error": str(e)}
        if (yr, mo) < _HSPL_APEX_COA_FROM:
            return {"success": True, "manual": True, "journal_ids": [], "posted": 0,
                    "note": "HSPL accruals before January 2027 are booked manually by Finance on the "
                            "old chart of accounts — APEX posts none (Finance, 2026-12-21)."}

    entities = (kase.get("parsed_data") or {}).get("entities", [])
    all_employees = _with_client_types([
        {**emp, "entityName": ent["sheetName"]}
        for ent in entities for emp in ent.get("employees", [])
    ], db, kase.get("entity", ""))
    problem = _client_type_problem(all_employees) or _lindung_problem(kase, all_employees)
    if problem:
        return {"success": False, "error": problem}

    # Every non-zero component must have both accounts mapped for this org —
    # otherwise that cost would silently drop out of the accrual. Post nothing.
    unmapped = sorted({
        f"{'apc' if e['clientType'] == 'APC' else 'cc'}.{k}"
        for e in all_employees for k, amt in _csi_components(e) if amt > 0
        if not accts["apc" if e["clientType"] == "APC" else "cc"].get(k)
        or (k in _STATUTORY_COMPONENTS and not accts["statutory"].get(k))
    } | {
        f"{'apc' if e['clientType'] == 'APC' else 'cc'}.aws"
        for e in all_employees if str(e.get("employeeId") or e.get("name") or "?") in _aws_differences([e])
        if not accts["apc" if e["clientType"] == "APC" else "cc"].get("aws")
    })
    if unmapped:
        names = ", ".join(u + (" (13th Month Salary)" if u.endswith(".aws") else "") for u in unmapped)
        return {"success": False, "error": f"No Zoho account mapped for {names} in "
                f"{kase.get('entity')} — add it to _CSI_ACCOUNTS (nothing posted)."}

    # 13th month paid this month: the figures must fit the run, and any
    # difference from the provision waits for Finance's review.
    aws_by_emp = {id(e): _aws_payout(e, _csi_components(e)) for e in all_employees}
    aws_problems = [f"{e.get('name') or e.get('employeeId')}: {a['problem']}"
                    for e in all_employees for a in [aws_by_emp[id(e)]] if a and a["problem"]]
    if aws_problems:
        return {"success": False, "error": "; ".join(aws_problems[:6]) + ". Nothing posted."}
    review, diffs = _aws_review_problem(kase, all_employees, db)
    if review:
        return {"success": False, "error": review, "aws_review": diffs}

    # ── Resolve the "Customer" reporting tag and Zoho contacts (mandatory) ────
    CUSTOMER_TAG = "Customer"
    try:
        tags = await fetch_reporting_tags(org_id)
    except Exception as e:
        return {"success": False, "error": f"Could not read Zoho reporting tags: {e}"}
    cust_tag = next((t for t in tags if t["tag_name"].lower() == CUSTOMER_TAG.lower()), None)
    if not cust_tag:
        return {"success": False, "error": f"Reporting tag '{CUSTOMER_TAG}' not found in Zoho."}
    tag_id = cust_tag["tag_id"]
    try:
        tag_options = await fetch_tag_options(org_id, tag_id)   # lower(client) -> tag_option_id
    except Exception as e:
        return {"success": False, "error": f"Could not read Customer tag options: {e}"}

    try:
        contacts = await fetch_contacts(org_id)   # lower(name) -> contact_id
    except Exception as e:
        return {"success": False, "error": f"Could not read Zoho contacts: {e}"}

    # Pre-resolve a contact (consultant) and a Customer tag option (client) for
    # every consultant — creating any that are missing — BEFORE posting anything.
    # If any can't be resolved, abort and post nothing (tagging is mandatory).
    errors, missing_clients, create_errs = [], set(), []
    for emp in all_employees:
        cons   = (emp.get("name") or emp.get("employeeId") or "").strip()
        client = (emp.get("costCentre") or "").strip()
        if not cons:
            errors.append(f"employee {emp.get('employeeId','?')}: missing name for Contact")
            continue
        if not client:
            errors.append(f"{cons}: missing client/cost centre for Customer tag")
            continue
        if cons.lower() not in contacts:
            try:
                contacts[cons.lower()] = await create_contact(org_id, cons, "vendor")
            except Exception as e:
                errors.append(f"contact '{cons}': {e}")
        if client.lower() not in tag_options:
            try:
                tag_options[client.lower()] = await create_tag_option(org_id, tag_id, client)
            except Exception as e:
                if client not in missing_clients:
                    create_errs.append(f"{client}: {e}")
                missing_clients.add(client)
    if missing_clients:
        errors.append(
            "could not auto-create Customer option(s) [" + " || ".join(create_errs[:3]) + "]. "
            "Add manually under Zoho → Settings → Reporting Tags → Customer: " + ", ".join(sorted(missing_clients)))
    if errors:
        return {"success": False, "error": "Pre-resolution failed (nothing posted): " + "; ".join(errors[:6])}

    # ── Post one balanced JV per consultant, with Contact + Customer tag ──────
    journal_ids, failed, skipped = [], [], 0
    for emp in all_employees:
        is_apc     = (emp.get("clientType") or "CC").upper() == "APC"
        cons       = (emp.get("name") or emp.get("employeeId") or "").strip()
        client     = (emp.get("costCentre") or "").strip()
        contact_id = contacts.get(cons.lower())
        option_id  = tag_options.get(client.lower())
        desc       = f"{entity_code}_CSI_{client}_{cons}_{mmm_yy}"
        line_tags  = [{"tag_id": tag_id, "tag_option_id": option_id}]

        line_items, unmapped = _accrual_lines(
            _csi_components(emp), accts["apc" if is_apc else "cc"], accts["payable"], accts["statutory"],
            {"description": desc, "customer_id": contact_id, "tags": line_tags},
            aws=aws_by_emp.get(id(emp)),
        )
        skipped += len(unmapped)

        if not line_items:
            continue
        try:
            journal = await post_journal_entry(org_id, {
                "journal_date":     journal_date,
                "reference_number": f"ACCR-{kase['period']}-{kase['entity']}-{emp.get('employeeId', '')}-{str(kase['id'])[-8:]}",
                "notes": f"CSI Payroll Accrual – {kase.get('period')} – {client} – {cons} – Ref: {kase['reference']}",
                "line_items": line_items,
            })
            jid = journal.get("journal_id")
            if jid:
                journal_ids.append(jid)
        except Exception as e:
            failed.append({"consultant": cons, "error": str(e)})

    if not journal_ids:
        first = failed[0] if failed else "none"
        return {"success": False, "skipped": skipped,
                "error": f"No accrual journals posted (skipped components: {skipped}). First failure: {first}"}

    db.from_("payroll_cases").update({
        "zoho_org_id":      org_id,
        "zoho_journal_ids": journal_ids,
    }).eq("id", kase["id"]).execute()
    return {"success": len(failed) == 0, "journal_ids": journal_ids,
            "posted": len(journal_ids), "failed": failed, "skipped": skipped,
            "journal_date": journal_date,
            "client_types": {(e.get("costCentre") or ""): f"{e['clientType']} ({e['clientTypeSource']})"
                             for e in all_employees}}


# ─── Revenue accrual (7th / 15th payouts, non-APC clients) ───────────────────
# Finance (APEX Accounting Journal Issues – MY, 2026-12-17): 25th and EOM
# clients are invoiced by month end and APC clients are billed in advance, so
# only the 7th (and 15th) payouts accrue revenue — the PDF's original rule,
# replacing the every-payout accrual of 2026-10-02. Dated like the cost
# accrual (the period month's last day): DR Work In Progress_Sales / CR EOR
# revenue, per client, amount = total billing before SST. Finance's invoice
# (DR AR / CR WIP) clears the WIP, so the app posts no reversal.
#
# The revenue is booked in the entity that INVOICES the client (Settings →
# Client Document Profiles → Invoicing From), not the cost entity in the
# CSI's first column: HCSSB and Datacrats consultants mostly work for clients
# HSSB or Karya Indah invoice. No profile → the cost entity, as before.
_REVENUE_ACCRUAL_CYCLES = {"7TH", "15TH"}

_REVENUE_ACCOUNTS: dict = {
    "762447369": {  # HSSB
        "wip":     "2877958000000096447",  # HSSB-009  Work In Progress_Sales
        "revenue": "2877958000006986298",  # Hx-4000   Employer of Record Services (EOR)
    },
    "897668064": {  # HCSSB
        "wip":     "7046319000000758002",  # Work In Progress_Sales
        "revenue": "7046319000000462196",  # 1.6.2  Credit Clients - Revenue
    },
    "761483650": {  # HEDU
        "wip":     "2866569000003949003",  # Work In Progress_Sales
        "revenue": "2866569000002636083",  # Credit Clients - Revenue
    },
    "853265884": {  # DATACRATS
        "wip":     "5216911000000402002",  # Work In Progress_Sales
        "revenue": "5216911000000402010",  # 1.6.2  Credit Clients - Revenue (under 1.6 EOR - Revenue)
    },
    "768663054": {  # HCI — WIP created 2026-10-02
        "wip":     "2981447000004791002",  # Work In Progress_Sales
        "revenue": "2981447000004015579",  # 1.6.2  Credit Clients - Revenue
    },
    "753289306": {  # HSPL — WIP created 2026-10-02
        "wip":     "2725179000005892002",  # Work In Progress_Sales
        "revenue": "2725179000005306610",  # 1.6.2  Credit Clients - Revenue
    },
    "768663052": {  # HMCL — WIP created 2026-10-02
        "wip":     "2981047000003231002",  # Work In Progress_Sales
        "revenue": "2981047000002801584",  # 1.6.2  Credit Clients - Revenue
    },
}


def _payout_cycle(kase: dict) -> str:
    """'7TH' | '25TH' | 'EOM' | '15TH'. APEX/HexaFlow cases carry cycle_code in
    parsed_data (their period is plain YYYY-MM); manual uploads encode it in
    the period ('202608-7th')."""
    code = ((kase.get("parsed_data") or {}).get("cycle_code") or "").strip().upper()
    if code:
        return code
    try:
        return _parse_period(kase.get("period", ""))[2].upper()
    except ValueError:
        return ""


def _revenue_accrual_by_client(employees: list) -> dict:
    """client (cost centre) → total billing before SST, non-APC consultants only."""
    totals: dict = {}
    for emp in employees:
        if (emp.get("clientType") or "CC").upper() == "APC":
            continue
        amount = float(emp.get("totalBilling") or 0)
        if amount <= 0:
            continue
        client = (emp.get("costCentre") or "").strip()
        totals[client] = totals.get(client, 0.0) + amount
    return {c: _round2(a) for c, a in totals.items()}


def _norm_entity_name(text: str) -> str:
    return _re.sub(r"[^a-z0-9]", "", (text or "").lower())


def _entity_from_invoicing(text: str) -> str | None:
    """'Hexamatics Servcomm Sdn Bhd' | 'HSSB' | 'KISB' … → ORGS entity code."""
    t = _norm_entity_name(text)
    if not t:
        return None
    for code, org in ORGS.items():
        if t in (_norm_entity_name(code), _norm_entity_name(org.get("name", ""))):
            return code
    alias = _ENTITY_PROFILE_ALIASES.get((text or "").strip().upper())   # KISB → HEDU
    return alias if alias in ORGS else None


def _revenue_entities(db, case_entity: str, clients) -> tuple[dict, list]:
    """client → entity code its revenue is booked in, from the active
    profiles' Invoicing From (a profile of the case's own entity wins). A
    client with no Invoicing From stays with the case's entity. Returns
    (mapping, problems) — a problem for any Invoicing From that names no
    known entity, or profiles that disagree."""
    rows = []
    if db is not None:
        try:
            rows = db.from_("client_document_profiles").select("*").execute().data or []
        except Exception:
            rows = []
    ent = (case_entity or "").upper()
    own_entities = {ent, _ENTITY_PROFILE_ALIASES.get(ent, ent)}
    own, other = {}, {}
    for r in (rows if isinstance(rows, list) else []):
        if not isinstance(r, dict) or r.get("effective_to") is not None:
            continue
        name = (r.get("client_name_csi") or "").strip().lower()
        inv = (r.get("invoicing_from") or "").strip()
        if not name or not inv:
            continue
        bucket = own if (r.get("entity") or "").upper() in own_entities else other
        bucket.setdefault(name, set()).add(inv)
    out, problems = {}, []
    for client in clients:
        invs = own.get(client.lower()) or other.get(client.lower()) or set()
        codes = {_entity_from_invoicing(i) for i in invs}
        if not invs:
            out[client] = case_entity
        elif None in codes:
            problems.append(f"{client}: Invoicing From '{' / '.join(sorted(invs))}' is not a known entity")
        elif len(codes) > 1:
            problems.append(f"{client}: profiles disagree on Invoicing From ({', '.join(sorted(codes))})")
        else:
            code = codes.pop()
            # Same org as the case → keep the case's own spelling (e.g. "Datacrats").
            out[client] = case_entity if code == ent or get_entity_org(code) == get_entity_org(ent) else code
    return out, problems


async def _auto_book_revenue_accrual(kase: dict, db, already_posted: set = frozenset(),
                                     posted_people: set = frozenset()) -> dict:
    """One journal per non-APC client of a 7th/15th-payout CSI case, dated
    like the cost accrual (_accrual_date), in the entity that invoices the
    client (_revenue_entities). already_posted: clients booked by an earlier
    (partially failed) attempt — skipped so a retry never double-posts.
    Returns {"success", "not_applicable"?, "journal_ids", "posted_clients",
    "failed", "error"?}."""
    if kase.get("type", "CSI") != "CSI":
        return {"success": True, "not_applicable": True}
    if get_entity_country(kase.get("entity", "")) == "NP":
        # HNPL invoices in the same month — no revenue accrual (finance, 2026-10-27).
        return {"success": True, "not_applicable": True}
    if get_entity_country(kase.get("entity", "")) == "ID":
        if not ID_REVENUE_ACCRUAL_ON:
            return {"success": True, "not_applicable": True,
                    "note": "PTHIT revenue accrual is off (26 Dec 2026) — APEX posts cost of sales only."}
        return await _auto_book_revenue_accrual_id(kase, db, already_posted, posted_people)

    cycle = _payout_cycle(kase) or "EOM"
    if cycle not in _REVENUE_ACCRUAL_CYCLES:
        return {"success": True, "not_applicable": True, "cycle": cycle,
                "note": f"{cycle} payout — invoiced by month end, no revenue accrual."}
    if not get_entity_org(kase.get("entity", "")).get("id"):
        return {"success": False, "error": f"No Zoho org ID for entity {kase.get('entity')}"}
    try:
        journal_date = _accrual_date(kase)
    except ValueError as e:
        return {"success": False, "error": str(e)}

    employees = _with_client_types(
        [emp for ent in (kase.get("parsed_data") or {}).get("entities", [])
         for emp in ent.get("employees", [])], db, kase.get("entity", ""))
    problem = _client_type_problem(employees)
    if problem:
        return {"success": False, "error": problem}
    by_client = {c: a for c, a in _revenue_accrual_by_client(employees).items()
                 if c not in already_posted}
    if not by_client:
        return {"success": True, "posted": 0, "journal_ids": [], "posted_clients": [], "failed": [],
                "note": "Nothing (left) to accrue."}
    if "" in by_client:
        return {"success": False, "error": "Consultant(s) with billing but no client/cost centre — cannot tag revenue."}

    rev_entity, problems = _revenue_entities(db, kase.get("entity", ""), by_client)
    if problems:
        return {"success": False, "error": "Revenue entity not resolved (nothing posted): " + "; ".join(problems[:6])}

    # Check every revenue entity's org and accounts before posting anything.
    targets: dict = {}          # entity code → {"org_id", "accts", "clients": {client: amount}}
    for client, amount in by_client.items():
        code = rev_entity[client]
        org_id = get_entity_org(code).get("id")
        accts = _REVENUE_ACCOUNTS.get(org_id or "") or {}
        if not org_id or not accts.get("wip") or not accts.get("revenue"):
            return {"success": False, "error": f"{client}: revenue entity {code} has no Zoho org or no "
                    "Work In Progress_Sales / EOR revenue account in _REVENUE_ACCOUNTS (nothing posted)."}
        targets.setdefault(code, {"org_id": org_id, "accts": accts, "clients": {}})["clients"][client] = amount

    # Customer reporting tag per client, mandatory like the cost accrual.
    try:
        for t in targets.values():
            tags = await fetch_reporting_tags(t["org_id"])
            cust_tag = next((x for x in tags if x["tag_name"].lower() == "customer"), None)
            if not cust_tag:
                raise RuntimeError(f"Reporting tag 'Customer' not found in Zoho org {t['org_id']}.")
            t["tag_id"] = cust_tag["tag_id"]
            t["tag_options"] = await fetch_tag_options(t["org_id"], t["tag_id"])
            for client in t["clients"]:
                if client.lower() not in t["tag_options"]:
                    t["tag_options"][client.lower()] = await create_tag_option(t["org_id"], t["tag_id"], client)
    except Exception as e:
        return {"success": False, "error": f"Customer tag resolution failed (nothing posted): {e}"}

    case_org = get_entity_org(kase.get("entity", "")).get("id")
    mmm_yy   = _period_mmm_yy(kase.get("period", ""))
    journal_ids, cross_org, posted_clients, failed = [], [], [], []
    n = 0
    for code, t in sorted(targets.items()):
        for client, amount in sorted(t["clients"].items()):
            n += 1
            extra = {"description": f"{code}_EOR_Revenue_Accrual_{client}_{mmm_yy}",
                     "tags": [{"tag_id": t["tag_id"], "tag_option_id": t["tag_options"][client.lower()]}]}
            cost_note = "" if t["org_id"] == case_org else f" – cost entity {kase.get('entity')}"
            try:
                journal = await post_journal_entry(t["org_id"], {
                    "journal_date":     journal_date,
                    "reference_number": f"REVACCR-{kase['period']}-{code}-{n:03d}-{str(kase['id'])[-8:]}",
                    "notes": f"Revenue Accrual ({cycle} payout) – {kase.get('period')} – {client}{cost_note} – "
                             f"Ref: {kase['reference']}",
                    "line_items": [
                        {"account_id": t["accts"]["wip"],     "debit_or_credit": "debit",  "amount": amount, **extra},
                        {"account_id": t["accts"]["revenue"], "debit_or_credit": "credit", "amount": amount, **extra},
                    ],
                })
                jid = journal.get("journal_id")
                if jid:
                    if t["org_id"] == case_org:
                        journal_ids.append(jid)
                    else:
                        cross_org.append({"org_id": t["org_id"], "entity": code, "journal_id": jid})
                    posted_clients.append(client)
            except Exception as e:
                failed.append({"client": client, "entity": code, "error": str(e)})

    if journal_ids or cross_org:
        # Append (the cost accrual has just written zoho_journal_ids) so case
        # deletion also removes the revenue journals. Journals in another
        # entity's org go to parsed_data.crossOrgJournals, which carries the org.
        fresh = (db.from_("payroll_cases").select("zoho_journal_ids,parsed_data")
                 .eq("id", kase["id"]).single().execute().data or {})
        update = {}
        if journal_ids:
            update.update({"zoho_org_id": case_org,
                           "zoho_journal_ids": (fresh.get("zoho_journal_ids") or []) + journal_ids})
        if cross_org:
            pd = fresh.get("parsed_data") or {}
            update["parsed_data"] = {**pd, "crossOrgJournals": (pd.get("crossOrgJournals") or []) + cross_org}
        db.from_("payroll_cases").update(update).eq("id", kase["id"]).execute()
    if failed and not posted_clients:
        return {"success": False, "failed": failed, "posted_clients": [],
                "error": f"No revenue accrual journals posted. First failure: {failed[0]}"}
    return {"success": not failed, "journal_ids": journal_ids + [j["journal_id"] for j in cross_org],
            "cross_org_journals": cross_org, "posted": len(posted_clients),
            "posted_clients": posted_clients, "journal_date": journal_date, "cycle": cycle,
            "revenue_entities": {c: rev_entity[c] for c in by_client},
            "failed": failed, "total": _round2(sum(by_client.values())),
            **({"error": f"{len(failed)} client journal(s) failed: {failed[0]}"} if failed else {})}


# ─── Auto payment booking (Step 6) ───────────────────────────────────────────

async def _auto_book_payment(kase: dict, db) -> dict:
    """
    Posts ONE Zoho expense per consultant: DR Consultant Salary Payable / CR bank
    (Net Salary). Statutory liabilities are cleared by statutory.py.
    """
    if get_entity_country(kase.get("entity", "")) == "ID":
        return await _auto_book_payment_id(kase, db)
    org_cfg = get_entity_org(kase.get("entity", ""))
    org_id  = org_cfg.get("id") or kase.get("zoho_org_id")
    if not org_id:
        return {"success": False, "error": f"No Zoho org ID for entity {kase.get('entity')}"}

    # Use actual payment date (from bank upload / payment approval), NOT period cycle date
    payment_date = (
        kase.get("payment_date")               # date set at upload
        or (kase.get("payment_approved_at") or _now())[:10]  # date payment was approved
    )
    mmm_yy      = _period_mmm_yy(kase.get("period", ""))
    entity_code = kase.get("entity", "HSSB")

    if get_entity_country(kase.get("entity", "")) == "NP":
        np_ids, err = await _np_accounts(org_id, ("payable", "bank"))
        if err:
            return {"success": False, "error": err}
        accts = {"payable": np_ids["payable"], "bank": np_ids["bank"]}
    else:
        accts = _CSI_ACCOUNTS.get(org_id)
    if not accts:
        return {"success": False, "error": f"CSI account map not configured for org {org_id}. Add it to _CSI_ACCOUNTS."}
    payable_id, bank_id = accts["payable"], accts["bank"]

    # Build payment rows from parsed employee data.
    # Description matches accrual format exactly: {entity_code}_CSI_{costCentre}_{name}_{mmm_yy}
    check = kase.get("check_data") or {}
    excluded_ids: set[str] = set()
    for fl in (check.get("excludedNoFavourite") or []):
        excluded_ids.add(str(fl.get("employeeId", "")))
    for fl in (check.get("excludedDocGate") or []):
        excluded_ids.add(str(fl.get("employeeId", "")))
    for fl in (check.get("idConflicts") or []):
        excluded_ids.add(str(fl.get("csiEmployeeId", "")))
    for fl in (check.get("excludedMissing") or []):
        excluded_ids.add(str(fl.get("employeeId", "")))
    # PH/SG/MM files leave out consultants with no bank account at all (MY
    # keeps them in its file as unmatched rows), so they aren't paid either.
    for fl in (check.get("excludedNoBank") or []):
        excluded_ids.add(str(fl.get("employeeId", "")))

    payment_rows = []  # list of (amount, description, reference, vendor_name)
    entities = (kase.get("parsed_data") or {}).get("entities", [])
    for ent in entities:
        for emp in ent.get("employees", []):
            if str(emp.get("employeeId", "")) in excluded_ids:
                continue
            amount = _round2(emp.get("netSalary", 0))
            if amount <= 0:
                continue
            vendor_name = (emp.get("name") or emp.get("employeeId") or "").strip()
            cust = (emp.get("costCentre") or "").replace(" ", "_")
            cons = (emp.get("name") or emp.get("employeeId", "")).replace(" ", "_")
            desc = f"{entity_code}_CSI_{cust}_{cons}_{mmm_yy}"
            ref  = f"PMT-{kase['period']}-{kase['entity']}-{emp.get('employeeId', '')}-{str(kase['id'])[-8:]}"
            payment_rows.append((amount, desc, ref, vendor_name))

    if not payment_rows:
        return {"success": False, "error": "No payment rows found (bank file empty and no employees with net salary > 0)"}

    # Resolve a Zoho Vendor (the consultant) for every row — the SAME contact the
    # accrual journal tags (created as a "vendor"), creating any that are missing.
    # Vendor tagging is MANDATORY: if any can't be resolved, post nothing.
    try:
        contacts = await fetch_contacts(org_id)   # lower(name) -> contact_id
    except Exception as e:
        return {"success": False, "error": f"Could not read Zoho contacts: {e}"}
    vendor_errs = []
    for _amt, _desc, _ref, vendor_name in payment_rows:
        if not vendor_name:
            vendor_errs.append("a consultant row has no name for the Vendor")
            continue
        if vendor_name.lower() not in contacts:
            try:
                contacts[vendor_name.lower()] = await create_contact(org_id, vendor_name, "vendor")
            except Exception as e:
                vendor_errs.append(f"vendor '{vendor_name}': {e}")
    if vendor_errs:
        return {"success": False, "error": "Vendor resolution failed (nothing posted): " + "; ".join(vendor_errs[:6])}

    # Post ONE expense per consultant row (not a JV), tagged to the Vendor.
    results = []
    for amount, description, reference, vendor_name in payment_rows:
        vendor_id = contacts.get(vendor_name.lower())
        if not vendor_id:
            results.append({"ref": reference, "error": f"no vendor_id for '{vendor_name}'", "success": False})
            continue
        try:
            expense = await create_expense(org_id, {
                "account_id":              payable_id,
                "paid_through_account_id": bank_id,
                "vendor_id":               vendor_id,
                "date":                    payment_date,
                "amount":                  amount,
                "description":             description,
                "reference_number":        reference,
                "currency_code":           get_entity_currency(kase.get("entity", "")),
                "exchange_rate":           1,
                "is_billable":             False,
            })
            results.append({"ref": reference, "expense_id": expense.get("expense_id"), "success": True})
        except Exception as e:
            results.append({"ref": reference, "error": str(e), "success": False})

    posted  = [r for r in results if r["success"]]
    failed  = [r for r in results if not r["success"]]
    exp_ids = [r["expense_id"] for r in posted if r.get("expense_id")]

    if not posted:
        return {"success": False, "error": f"All {len(results)} expenses failed. First: {results[0].get('error')}", "results": results}

    existing = kase.get("zoho_journal_ids") or []
    db.from_("payroll_cases").update({
        "zoho_org_id":      org_id,
        "zoho_journal_ids": existing + exp_ids,
        "zoho_posted_at":   _now(),
        "status":           "zoho_posted",
    }).eq("id", kase["id"]).execute()
    _record_journal_post(
        db, kase, org_id=org_id, journal_id=(exp_ids[0] if exp_ids else None),
        journal_date=payment_date, posted_count=len(posted),
        posted_by_name=kase.get("payment_approved_by") or "",
    )
    # ARIA notification — best-effort, after the status flip (CSI runs only).
    await fire_aria_webhook(db, kase["id"])
    return {"success": True, "posted": len(posted), "failed": len(failed), "expense_ids": exp_ids, "results": results}


def _approval_page_html(title: str, color: str, msg: str) -> str:
    return f"""<!DOCTYPE html><html><head><meta name="viewport" content="width=device-width,initial-scale=1"/>
<style>body{{font-family:Inter,sans-serif;padding:40px;background:#f8fafc;}}
.box{{max-width:480px;margin:0 auto;background:#fff;border-radius:12px;padding:40px;box-shadow:0 4px 24px rgba(0,0,0,0.08);text-align:center;}}
h2{{color:{color};margin:0 0 8px;}}p{{color:#64748b;margin:0 0 24px;}}
</style></head><body><div class="box">
<h2>{title}</h2><p>{msg}</p><p style="color:#94a3b8;font-size:13px">You may close this window.</p>
</div></body></html>"""


def _bank_gate(kase: dict) -> dict:
    """HARD GATE on the bank file: when a critical control has failed, the file
    must not be downloadable or loggable as uploaded.

    Blocking conditions: any inconsistent Employee ID (`idConflicts`), or a
    cross-check that did not pass (failed or could not run). An *audited* override
    recorded by a second user (`check_data.bankGateOverride`) releases the gate —
    so a deliberate exception is possible but never a silent click-through.
    Returns ``blocked`` (gate active now), ``hasIssues`` (a control failed at all),
    ``reasons`` (human-readable), and the ``override`` record if released."""
    cd = kase.get("check_data") or {}
    reasons = []

    id_conflicts = cd.get("idConflicts") or []
    if id_conflicts:
        reasons.append(f"{len(id_conflicts)} row(s) with an inconsistent Employee ID")

    xc = cd.get("crosscheck")
    if isinstance(xc, dict) and not xc.get("ok", True):
        crit = [i for i in (xc.get("issues") or []) if i.get("level") == "critical"]
        if xc.get("ran", True):
            reasons.append(f"cross-check found {len(crit) or 1} critical issue(s)")
        else:
            reasons.append("cross-check could not run (verification incomplete)")

    override = cd.get("bankGateOverride")

    # Per-row document-gate exclusions (codes in DOC_GATE_CODES) are ADVISORY at the
    # run level: the bank-file builder drops those individual rows while clean rows
    # still pay, so they raise hasIssues for visibility but never set a blocking
    # reason. Computed from the check flags so the notice shows before the file is
    # built; an override releases them, matching the per-row builder behaviour.
    doc_gate_rows = sorted({
        (f.get("employeeId") or f.get("employee") or "")
        for f in (cd.get("flags") or []) if f.get("code") in DOC_GATE_CODES
    } - {""})
    advisory = []
    if doc_gate_rows and not override:
        advisory.append(f"{len(doc_gate_rows)} consultant row(s) will be excluded from the "
                        f"bank file by document gates")

    return {
        "blocked":  bool(reasons) and not override,
        "hasIssues": bool(reasons) or bool(advisory),
        "reasons":  reasons,
        "advisory": advisory,
        "docGateExcludedRows": doc_gate_rows,
        "override": override,
    }


_EXCL_PANEL_STATUSES = {
    "bank_uploaded", "payment_approval_sent", "payment_approved",
    "payment_rejected", "zoho_posted",
}


def _case_detail_ctx(kase: dict, logs: list, selected_step: int | None = None, db=None) -> dict:
    if selected_step is None:
        selected_step = _get_active_step(kase.get("status", ""))
    consultant_docs = []
    sighting_map: dict = {}
    sighting_progress: dict = {}
    if db is not None and kase.get("status") == "documents_pending_review":
        consultant_docs = _sighting_rows(db, str(kase.get("id")), kase)
        try:
            s_rows = db.from_("consultant_sighting").select("*").eq(
                "case_id", str(kase.get("id"))).execute().data or []
            sighting_map = {r["employee_id"]: r for r in s_rows}
        except Exception:
            sighting_map = {}
        entities = (kase.get("parsed_data") or {}).get("entities", [])
        total = _sightable_total(entities)
        sighting_progress = _sighting_progress(db, str(kase.get("id")), total)
    staff_rows = _staff_rows(kase) if kase.get("type") == "PAYROLL" else []
    staff_progress = _staff_progress(staff_rows)
    csi_table = (_csi_table(kase, sighting_map, consultant_docs)
                 if kase.get("status") == "documents_pending_review" else {"rows": [], "totals": {}})
    declaration_signed = any(l.get("event_type") == "FE_DECLARATION_SIGNED" for l in (logs or []))
    excluded_consultants = []
    sighting_missing_consultants: list[dict] = []
    sighting_orphaned_consultants: list[dict] = []
    if db is not None and kase.get("status") in _EXCL_PANEL_STATUSES:
        # New flow: read from consultant_sighting, excluding consultants whose
        # resubmission mini-case still exists (already being handled elsewhere).
        # A consultant whose mini-case was since DELETED is not "handled" —
        # surface them separately (sighting_orphaned_consultants) with an
        # Undo Sighting control rather than silently hiding them.
        try:
            s_rows = db.from_("consultant_sighting").select("*").eq(
                "case_id", str(kase.get("id"))).execute().data or []
            s_missing_map = {r["employee_id"]: r for r in s_rows if r["status"] == "missing"}
            s_sighted_map = {r["employee_id"]: r for r in s_rows if r["status"] == "sighted"}

            resub_ids: set[str] = set()
            seen_orphan: set[str] = set()
            try:
                rlogs = db.from_("payroll_audit_log").select("metadata").eq(
                    "case_id", str(kase.get("id"))).eq(
                    "event_type", "RESUBMISSION_CASE_CREATED").execute().data or []
                for rl in rlogs:
                    md = rl.get("metadata") or {}
                    cid = str(md.get("consultant_id", ""))
                    ncid = md.get("new_case_id", "")
                    if not cid or not ncid:
                        continue
                    mini_exists = bool(
                        db.from_("payroll_cases").select("id").eq("id", ncid).execute().data)
                    if mini_exists:
                        resub_ids.add(cid)
                    elif cid in s_sighted_map and cid not in seen_orphan:
                        seen_orphan.add(cid)
                        sighting_orphaned_consultants.append(s_sighted_map[cid])
            except Exception:
                pass
            sighting_missing_consultants = [
                r for eid, r in s_missing_map.items() if eid not in resub_ids
            ]
        except Exception:
            sighting_missing_consultants = []
            sighting_orphaned_consultants = []
        # Old flow fallback: audit-log based exclusions (cases without sighting table)
        if not sighting_missing_consultants and not sighting_orphaned_consultants:
            excluded_consultants = _excluded_consultants(db, str(kase.get("id")), kase)
    case_currency = (kase.get("check_data") or {}).get("currency") or get_entity_currency(kase.get("entity", ""))
    return {
        "staff_rows": staff_rows,
        "staff_progress": staff_progress,
        "id_held": _id_held_rows(kase, logs),
        "accrual_stalled": _accrual_stalled(logs),
        "id_kinds": sorted({k.title() for k in ID_NONTAX_DEDUCTION_TYPES}),
        "kase": kase,
        "logs": logs,
        "selected_step": selected_step,
        "orgs": ORGS,
        # Reviewer resolved per-entity (None = no reviewer step, e.g. HNPL);
        # final/director stay global per APPROVERS for every entity.
        "approvers": {**APPROVERS, "reviewer": _resolve_reviewer(kase)},
        "bank_gate": _bank_gate(kase),
        "consultant_docs": consultant_docs,
        "all_sighted": bool(consultant_docs) and any(g["ready_to_complete"] for g in consultant_docs),
        "declaration_signed": declaration_signed,
        "declaration_text": _FE_DECLARATION_TEXT,
        "excluded_consultants": excluded_consultants,
        "sighting_missing_consultants": sighting_missing_consultants,
        "sighting_orphaned_consultants": sighting_orphaned_consultants,
        "sighting_map": sighting_map,
        "sighting_progress": sighting_progress,
        "csi_table": csi_table,
        "currency": case_currency,
        "currency_prefix": currency_prefix(case_currency),
    }


def _accrual_stalled(logs: list, now: datetime | None = None) -> bool:
    """True when the last accrual attempt started over 6 minutes ago and never
    wrote a result — the request was stopped by the platform's time limit.
    Retry is then safe: every journal posted is recorded and skipped."""
    started_at, result_after = None, False
    for log in logs or []:
        if log.get("event_type") == "ZOHO_ACCRUAL_STARTED":
            started_at, result_after = log.get("created_at"), False
        elif log.get("event_type") == "ZOHO_ACCRUAL_AUTO":
            result_after = True
    if not started_at or result_after:
        return False
    try:
        t = datetime.fromisoformat(str(started_at).replace("Z", "+00:00"))
        if t.tzinfo is None:
            t = t.replace(tzinfo=timezone.utc)
    except ValueError:
        return False
    return ((now or datetime.now(timezone.utc)) - t).total_seconds() > 360


def _id_held_rows(kase: dict, logs: list) -> list:
    """PTHIT consultants held back from the accrual or revenue journals (the
    latest attempt of each), with what the held form can supply and whether
    it has been supplied since ('ready': press Retry)."""
    if get_entity_country(kase.get("entity", "")) != "ID":
        return []
    last = {}
    for log in logs or []:
        if log.get("event_type") in ("ZOHO_ACCRUAL_AUTO", "ZOHO_REVENUE_ACCRUAL"):
            last[log["event_type"]] = log.get("metadata") or {}
    rows = dict(_id_people_keyed(kase))
    out = []
    for ev, stage in (("ZOHO_ACCRUAL_AUTO", "Salary accrual"), ("ZOHO_REVENUE_ACCRUAL", "Revenue accrual")):
        meta = last.get(ev) or {}
        if meta.get("success"):
            continue
        for h in meta.get("held") or []:
            emp = rows.get(h.get("key")) or {}
            ready = (h.get("fix") == "kind" and bool(emp) and not emp.get("nonTaxableDeductionProblem")) or \
                    (h.get("fix") == "billing" and _round2(emp.get("totalBilling")) > 0)
            out.append({**h, "stage": stage, "ready": ready,
                        "current": (emp.get("nonTaxableDeductionType") if h.get("fix") == "kind"
                                    else emp.get("totalBilling")) or ""})
    return out


def _get_active_step(status: str) -> int:
    # Steps shown: 1, 2, 3, 4, 5, 6, 9  (7/8/10 removed)
    mapping = {
        "documents_pending_review": 2,
        "uploaded": 2, "returned": 1, "check_generated": 3,
        "check_approval_sent": 3, "check_reviewer_approved": 3, "check_rejected": 3,
        "check_approved": 4, "bank_file_generated": 5, "bank_uploaded": 5,
        "payment_approval_sent": 6, "payment_rejected": 6,
        "payment_approved": 6, "zoho_posted": 9,
    }
    return mapping.get(status, 1)


def _step_state(step_num: int, kase: dict) -> str:
    s = kase.get("status", "")
    DONE_AFTER = {
        # Step 1 is "active" when returned (re-upload needed), otherwise always done
        1: s != "returned",
        2: {"check_generated","check_approval_sent","check_reviewer_approved","check_approved","check_rejected","bank_file_generated","bank_uploaded","payment_approval_sent","payment_approved","payment_rejected","zoho_posted"},
        3: {"check_approved","bank_file_generated","bank_uploaded","payment_approval_sent","payment_approved","payment_rejected","zoho_posted"},
        4: {"bank_file_generated","bank_uploaded","payment_approval_sent","payment_approved","payment_rejected","zoho_posted"},
        5: {"payment_approval_sent","payment_approved","payment_rejected","zoho_posted"},
        6: {"payment_approved","zoho_posted"},
        9: set(),
    }
    if step_num == 1:
        return "done"
    done_list = DONE_AFTER.get(step_num, set())
    if done_list is True:
        return "done"
    if isinstance(done_list, set) and s in done_list:
        return "done"
    if step_num == 3 and s == "check_rejected":
        return "rejected"
    if step_num == 6 and s == "payment_rejected":
        return "rejected"
    if _get_active_step(s) == step_num:
        return "active"
    return "pending"


# ─── List cases ───────────────────────────────────────────────────────────────

@router.get("/csi")
@router.get("/payroll")
async def cases_page(request: Request):
    from fastapi.responses import RedirectResponse as _Redirect
    user = get_current_user(request)
    path = request.url.path.lstrip("/")
    case_type = "CSI" if path == "csi" else "PAYROLL"
    module = path

    # Arrangers can only access CSI
    if user.get("role") == "arranger" and case_type == "PAYROLL":
        if request.headers.get("HX-Request"):
            return HTMLResponse(
                '<script>window.location.href="/csi"</script>',
                headers={"HX-Redirect": "/csi"},
            )
        return _Redirect("/csi", status_code=302)

    db = get_db()
    cases = []
    if db:
        q = db.from_("payroll_cases").select(
            "id,reference,type,entity,entity_name,period,status,uploaded_by_name,uploaded_at,check_data,zoho_journal_ids,zoho_posted_at,check_approved_at,payment_approved_at"
        ).eq("type", case_type).order("created_at", desc=True).limit(100)
        resp = q.execute()
        cases = _with_currency_prefix(resp.data or [])

    ctx = {"request": request, "user": user, "cases": cases, "module": module, "case_type": case_type, "section": module}
    if request.headers.get("HX-Request"):
        return templates.TemplateResponse(request, "payroll/list.html", ctx)
    return templates.TemplateResponse(request, "payroll/list_page.html", ctx)


# ─── New case form ────────────────────────────────────────────────────────────

@router.get("/csi/new")
@router.get("/payroll/new")
async def new_case_page(request: Request):
    user = get_current_user(request)
    path = request.url.path.lstrip("/").split("/")[0]
    module = path
    ctx = {"request": request, "user": user, "module": module, "orgs": ORGS, "error": None, "section": module}
    if request.headers.get("HX-Request"):
        return templates.TemplateResponse(request, "payroll/new.html", ctx)
    return templates.TemplateResponse(request, "payroll/new_page.html", ctx)


# ─── Nepal: preview a RigoHR salary-voucher pull (does NOT create a case) ─────
# Case creation for Nepal isn't wired up yet -- the RigoHR account-name ->
# payroll-field mapping isn't confirmed, so there's nowhere safe to route the
# amounts. This exists to prove the RigoHR connection works end-to-end and to
# show exactly which account names a real pull returns, informing that
# mapping -- see app/services/rigohr.py's module docstring.

@router.post("/cases/nepal/rigohr-preview")
async def nepal_rigohr_preview(request: Request):
    get_current_user(request)  # any logged-in user; this is read-only against RigoHR
    form = await request.form()

    try:
        year = int(str(form.get("year", "")).strip())
        month = int(str(form.get("month", "")).strip())
    except (TypeError, ValueError):
        return HTMLResponse('<div class="error-msg">Year and month are required (numbers).</div>')

    addonid_raw = str(form.get("addonid", "")).strip()
    addonid = None
    if addonid_raw:
        try:
            addonid = int(addonid_raw)
        except ValueError:
            return HTMLResponse('<div class="error-msg">Add-on ID must be a number.</div>')
    employee_status = str(form.get("employeeStatus", "")).strip() or None

    from app.services.rigohr import (
        fetch_salary_vouchers, group_by_employee, describe_rows, aggregate_rows,
        RigoHRAuthError, RigoHRBadRequestError, RigoHRFetchError,
    )
    try:
        rows = await fetch_salary_vouchers(year, month, addonid, employee_status)
    except RigoHRAuthError as e:
        return HTMLResponse(f'<div class="error-msg">RigoHR authentication failed: {e}</div>')
    except RigoHRBadRequestError as e:
        return HTMLResponse(f'<div class="error-msg">RigoHR rejected the request: {e}</div>')
    except RigoHRFetchError as e:
        return HTMLResponse(f'<div class="error-msg">Could not reach RigoHR: {e}</div>')
    except Exception as e:
        return HTMLResponse(f'<div class="error-msg">Unexpected error calling RigoHR: {e}</div>')

    grouped = group_by_employee(rows)
    account_names = sorted({acct for emp in grouped.values() for acct in emp["accounts"]})
    employees = [{"group_code": code, **data} for code, data in sorted(grouped.items())]
    shape = describe_rows(rows)
    logger.info("RigoHR preview %04d-%02d: %d rows, %d employees, fields=%s, groupedBy=%s",
                year, month, len(rows), len(employees), shape["fields"], shape["grouped_by"])

    import json
    return templates.TemplateResponse(request, "payroll/nepal_rigohr_preview.html", {
        "request": request, "employees": employees, "account_names": account_names,
        "year": year, "month": month, "raw_row_count": len(rows), "shape": shape,
        "aggregates": aggregate_rows(rows),
        # Only when nothing was recognised as an employee row — to see why.
        "raw_sample": json.dumps(rows[:3], indent=2, default=str) if rows and not employees else "",
    })


# ─── Step 1: Upload ───────────────────────────────────────────────────────────

@router.post("/cases")
async def upload_case(
    request: Request,
    file: UploadFile = File(...),
    case_type: str = Form("CSI"),
    entity: str = Form(...),
    entity_name: str = Form(""),
    period_ym: str = Form(...),
    period_cycle: str = Form("01"),
    payment_date: str = Form(""),
    module: str = Form("csi"),
):
    user = get_current_user(request)
    db = get_db()

    def _upload_err(msg: str) -> HTMLResponse:
        """Return error into the inline #upload-error div without wiping the form."""
        return HTMLResponse(
            msg,
            headers={"HX-Retarget": "#upload-error", "HX-Reswap": "textContent"},
        )

    try:
        return await _upload_case_inner(
            request, file, case_type, entity, entity_name,
            period_ym, period_cycle, payment_date, module,
            user, db, _upload_err,
        )
    except Exception as e:
        import traceback
        return _upload_err(f"{type(e).__name__}: {e} | {traceback.format_exc()[-300:]}")


async def _upload_case_inner(
    request, file, case_type, entity, entity_name,
    period_ym, period_cycle, payment_date, module,
    user, db, _upload_err,
):
    if not db:
        return _upload_err("Database not configured.")

    import re as _re
    if not file or not file.filename.endswith((".xlsx", ".xls", ".xlsm")):
        return _upload_err("Please upload an Excel file (.xlsx, .xlsm, or .xls).")

    # Combine and validate period: YYYYMM + named cycle
    period_ym    = period_ym.strip()
    period_cycle = period_cycle.strip()
    if not _re.match(r"^\d{6}$", period_ym):
        return _upload_err("Period must be 6 digits YYYYMM (e.g. 202506).")
    if period_cycle not in ("25th", "EOM", "7th", "15th"):
        return _upload_err("Cycle must be 25th, EOM, 7th, or 15th.")
    period = f"{period_ym}-{period_cycle}"

    type_up = case_type.upper()
    entity_code = entity.upper().replace(r"[^A-Z0-9]", "")[:10]

    content = await file.read()
    try:
        if type_up == "PAYROLL" and get_entity_country(entity_code) != "NP":
            parsed_entities = parse_payroll_excel_buffer(content)
        else:
            parsed_entities = parse_excel_buffer(content, get_entity_country(entity_code))
            if get_entity_country(entity_code) == "NP":
                parsed_entities = np_entities_for_case(parsed_entities, type_up)
    except Exception as e:
        return _upload_err(f"Parse error: {str(e)}")

    if not parsed_entities:
        return _upload_err("No valid data found in file. Check column headers.")

    # Fetch Airtable consultant list for statutory enrichment only (nationality /
    # contract type / EPF scheme) — non-blocking. Not merged with
    # consultant_master/overrides: this consumer doesn't need those (they don't
    # carry statutory fields), and merging would only add ambiguous-ID risk.
    airtable_list = None
    try:
        airtable_list = await fetch_airtable_consultants()
    except Exception:
        pass  # proceed without Airtable if fetch fails

    # Override EPF/EIS/SOCSO/HRDF from the statutory tables using Airtable
    # nationality / contract type / EPF scheme.
    get_statutory_module(get_entity_country(entity_code)).enrich(
        parsed_entities, airtable_list, period=period_ym)

    try:
        # The check file is NOT generated here. CSI cases enter document sighting
        # (Step 2) exactly like HexaFlow-ingested cases — the FE uploads/sights the
        # supporting docs, then "Complete Sighting" and "Generate Check File" walk
        # the remaining steps. PAYROLL has no document gate, so it lands directly on
        # the Step 2 "Generate Check File" button.
        initial_status = "documents_pending_review" if type_up == "CSI" else "uploaded"
        file_hash = _sha256(content)
        ip = _get_ip(request)
        now_ts = _now()

        ref, seq = await _generate_ref(db, type_up, entity_code, period)

        insert_resp = db.from_("payroll_cases").insert({
            "reference": ref, "type": type_up, "entity": entity_code,
            "entity_name": entity_name or parsed_entities[0].get("sheetName", entity_code),
            "period": period, "seq_no": seq, "status": initial_status,
            "original_file_name": file.filename,
            "original_file_hash": file_hash,
            "parsed_data": {"entities": parsed_entities},
            "uploaded_by_id": str(user.get("id", "")),
            "uploaded_by_name": user.get("name") or user.get("email", ""),
            "uploaded_by_email": user.get("email", ""),
            "uploaded_at": now_ts, "upload_ip": ip,
        }).select().execute()
    except Exception as e:
        return _upload_err(f"Failed to create case: {type(e).__name__}: {e}")

    kase = (insert_resp.data or [None])[0]
    if not kase:
        return _upload_err("Failed to create case — database returned no data. Please try again.")

    uploader = user.get("name") or user.get("email")
    await _audit_log(db, kase["id"], "UPLOAD", uploader, user.get("id"), ip, {
        "fileName": file.filename, "fileHash": file_hash,
        "stamp": f"Uploaded by: {uploader} | Date-Time: {now_ts} | IP: {ip} | File Hash: {file_hash}",
        "entityCount": len(parsed_entities),
        "consultantCount": sum(len(e.get("employees", [])) for e in parsed_entities),
    })

    # Return case detail directly — open at Step 2. CSI lands on the document
    # sighting panel (status documents_pending_review); PAYROLL on the generate
    # button (status uploaded). The CHECK_GENERATED audit entry and arranger-
    # exception email fire later, when the user clicks "Generate Check File".
    logs_resp = db.from_("payroll_audit_log").select("*").eq("case_id", kase["id"]).order("created_at").execute()
    logs = logs_resp.data or []
    ctx = {**_case_detail_ctx(kase, logs, 2, db=db), "request": request, "user": user,
           "module": module, "section": module,
           "step_state": _step_state, "get_active_step": _get_active_step, "orgs": ORGS}
    tmpl = "payroll/detail.html" if request.headers.get("HX-Request") else "payroll/detail_page.html"
    response = templates.TemplateResponse(request, tmpl, ctx)
    response.headers["HX-Push-Url"] = f"/cases/{kase['id']}"
    return response


# ─── Case detail page ─────────────────────────────────────────────────────────

@router.get("/cases/{case_id}")
async def case_detail_page(case_id: str, request: Request, poll: str | None = None):
    user = get_current_user(request)
    db = get_db()
    if not db:
        raise HTTPException(503)

    resp = db.from_("payroll_cases").select("*").eq("id", case_id).single().execute()
    kase = resp.data
    if not kase:
        raise HTTPException(404, "Case not found")

    # Opening (or polling) a case still waiting on a since-removed reviewer
    # moves it straight to the final approver — before the poll check, so the
    # status change is what triggers the re-render.
    kase = await _skip_removed_reviewer(db, kase, user.get("name") or user.get("email") or "System")

    # The 3s approval-poller passes the status it last rendered. While that
    # status is unchanged, return 204 so htmx does NOT re-swap the whole detail
    # view — otherwise the waiting screens (check/payment approval) visibly
    # refresh every 3s. We still keep polling; the swap happens only on a real
    # status change (e.g. the approver clicks the email link).
    if poll is not None and kase.get("status", "") == poll:
        return Response(status_code=204)

    logs_resp = db.from_("payroll_audit_log").select("*").eq("case_id", case_id).order("created_at").execute()
    logs = logs_resp.data or []

    module = "csi" if kase.get("type") == "CSI" else "payroll"
    ctx = {**_case_detail_ctx(kase, logs, db=db), "request": request, "user": user, "module": module, "section": module,
           "step_state": _step_state, "get_active_step": _get_active_step, "orgs": ORGS}

    if request.headers.get("HX-Request"):
        # On in-app nav (e.g. the case-list row), return the full case body —
        # detail.html carries the #case-detail-inner wrapper that every step
        # control targets. The bare detail_inner.html omits that wrapper, so the
        # refresh buttons had no target and htmx fired nothing. Mirrors the
        # create-case handler above.
        return templates.TemplateResponse(request, "payroll/detail.html", ctx)
    return templates.TemplateResponse(request, "payroll/detail_page.html", ctx)


# ─── Step panel fragment ──────────────────────────────────────────────────────

_STEP_TEMPLATES = {
    1: "payroll/steps/step1.html",
    2: "payroll/steps/step2.html",
    3: "payroll/steps/step3.html",
    4: "payroll/steps/step4.html",
    5: "payroll/steps/step5.html",
    6: "payroll/steps/step6.html",
    7: "payroll/steps/step7.html",
    8: "payroll/steps/step8.html",
    9: "payroll/steps/step9.html",
    10: "payroll/steps/step10.html",
}


@router.get("/cases/{case_id}/step/{step_num}")
async def step_panel(case_id: str, step_num: int, request: Request):
    user = get_current_user(request)
    db = get_db()
    resp = db.from_("payroll_cases").select("*").eq("id", case_id).single().execute()
    kase = resp.data
    if not kase:
        raise HTTPException(404)
    logs_resp = db.from_("payroll_audit_log").select("*").eq("case_id", case_id).order("created_at").execute()
    logs = logs_resp.data or []
    tmpl = _STEP_TEMPLATES.get(step_num)
    if not tmpl:
        raise HTTPException(404)
    ctx = {**_case_detail_ctx(kase, logs, step_num, db=db), "request": request, "user": user,
           "step_state": _step_state, "get_active_step": _get_active_step, "orgs": ORGS}
    return templates.TemplateResponse(request, tmpl, ctx)


# ─── Step 2 (internal payroll): confirm each person is paid this month ───────
# Praphulla, 2026-12-30: like the CSI sighting, but no documents. Each person
# is confirmed (paid) or marked missing (not paid this month), with a remark
# the reviewer and approver see. Missing leaves them out of the BANK FILE
# only; they stay in the check totals and the accrual. Stored on the case in
# parsed_data.staffConfirmations = {employeeId: {status, remarks, name, by, at}}.

def _staff_rows(kase: dict) -> list:
    conf = (kase.get("parsed_data") or {}).get("staffConfirmations") or {}
    rows, seen = [], set()
    for ent in (kase.get("parsed_data") or {}).get("entities", []):
        for emp in ent.get("employees", []):
            eid = str(emp.get("employeeId") or "").strip()
            if not eid or eid in seen:
                continue
            seen.add(eid)
            c = conf.get(eid) or {}
            rows.append({"employeeId": eid, "name": emp.get("name") or eid, "entity": ent.get("sheetName", ""),
                         "net": _round2(emp.get("netSalary") or 0), "status": c.get("status", ""),
                         "remarks": c.get("remarks", ""), "by": c.get("by", ""), "at": c.get("at", "")})
    return rows


def _staff_progress(rows: list) -> dict:
    paid = sum(1 for r in rows if r["status"] == "paid")
    missing = sum(1 for r in rows if r["status"] == "missing")
    return {"paid": paid, "missing": missing, "marked": paid + missing, "total": len(rows),
            "complete": bool(rows) and paid + missing == len(rows)}


def _staff_summary(kase: dict) -> dict:
    """For check_data: the counts, everyone not paid, and every remark."""
    rows = _staff_rows(kase)
    return {**_staff_progress(rows),
            "rows": [{k: r[k] for k in ("employeeId", "name", "status", "remarks", "by")}
                     for r in rows if r["status"] == "missing" or r["remarks"]]}


def _staff_not_paid(kase: dict) -> set:
    conf = (kase.get("parsed_data") or {}).get("staffConfirmations") or {}
    return {eid for eid, c in conf.items() if (c or {}).get("status") == "missing"}


def _bank_kase(kase: dict) -> dict:
    """The case as the bank file sees it: internal staff marked missing are
    left out (they are still accrued)."""
    if kase.get("type") != "PAYROLL":
        return kase
    out_ids = _staff_not_paid(kase)
    if not out_ids:
        return kase
    pd = kase.get("parsed_data") or {}
    ents = [{**ent, "employees": [e for e in ent.get("employees", [])
                                  if str(e.get("employeeId") or "").strip() not in out_ids]}
            for ent in pd.get("entities", [])]
    return {**kase, "parsed_data": {**pd, "entities": [e for e in ents if e["employees"]]}}


async def _set_staff_status(case_id: str, request: Request, updates: dict) -> HTMLResponse:
    """updates = {employeeId: (status, remarks)}."""
    user = get_current_user(request)
    db = get_db()
    kase = db.from_("payroll_cases").select("*").eq("id", case_id).single().execute().data
    if not kase:
        return HTMLResponse('<div class="error-msg">Case not found.</div>')
    if kase.get("type") != "PAYROLL" or kase.get("status") != "uploaded":
        return await _refresh_detail(case_id, db, request, user, _get_active_step(kase.get("status", "")))
    known = {r["employeeId"]: r for r in _staff_rows(kase)}
    by = user.get("name") or user.get("email") or "unknown"
    pd = dict(kase.get("parsed_data") or {})
    conf = dict(pd.get("staffConfirmations") or {})
    now = _now()
    for eid, (status, remarks) in updates.items():
        if eid not in known or status not in ("paid", "missing"):
            continue
        conf[eid] = {"status": status, "remarks": (remarks or "").strip()[:500],
                     "name": known[eid]["name"], "by": by, "at": now}
        await _audit_log(db, case_id, "STAFF_CONFIRMED_PAID" if status == "paid" else "STAFF_NOT_PAID",
                         by, user.get("id"), _get_ip(request),
                         {"employeeId": eid, "name": known[eid]["name"], "remarks": conf[eid]["remarks"]})
    pd["staffConfirmations"] = conf
    db.from_("payroll_cases").update({"parsed_data": pd}).eq("id", case_id).execute()
    return await _refresh_detail(case_id, db, request, user, 2)


@router.post("/cases/{case_id}/staff-confirm")
async def staff_confirm(case_id: str, request: Request, employee_id: str = Form(...),
                        status: str = Form(...), remarks: str = Form("")):
    if status == "missing" and not remarks.strip():
        return HTMLResponse('<div class="error-msg">Give a reason in Remarks when marking someone '
                            'as not paid this month.</div>')
    return await _set_staff_status(case_id, request, {employee_id.strip(): (status, remarks)})


@router.post("/cases/{case_id}/staff-confirm-all")
async def staff_confirm_all(case_id: str, request: Request):
    """Confirm (paid) everyone not marked yet; marked people are left as they are."""
    db = get_db()
    kase = db.from_("payroll_cases").select("*").eq("id", case_id).single().execute().data or {}
    rows = _staff_rows(kase)
    return await _set_staff_status(case_id, request,
                                   {r["employeeId"]: ("paid", r["remarks"]) for r in rows if not r["status"]})


# ─── Step 2: Generate check ───────────────────────────────────────────────────

@router.post("/cases/{case_id}/gen-check")
async def gen_check(case_id: str, request: Request):
    user = get_current_user(request)
    db = get_db()
    resp = db.from_("payroll_cases").select("*").eq("id", case_id).single().execute()
    kase = resp.data
    if not kase:
        return HTMLResponse('<div class="error-msg">Case not found.</div>')
    if kase.get("status") != "uploaded":
        return await _refresh_detail(case_id, db, request, user, _get_active_step(kase.get("status","")))

    case_type = kase.get("type", "CSI")
    entities  = (kase.get("parsed_data") or {}).get("entities", [])
    if case_type == "PAYROLL" and not _staff_progress(_staff_rows(kase))["complete"]:
        return HTMLResponse('<div class="error-msg">Confirm every person first: mark each one '
                            '<b>Paid</b> or <b>Not paid this month</b> (with a remark).</div>')

    # consultant_master/overrides/HexaFlow directory power the id-conflict /
    # consultant-match flags for CSI — NOT Airtable, which is deprecated (the
    # business team stopped maintaining it) and can carry stale/duplicate
    # Employee IDs that collide with a clean consultant_master record, making
    # the match ambiguous and silently excluding someone with valid bank data
    # on file. Built here so a manually-uploaded case produces the same flags
    # it would have when the check was generated inline at upload time.
    # Non-blocking on failure.
    airtable_list = None
    if case_type != "PAYROLL":
        try:
            airtable_list = build_consultant_list(db, [])
        except Exception:
            pass

    country = get_entity_country(kase.get("entity", ""))
    check_data = (
        _build_check_data_payroll(entities)
        if case_type == "PAYROLL" and country != "NP"
        # HNPL internal staff: Nepal's checks, without the consultant document gates
        else _build_check_data(entities, None, currency=get_entity_currency(kase.get("entity", "")), country=country)
        if case_type == "PAYROLL"
        else _build_check_data(entities, airtable_list, case_id=case_id, db=db,
                               currency=get_entity_currency(kase.get("entity", "")), country=get_entity_country(kase.get("entity", "")))
    )
    if case_type == "PAYROLL":
        check_data["staffConfirmations"] = _staff_summary(kase)
    now = _now()
    db.from_("payroll_cases").update({
        "status": "check_generated", "check_data": check_data, "check_generated_at": now,
    }).eq("id", case_id).execute()

    await _audit_log(db, case_id, "CHECK_GENERATED", user.get("name") or user.get("email"), user.get("id"), _get_ip(request), {
        "stamp": f"Generated by: Hexa Check Engine | Ref: {kase['reference']} | Generated: {now}",
        "consultantCount": check_data["consultantCount"], "flagCount": check_data["flagCount"],
    })

    # Notify arrangers when a CSI case has exceptions (moved here from upload,
    # since the check — and therefore the flag count — is now produced at this step).
    if case_type == "CSI" and check_data.get("flagCount", 0) > 0:
        try:
            kase["check_data"] = check_data
            email_arranger_exceptions(_get_arranger_emails(db, get_entity_country(kase.get("entity", ""))), kase)
        except Exception:
            pass

    # Zoho accrual is intentionally deferred to Step 3 (send-check-approval).
    # This allows the user to review flagged exceptions before booking to Zoho.

    return await _refresh_detail(case_id, db, request, user, 3)


# ─── Step 2 (ingested): Complete FE sighting → generate check ────────────────

@router.post("/cases/{case_id}/complete-sighting")
async def complete_sighting(case_id: str, request: Request):
    user = get_current_user(request)
    db = get_db()
    resp = db.from_("payroll_cases").select("*").eq("id", case_id).single().execute()
    kase = resp.data
    if not kase:
        return HTMLResponse('<div class="error-msg">Case not found.</div>')
    if kase.get("status") != "documents_pending_review":
        return HTMLResponse(f'<div class="error-msg">Sighting can only be completed for cases pending '
                            f'document review. Current: {kase["status"]}</div>')

    # Readiness is computed from the consultant roster (parsed_data.entities) merged
    # with uploaded documents — exactly the view the FE sees in the sighting panel.
    # Every consultant must have its required documents uploaded AND sighted. This is
    # the same gate for manually-uploaded and HexaFlow-ingested CSI cases.
    groups = _sighting_rows(db, str(case_id), kase)
    if not groups:
        return HTMLResponse('<div class="error-msg">No consultants found for this case.</div>')

    ready_groups = [g for g in groups if g["ready_to_complete"]]
    if not ready_groups:
        return HTMLResponse('<div class="error-msg">No consultants are ready — upload and sight '
                            'the required documents for at least one consultant before completing '
                            'sighting.</div>')

    excluded = [g["consultant_name"] for g in groups if not g["ready_to_complete"]]
    if excluded:
        await _audit_log(
            db, case_id, "CONSULTANTS_EXCLUDED",
            user.get("name", ""), user.get("id"), _get_ip(request),
            {"excluded": excluded, "reason": "missing_required_documents"})

    # The FE declaration must already be signed (recorded in the audit log).
    decl = db.from_("payroll_audit_log").select("id").eq(
        "case_id", case_id).eq("event_type", "FE_DECLARATION_SIGNED").limit(1).execute()
    if not decl.data:
        return HTMLResponse('<div class="error-msg">FE declaration not signed yet — sign the '
                            'declaration before completing sighting.</div>')

    # Run the full check engine over the file's consultant rows; the 5 client-aware
    # document-gate checks run off consultant_documents (case_id + db). Both flows
    # carry parsed_data.entities (manual at upload, ingested at ingest time).
    entities = (kase.get("parsed_data") or {}).get("entities", [])

    ready_ids = {g["consultant_id"] for g in ready_groups}
    filtered_entities = []
    for ent in entities:
        filtered_employees = [
            emp for emp in ent.get("employees", [])
            if str(emp.get("employeeId", "")) in ready_ids
        ]
        if filtered_employees:
            filtered_entities.append({**ent, "employees": filtered_employees})

    check_data = _build_check_data(filtered_entities, case_id=str(case_id), db=db,
                                   currency=get_entity_currency(kase.get("entity", "")), country=get_entity_country(kase.get("entity", "")))

    now = _now()
    updated_parsed = {
        **(kase.get("parsed_data") or {}),
        "original_entities": entities,
        "entities":          filtered_entities,
    }
    db.from_("payroll_cases").update({
        "status":             "uploaded",
        "check_data":         check_data,
        "check_generated_at": now,
        "parsed_data":        updated_parsed,
    }).eq("id", case_id).execute()

    await _audit_log(db, case_id, "CHECK_GENERATED_FROM_SIGHTING",
                     user.get("name") or user.get("email"), user.get("id"), _get_ip(request), {
        "stamp": f"Sighting completed by: {user.get('name') or user.get('email')} | "
                 f"Ref: {kase['reference']} | Generated: {now}",
        "consultantCount": len(ready_groups),
        "documentCount": sum(len(g["docs"]) for g in ready_groups), "flagCount": check_data["flagCount"],
    })

    return await _refresh_detail(case_id, db, request, user, _get_active_step("uploaded"))


# ─── Step 2 (redesigned): per-consultant click-to-sight ──────────────────────

def _sightable_total(entities: list) -> int:
    """How many consultants can be sighted: one per distinct Employee ID.
    Sighting is stored per (case, Employee ID), so when rows share an ID
    (PTHIT pay files key on the KTP number, and a file can repeat one by
    mistake) sighting one marks them all; counting rows instead left the
    step stuck short of complete for good. The shared IDs stay flagged in
    the Step 2 check (DUPLICATE_EMPLOYEE), and consultant-wise journals
    refuse a shared ID before anything reaches Zoho."""
    return len({str(emp.get("employeeId") or "").strip()
                for ent in entities for emp in ent.get("employees", [])} - {""})


def _sighting_progress(db, case_id: str, total_employees: int) -> dict:
    rows = db.from_("consultant_sighting").select("status").eq("case_id", case_id).execute().data or []
    sighted = sum(1 for r in rows if r["status"] == "sighted")
    missing = sum(1 for r in rows if r["status"] == "missing")
    marked = sighted + missing
    return {"sighted": sighted, "missing": missing, "marked": marked,
            "total": total_employees, "complete": marked >= total_employees and total_employees > 0}


async def _handle_sighting_upsert(
    case_id: str, status: str, request: Request,
) -> HTMLResponse | None:
    """Shared logic for sight-consultant and mark-missing endpoints.
    Returns an error HTMLResponse on failure, None on success (caller continues)."""
    return None  # placeholder — real work inline in each endpoint


@router.post("/cases/{case_id}/sight-consultant")
async def sight_consultant(case_id: str, request: Request,
                           consultant_id: str = Form(...)):
    user = get_current_user(request)
    db = get_db()
    resp = db.from_("payroll_cases").select("*").eq("id", case_id).single().execute()
    kase = resp.data
    if not kase:
        return HTMLResponse('<div class="error-msg">Case not found.</div>')
    if kase.get("status") != "documents_pending_review":
        return HTMLResponse(
            f'<div class="error-msg">Sighting only allowed when status is '
            f'documents_pending_review. Current: {kase["status"]}</div>')

    entities = (kase.get("parsed_data") or {}).get("entities", [])
    emp_record = None
    emp_entity = ""
    for ent in entities:
        for emp in ent.get("employees", []):
            if str(emp.get("employeeId", "")).strip() == str(consultant_id).strip():
                emp_record = emp
                emp_entity = ent.get("sheetName", "")
                break
        if emp_record:
            break
    if not emp_record:
        return HTMLResponse(f'<div class="error-msg">Consultant {consultant_id} not found in case.</div>')

    now = _now()
    by = user.get("name") or user.get("email") or "unknown"
    _eid = str(consultant_id).strip()
    _sighting_row = {
        "consultant_name": emp_record.get("name", str(consultant_id)),
        "entity": emp_entity[:20],
        "status": "sighted",
        "sighted_by": by,
        "sighted_at": now,
    }
    try:
        db.from_("consultant_sighting").insert(
            {"case_id": case_id, "employee_id": _eid, **_sighting_row}
        ).execute()
    except psycopg.errors.UniqueViolation:
        db.from_("consultant_sighting").update(_sighting_row).eq(
            "case_id", case_id).eq("employee_id", _eid).execute()

    total_employees = _sightable_total(entities)
    progress = _sighting_progress(db, case_id, total_employees)
    if progress["complete"]:
        check_data = _build_check_data(entities, case_id=str(case_id), db=db,
                                       currency=get_entity_currency(kase.get("entity", "")), country=get_entity_country(kase.get("entity", "")))
        db.from_("payroll_cases").update({
            "status": "uploaded",
            "check_data": check_data,
            "check_generated_at": now,
        }).eq("id", case_id).execute()
        await _audit_log(db, case_id, "SIGHTING_COMPLETE", by, user.get("id"), _get_ip(request), {
            "sighted": progress["sighted"], "missing": progress["missing"],
            "total": progress["total"],
        })

    return await _refresh_detail(case_id, db, request, user, 2)


@router.post("/cases/{case_id}/mark-missing")
async def mark_missing(case_id: str, request: Request,
                       consultant_id: str = Form(...)):
    user = get_current_user(request)
    db = get_db()
    resp = db.from_("payroll_cases").select("*").eq("id", case_id).single().execute()
    kase = resp.data
    if not kase:
        return HTMLResponse('<div class="error-msg">Case not found.</div>')
    if kase.get("status") != "documents_pending_review":
        return HTMLResponse(
            f'<div class="error-msg">Sighting only allowed when status is '
            f'documents_pending_review. Current: {kase["status"]}</div>')

    entities = (kase.get("parsed_data") or {}).get("entities", [])
    emp_record = None
    emp_entity = ""
    for ent in entities:
        for emp in ent.get("employees", []):
            if str(emp.get("employeeId", "")).strip() == str(consultant_id).strip():
                emp_record = emp
                emp_entity = ent.get("sheetName", "")
                break
        if emp_record:
            break
    if not emp_record:
        return HTMLResponse(f'<div class="error-msg">Consultant {consultant_id} not found in case.</div>')

    now = _now()
    by = user.get("name") or user.get("email") or "unknown"
    _eid = str(consultant_id).strip()
    _sighting_row = {
        "consultant_name": emp_record.get("name", str(consultant_id)),
        "entity": emp_entity[:20],
        "status": "missing",
        "sighted_by": by,
        "sighted_at": now,
    }
    try:
        db.from_("consultant_sighting").insert(
            {"case_id": case_id, "employee_id": _eid, **_sighting_row}
        ).execute()
    except psycopg.errors.UniqueViolation:
        db.from_("consultant_sighting").update(_sighting_row).eq(
            "case_id", case_id).eq("employee_id", _eid).execute()

    total_employees = _sightable_total(entities)
    progress = _sighting_progress(db, case_id, total_employees)
    if progress["complete"]:
        check_data = _build_check_data(entities, case_id=str(case_id), db=db,
                                       currency=get_entity_currency(kase.get("entity", "")), country=get_entity_country(kase.get("entity", "")))
        db.from_("payroll_cases").update({
            "status": "uploaded",
            "check_data": check_data,
            "check_generated_at": now,
        }).eq("id", case_id).execute()
        await _audit_log(db, case_id, "SIGHTING_COMPLETE", by, user.get("id"), _get_ip(request), {
            "sighted": progress["sighted"], "missing": progress["missing"],
            "total": progress["total"],
        })

    return await _refresh_detail(case_id, db, request, user, 2)


@router.post("/cases/{case_id}/sight-all-consultants")
async def sight_all_consultants(case_id: str, request: Request):
    """Bulk version of sight_consultant: marks every consultant who has no
    consultant_sighting row yet as 'sighted', in one request. Deliberately
    mirrors sight_consultant's own upsert/completion logic line-for-line
    (rather than sharing a helper with it) so this addition cannot change
    that endpoint's existing behavior. Never touches a consultant already
    marked 'sighted' or 'missing' -- 'missing' in particular is a deliberate
    FE decision with its own resubmission flow (resight_consultant), not
    something a bulk action should silently overwrite."""
    user = get_current_user(request)
    db = get_db()
    resp = db.from_("payroll_cases").select("*").eq("id", case_id).single().execute()
    kase = resp.data
    if not kase:
        return HTMLResponse('<div class="error-msg">Case not found.</div>')
    if kase.get("status") != "documents_pending_review":
        return HTMLResponse(
            f'<div class="error-msg">Sighting only allowed when status is '
            f'documents_pending_review. Current: {kase["status"]}</div>')

    entities = (kase.get("parsed_data") or {}).get("entities", [])

    existing = db.from_("consultant_sighting").select("employee_id").eq("case_id", case_id).execute().data or []
    already_marked = {str(r["employee_id"]).strip() for r in existing}

    now = _now()
    by = user.get("name") or user.get("email") or "unknown"
    newly_sighted = 0
    for ent in entities:
        emp_entity = ent.get("sheetName", "")
        for emp in ent.get("employees", []):
            eid = str(emp.get("employeeId", "")).strip()
            if not eid or eid in already_marked:
                continue
            _sighting_row = {
                "consultant_name": emp.get("name", eid),
                "entity": emp_entity[:20],
                "status": "sighted",
                "sighted_by": by,
                "sighted_at": now,
            }
            try:
                db.from_("consultant_sighting").insert(
                    {"case_id": case_id, "employee_id": eid, **_sighting_row}
                ).execute()
            except psycopg.errors.UniqueViolation:
                db.from_("consultant_sighting").update(_sighting_row).eq(
                    "case_id", case_id).eq("employee_id", eid).execute()
            already_marked.add(eid)
            newly_sighted += 1

    if newly_sighted > 0:
        await _audit_log(db, case_id, "SIGHT_ALL", by, user.get("id"), _get_ip(request), {
            "newlySighted": newly_sighted,
        })

    total_employees = _sightable_total(entities)
    progress = _sighting_progress(db, case_id, total_employees)
    if progress["complete"]:
        check_data = _build_check_data(entities, case_id=str(case_id), db=db,
                                       currency=get_entity_currency(kase.get("entity", "")), country=get_entity_country(kase.get("entity", "")))
        db.from_("payroll_cases").update({
            "status": "uploaded",
            "check_data": check_data,
            "check_generated_at": now,
        }).eq("id", case_id).execute()
        await _audit_log(db, case_id, "SIGHTING_COMPLETE", by, user.get("id"), _get_ip(request), {
            "sighted": progress["sighted"], "missing": progress["missing"],
            "total": progress["total"],
        })

    return await _refresh_detail(case_id, db, request, user, 2)


@router.post("/cases/{case_id}/sight-selected")
async def sight_selected(case_id: str, request: Request):
    """Mark the consultants ticked in the step-2 table as sighted or missing,
    in one request. Same row shape and completion rule as sight_consultant /
    mark_missing: once every consultant is marked, the case moves to
    'uploaded' with its check data, ready for Generate Check File. Unlike
    sight-all it acts only on the ticked ids, so it may change an earlier mark
    the user deliberately re-ticked."""
    user = get_current_user(request)
    db = get_db()
    form = await request.form()
    ids = [str(v).strip() for v in form.getlist("consultant_ids") if str(v).strip()]
    status = (form.get("status") or "sighted").strip()
    if status not in ("sighted", "missing"):
        return HTMLResponse('<div class="error-msg">Unknown sighting status.</div>')
    kase = db.from_("payroll_cases").select("*").eq("id", case_id).single().execute().data
    if not kase:
        return HTMLResponse('<div class="error-msg">Case not found.</div>')
    if kase.get("status") != "documents_pending_review":
        return HTMLResponse(
            f'<div class="error-msg">Sighting only allowed when status is '
            f'documents_pending_review. Current: {kase["status"]}</div>')
    if not ids:
        return await _refresh_detail(case_id, db, request, user, 2)

    entities = (kase.get("parsed_data") or {}).get("entities", [])
    roster = {}
    for ent in entities:
        for emp in ent.get("employees", []):
            eid = str(emp.get("employeeId", "")).strip()
            if eid and eid not in roster:
                roster[eid] = (emp, ent.get("sheetName", ""))

    now = _now()
    by = user.get("name") or user.get("email") or "unknown"
    marked = []
    for eid in dict.fromkeys(ids):
        if eid not in roster:
            continue
        emp, sheet = roster[eid]
        _sighting_row = {
            "consultant_name": emp.get("name", eid),
            "entity": sheet[:20],
            "status": status,
            "sighted_by": by,
            "sighted_at": now,
        }
        try:
            db.from_("consultant_sighting").insert(
                {"case_id": case_id, "employee_id": eid, **_sighting_row}
            ).execute()
        except psycopg.errors.UniqueViolation:
            db.from_("consultant_sighting").update(_sighting_row).eq(
                "case_id", case_id).eq("employee_id", eid).execute()
        marked.append(eid)

    if marked:
        await _audit_log(db, case_id, "SIGHT_SELECTED", by, user.get("id"), _get_ip(request), {
            "status": status, "count": len(marked), "consultants": marked,
        })

    total_employees = _sightable_total(entities)
    progress = _sighting_progress(db, case_id, total_employees)
    if progress["complete"]:
        check_data = _build_check_data(entities, case_id=str(case_id), db=db,
                                       currency=get_entity_currency(kase.get("entity", "")), country=get_entity_country(kase.get("entity", "")))
        db.from_("payroll_cases").update({
            "status": "uploaded",
            "check_data": check_data,
            "check_generated_at": now,
        }).eq("id", case_id).execute()
        await _audit_log(db, case_id, "SIGHTING_COMPLETE", by, user.get("id"), _get_ip(request), {
            "sighted": progress["sighted"], "missing": progress["missing"],
            "total": progress["total"],
        })

    return await _refresh_detail(case_id, db, request, user, 2)


# ─── Step 2 (ingested): per-document FE sighting toggle ──────────────────────

@router.post("/cases/{case_id}/sight-document/{doc_id}")
async def sight_document(case_id: str, doc_id: str, request: Request):
    user = get_current_user(request)
    db = get_db()

    # (1) load the document
    doc = db.from_("consultant_documents").select("*").eq("id", doc_id).single().execute().data
    if not doc:
        return HTMLResponse('<div class="error-msg">Document not found.</div>')

    # (2) it must belong to the case in the URL
    if str(doc.get("case_id")) != str(case_id):
        return HTMLResponse('<div class="error-msg">Document does not belong to this case.</div>')

    # (3) case must still be pending document review
    kase = db.from_("payroll_cases").select("*").eq("id", case_id).single().execute().data
    if not kase:
        return HTMLResponse('<div class="error-msg">Case not found.</div>')
    if kase.get("status") != "documents_pending_review":
        return HTMLResponse(f'<div class="error-msg">Documents can only be sighted while a case is '
                            f'pending review. Current: {kase["status"]}</div>')

    # (4) mark sighted (fe_sighted_by is text — stores the UUID user id)
    now = _now()
    db.from_("consultant_documents").update({
        "fe_sighted": True,
        "fe_sighted_by": user.get("id"),
        "fe_sighted_at": now,
    }).eq("id", doc_id).execute()

    # (5) audit
    await _audit_log(db, case_id, "DOCUMENT_SIGHTED", user.get("name") or user.get("email"),
                     user.get("id"), _get_ip(request), {
        "doc_id": doc_id,
        "document_type": doc.get("document_type"),
        "consultant_name": doc.get("consultant_name"),
        "sighted_by_name": user.get("name") or user.get("email"),
        "sighted_by_email": user.get("email"),
    })

    # (6) re-render at the active step
    return await _refresh_detail(case_id, db, request, user, _get_active_step(kase.get("status", "")))


# ─── Step 2 (ingested): manual document upload ───────────────────────────────

@router.post("/cases/{case_id}/upload-document")
async def upload_document(
    case_id: str,
    request: Request,
    file: UploadFile = File(...),
    consultant_id: str = Form(...),
    document_type: str = Form(...),
    signed_by: str = Form(""),
    valid_from: str = Form(""),
    valid_to: str = Form(""),
    po_value: str = Form(""),
    po_currency: str = Form("MYR"),
    client_signed: str = Form(""),   # checkbox: present ("on") ⇒ true
):
    user = get_current_user(request)
    db = get_db()

    # (1) case must exist and still be pending document review
    kase = db.from_("payroll_cases").select("*").eq("id", case_id).single().execute().data
    if not kase:
        return HTMLResponse('<div class="error-msg">Case not found.</div>')
    if kase.get("status") != "documents_pending_review":
        return HTMLResponse(f'<div class="error-msg">Documents can only be uploaded while a case is '
                            f'pending review. Current: {kase["status"]}</div>')

    # (2) validate inputs (VALID_DOC_TYPES imported lazily — ingest imports payroll_cases)
    from app.routers.ingest import VALID_DOC_TYPES
    document_type = (document_type or "").strip().upper()
    consultant_id = (consultant_id or "").strip()
    if not consultant_id:
        return HTMLResponse('<div class="error-msg">Consultant is required.</div>')
    if document_type not in VALID_DOC_TYPES:
        return HTMLResponse(f'<div class="error-msg">Invalid document type: {document_type}</div>')

    # (3) read bytes + validate type/size
    content = await file.read()
    import os as _os
    ALLOWED_EXTENSIONS = {".pdf", ".jpg", ".jpeg", ".png"}
    MAX_SIZE = 10 * 1024 * 1024  # 10MB
    ext = _os.path.splitext(file.filename or "")[1].lower()
    if ext not in ALLOWED_EXTENSIONS:
        return HTMLResponse('<div class="error-msg">Only PDF, JPG, and PNG files are accepted.</div>')
    if len(content) > MAX_SIZE:
        return HTMLResponse('<div class="error-msg">File is too large. Maximum size is 10MB.</div>')
    if not content:
        return HTMLResponse('<div class="error-msg">The uploaded file is empty.</div>')
    file_hash = _sha256(content)

    def _opt(v):
        return v if v not in ("", None) else None

    def _num(v):
        try:
            return float(v) if v not in ("", None) else None
        except (TypeError, ValueError):
            return None

    # Consultant context: prefer an existing doc for this consultant; otherwise
    # resolve from the payroll file's consultant roster (parsed_data.entities) so a
    # manually-uploaded CSI case — which starts with zero documents — still gets the
    # consultant name, entity and cost_centre (the cost_centre drives the client
    # document profile). Falls back to the case header as a last resort.
    existing = db.from_("consultant_documents").select("*").eq("case_id", case_id).eq(
        "consultant_id", consultant_id).execute().data or []
    ref = existing[0] if existing else {}

    roster = {}
    if not ref:
        for ent in (kase.get("parsed_data") or {}).get("entities", []):
            for emp in ent.get("employees", []):
                if str(emp.get("employeeId") or emp.get("name") or "") == consultant_id:
                    roster = {"consultant_name": emp.get("name"),
                              "entity": ent.get("sheetName"),
                              "cost_centre": (emp.get("costCentre") or "").strip() or None}
                    break
            if roster:
                break

    consultant_name = ref.get("consultant_name") or roster.get("consultant_name") or consultant_id
    entity          = ref.get("entity") or roster.get("entity") or kase.get("entity", "")
    _raw_period = ref.get("period_month") or kase.get("period", "")
    # Normalize YYYYMM-CYCLE (manual-upload case.period) → YYYY-MM (varchar(7) column)
    if len(_raw_period) >= 6 and _raw_period[:6].isdigit():
        period_month = f"{_raw_period[:4]}-{_raw_period[4:6]}"
    else:
        period_month = _raw_period
    cost_centre     = ref.get("cost_centre") or roster.get("cost_centre")

    now = _now()
    uploaded_by = user.get("name") or user.get("email", "")

    # fields written on both insert and update (fe_sighted reset to false)
    payload = {
        "filename":      file.filename or f"{document_type}.pdf",
        "file_data":     base64.b64encode(content).decode(),
        "file_hash":     file_hash,
        "hash_verified": True,
        "source":        "MANUAL_UPLOAD",
        "client_signed": bool(client_signed),
        "signed_by":     _opt(signed_by),
        "valid_from":    _opt(valid_from),
        "valid_to":      _opt(valid_to),
        "po_value":      _num(po_value),
        "po_currency":   _opt(po_currency),
        "fe_sighted":    False,
        "fe_sighted_by": None,
        "fe_sighted_at": None,
        "uploaded_by":   uploaded_by,
        "uploaded_at":   now,
    }

    # (4) replace existing (case_id + consultant_id + document_type + period_month) or insert
    dup = db.from_("consultant_documents").select("id").eq("case_id", case_id).eq(
        "consultant_id", consultant_id).eq("document_type", document_type).eq(
        "period_month", period_month).execute().data or []
    if dup:
        db.from_("consultant_documents").update(payload).eq("id", dup[0]["id"]).execute()
        # Replacing a document invalidates the FE declaration — re-signing required.
        db.from_("payroll_audit_log").delete().eq(
            "case_id", case_id).eq("event_type", "FE_DECLARATION_SIGNED").execute()
        await _audit_log(db, case_id, "DECLARATION_INVALIDATED", uploaded_by, user.get("id"),
                         _get_ip(request), {
            "reason": "Document replaced — re-declaration required",
            "document_type": document_type,
            "consultant_id": consultant_id,
        })
    else:
        db.from_("consultant_documents").insert({
            **payload,
            "case_id": case_id, "consultant_id": consultant_id,
            "consultant_name": consultant_name, "entity": entity,
            "period_month": period_month, "document_type": document_type,
            "cost_centre": cost_centre,
        }).execute()

    # (7) audit
    await _audit_log(db, case_id, "DOCUMENT_UPLOADED", uploaded_by, user.get("id"), _get_ip(request), {
        "consultant_id": consultant_id, "document_type": document_type,
        "filename": file.filename, "uploaded_by": uploaded_by,
        "replaced": bool(dup),
    })

    # (8) re-render the sighting panel
    return await _refresh_detail(case_id, db, request, user, _get_active_step(kase.get("status", "")))


# ─── Excluded-consultant document upload (late-stage cases) ─────────────────

@router.post("/cases/{case_id}/upload-excluded-document")
async def upload_excluded_document(
    case_id: str,
    request: Request,
    file: UploadFile = File(...),
    consultant_id: str = Form(...),
    consultant_name: str = Form(""),
    document_type: str = Form(...),
):
    user = get_current_user(request)
    db = get_db()

    kase = db.from_("payroll_cases").select("*").eq("id", case_id).single().execute().data
    if not kase:
        return HTMLResponse('<div class="error-msg">Case not found.</div>')
    if kase.get("status") not in _EXCL_PANEL_STATUSES:
        return HTMLResponse(
            f'<div class="error-msg">Resubmission upload is only available on closed cases. '
            f'Current status: {kase.get("status")}</div>'
        )

    from app.routers.ingest import VALID_DOC_TYPES
    document_type = (document_type or "").strip().upper()
    consultant_id = (consultant_id or "").strip()
    consultant_name = (consultant_name or consultant_id).strip()
    if not consultant_id:
        return HTMLResponse('<div class="error-msg">Consultant is required.</div>')
    if document_type not in VALID_DOC_TYPES:
        return HTMLResponse(f'<div class="error-msg">Invalid document type: {document_type}</div>')

    content = await file.read()
    import os as _os
    ALLOWED_EXTENSIONS = {".pdf", ".jpg", ".jpeg", ".png"}
    MAX_SIZE = 10 * 1024 * 1024
    ext = _os.path.splitext(file.filename or "")[1].lower()
    if ext not in ALLOWED_EXTENSIONS:
        return HTMLResponse('<div class="error-msg">Only PDF, JPG, and PNG files are accepted.</div>')
    if len(content) > MAX_SIZE:
        return HTMLResponse('<div class="error-msg">File is too large. Maximum size is 10MB.</div>')
    if not content:
        return HTMLResponse('<div class="error-msg">The uploaded file is empty.</div>')
    file_hash = _sha256(content)

    existing = db.from_("consultant_documents").select("*").eq("case_id", case_id).eq(
        "consultant_id", consultant_id).execute().data or []
    ref = existing[0] if existing else {}

    resolved_name = ref.get("consultant_name") or consultant_name
    entity        = ref.get("entity") or kase.get("entity", "")
    cost_centre   = ref.get("cost_centre")
    _raw_period   = ref.get("period_month") or kase.get("period", "")
    if len(_raw_period) >= 6 and _raw_period[:6].isdigit():
        period_month = f"{_raw_period[:4]}-{_raw_period[4:6]}"
    else:
        period_month = _raw_period

    now          = _now()
    uploaded_by  = user.get("name") or user.get("email", "")

    payload = {
        "filename":      file.filename or f"{document_type}.pdf",
        "file_data":     base64.b64encode(content).decode(),
        "file_hash":     file_hash,
        "hash_verified": True,
        "source":        "MANUAL_UPLOAD",
        "client_signed": False,
        "signed_by":     None,
        "valid_from":    None,
        "valid_to":      None,
        "po_value":      None,
        "po_currency":   None,
        "fe_sighted":    False,
        "fe_sighted_by": None,
        "fe_sighted_at": None,
        "uploaded_by":   uploaded_by,
        "uploaded_at":   now,
    }

    dup = db.from_("consultant_documents").select("id").eq("case_id", case_id).eq(
        "consultant_id", consultant_id).eq("document_type", document_type).eq(
        "period_month", period_month).execute().data or []
    if dup:
        db.from_("consultant_documents").update(payload).eq("id", dup[0]["id"]).execute()
        uploaded_doc_id = dup[0]["id"]
    else:
        ins = db.from_("consultant_documents").insert({
            **payload,
            "case_id": case_id, "consultant_id": consultant_id,
            "consultant_name": resolved_name, "entity": entity,
            "period_month": period_month, "document_type": document_type,
            "cost_centre": cost_centre,
        }).select("id").execute()
        uploaded_doc_id = (ins.data or [{}])[0].get("id")

    # Resubmission upload implies FE sighting — auto-sight the just-stored doc
    if uploaded_doc_id:
        db.from_("consultant_documents").update({
            "fe_sighted":    True,
            "fe_sighted_by": uploaded_by,
            "fe_sighted_at": now,
        }).eq("id", uploaded_doc_id).execute()

    # ── Readiness check: all required docs for this consultant present and sighted? ──
    groups     = _sighting_rows(db, str(case_id), kase)
    this_group = next((g for g in groups
                       if str(g.get("consultant_id", "")) == consultant_id), None)

    if this_group is None or not this_group.get("ready_to_complete"):
        # Still missing — log a non-RESUBMITTED event so the consultant stays in the panel
        await _audit_log(db, case_id, "RESUBMISSION_DOCUMENT_UPLOADED", uploaded_by,
                         user.get("id"), _get_ip(request), {
            "consultant_name": resolved_name,
            "consultant_id":   consultant_id,
            "document_type":   document_type,
            "filename":        file.filename,
            "missing_still":   (this_group or {}).get("missing_docs", []),
        })
        return await _refresh_detail(case_id, db, request, user,
                                     _get_active_step(kase.get("status", "")))

    # ── All docs ready → CONSULTANT_RESUBMITTED + mini-case creation ─────────────
    await _audit_log(db, case_id, "CONSULTANT_RESUBMITTED", uploaded_by, user.get("id"),
                     _get_ip(request), {
        "consultant_name": resolved_name,
        "consultant_id":   consultant_id,
        "document_type":   document_type,
        "filename":        file.filename,
        "note":            "All required documents present — creating mini-case for payment",
    })

    # Pull this consultant's employee dict from the original case's parsed_data
    emp_dict: dict | None = None
    parsed = kase.get("parsed_data") or {}
    for pool in [parsed.get("original_entities") or [], parsed.get("entities") or []]:
        for ent in pool:
            for emp in ent.get("employees", []):
                if str(emp.get("employeeId", "")) == consultant_id:
                    emp_dict = emp
                    break
            if emp_dict:
                break
        if emp_dict:
            break

    if emp_dict is None:
        emp_dict = {
            "employeeId": consultant_id, "name": resolved_name,
            "costCentre": cost_centre or "", "grossSalary": 0,
            "netSalary": 0, "ctcHexa": 0, "ctcHexaFile": 0,
        }

    original_ref    = kase.get("reference", case_id)
    original_entity = kase.get("entity", "")
    mini_ref        = f"{original_ref}-RESUB-{consultant_id}"
    mini_entities   = [{"sheetName": original_entity, "employees": [emp_dict],
                        "missingColumns": []}]
    # case_id=None, db=None → doc-gate checks skipped (already verified above)
    check_data = _build_check_data(mini_entities, case_id=None, db=None,
                                   currency=get_entity_currency(kase.get("entity", "")), country=get_entity_country(kase.get("entity", "")))

    mini_parsed = {
        "source":           "RESUBMISSION",
        "resubmission_of":  case_id,
        "original_run_ref": original_ref,
        "consultant_id":    consultant_id,
        "consultant_name":  resolved_name,
        "entities":         mini_entities,
        "skip_accrual":     True,
        "generated_by":     uploaded_by,
        "generated_at":     now,
    }

    try:
        insert_resp = db.from_("payroll_cases").insert({
            "reference":          mini_ref,
            "type":               kase.get("type", "CSI"),
            "entity":             original_entity,
            "entity_name":        kase.get("entity_name", ""),
            "period":             kase.get("period", ""),
            "seq_no":             1,
            "status":             "check_generated",
            "parsed_data":        mini_parsed,
            "check_data":         check_data,
            "check_generated_at": now,
            "uploaded_by_name":   uploaded_by,
            "uploaded_by_email":  user.get("email", ""),
            "uploaded_at":        now,
            "upload_ip":          _get_ip(request),
        }).select().execute()
    except Exception as e:
        return HTMLResponse(f'<div class="error-msg">Failed to create mini-case: {e}</div>')

    mini_kase = (insert_resp.data or [None])[0]
    if not mini_kase:
        return HTMLResponse('<div class="error-msg">Mini-case insert returned no data.</div>')
    new_case_id = str(mini_kase["id"])

    # Audit on new mini-case
    await _audit_log(db, new_case_id, "CASE_CREATED_FROM_RESUBMISSION",
                     uploaded_by, user.get("id"), _get_ip(request), {
        "original_case_id":   case_id,
        "original_reference": original_ref,
        "consultant_id":      consultant_id,
        "consultant_name":    resolved_name,
    })
    await _audit_log(db, new_case_id, "CHECK_GENERATED",
                     uploaded_by, user.get("id"), _get_ip(request), {
        "stamp":           f"Generated by: Hexa Check Engine | Ref: {mini_ref} | Generated: {now}",
        "consultantCount": check_data.get("consultantCount", 1),
        "flagCount":       check_data.get("flagCount", 0),
    })

    # Audit on original case — links the two cases for traceability
    await _audit_log(db, case_id, "RESUBMISSION_CASE_CREATED",
                     uploaded_by, user.get("id"), _get_ip(request), {
        "new_case_id":     new_case_id,
        "new_reference":   mini_ref,
        "consultant_id":   consultant_id,
        "consultant_name": resolved_name,
    })

    # Navigate FE to the new mini-case — lands at Step 3 (check_generated → approval)
    return HTMLResponse("", headers={"HX-Redirect": f"/cases/{new_case_id}"})


# ─── Resubmission: Mark as Sighted (new sighting flow) ───────────────────────

@router.post("/cases/{case_id}/resight-consultant")
async def resight_consultant(case_id: str, request: Request,
                             consultant_id: str = Form(...)):
    user = get_current_user(request)
    db = get_db()
    kase = db.from_("payroll_cases").select("*").eq("id", case_id).single().execute().data
    if not kase:
        return HTMLResponse('<div class="error-msg">Case not found.</div>')
    if kase.get("status") not in _EXCL_PANEL_STATUSES:
        return HTMLResponse(
            f'<div class="error-msg">Resubmission requires case status in closed statuses. '
            f'Current: {kase.get("status")}</div>')

    consultant_id = (consultant_id or "").strip()
    sr = db.from_("consultant_sighting").select("*").eq("case_id", case_id).eq(
        "employee_id", consultant_id).execute().data
    if not sr:
        return HTMLResponse(f'<div class="error-msg">Consultant {consultant_id} not found in sighting table.</div>')
    sr = sr[0]
    if sr.get("status") != "missing":
        return HTMLResponse(f'<div class="error-msg">Consultant is not marked missing — cannot resight.</div>')

    # Find employee dict in parsed_data
    parsed = kase.get("parsed_data") or {}
    emp_dict: dict | None = None
    for pool in [parsed.get("original_entities") or [], parsed.get("entities") or []]:
        for ent in pool:
            for emp in ent.get("employees", []):
                if str(emp.get("employeeId", "")).strip() == consultant_id:
                    emp_dict = emp
                    break
            if emp_dict:
                break
        if emp_dict:
            break
    if emp_dict is None:
        emp_dict = {
            "employeeId": consultant_id, "name": sr.get("consultant_name", consultant_id),
            "costCentre": "", "grossSalary": 0, "netSalary": 0, "ctcHexa": 0, "ctcHexaFile": 0,
        }

    now = _now()
    uploaded_by = user.get("name") or user.get("email") or "unknown"
    original_ref = kase.get("reference", case_id)
    original_entity = kase.get("entity", "")
    mini_ref = f"{original_ref}-RESUB-{consultant_id}"
    mini_entities = [{"sheetName": original_entity, "employees": [emp_dict], "missingColumns": []}]
    check_data = _build_check_data(mini_entities, case_id=None, db=None,
                                   currency=get_entity_currency(kase.get("entity", "")), country=get_entity_country(kase.get("entity", "")))
    mini_parsed = {
        "source": "RESUBMISSION",
        "resubmission_of": case_id,
        "original_run_ref": original_ref,
        "consultant_id": consultant_id,
        "consultant_name": sr.get("consultant_name", consultant_id),
        "entities": mini_entities,
        "skip_accrual": True,
        "generated_by": uploaded_by,
        "generated_at": now,
    }

    try:
        insert_resp = db.from_("payroll_cases").insert({
            "reference": mini_ref,
            "type": kase.get("type", "CSI"),
            "entity": original_entity,
            "entity_name": kase.get("entity_name", ""),
            "period": kase.get("period", ""),
            "seq_no": 1,
            "status": "check_generated",
            "parsed_data": mini_parsed,
            "check_data": check_data,
            "check_generated_at": now,
            "uploaded_by_name": uploaded_by,
            "uploaded_by_email": user.get("email", ""),
            "uploaded_at": now,
            "upload_ip": _get_ip(request),
        }).select().execute()
    except Exception as e:
        return HTMLResponse(f'<div class="error-msg">Failed to create mini-case: {e}</div>')

    mini_kase = (insert_resp.data or [None])[0]
    if not mini_kase:
        return HTMLResponse('<div class="error-msg">Mini-case insert returned no data.</div>')
    new_case_id = str(mini_kase["id"])

    # Update sighting row to sighted
    db.from_("consultant_sighting").update({
        "status": "sighted", "sighted_by": uploaded_by, "sighted_at": now,
    }).eq("case_id", case_id).eq("employee_id", consultant_id).execute()

    await _audit_log(db, case_id, "CONSULTANT_RESUBMITTED", uploaded_by, user.get("id"),
                     _get_ip(request), {
        "consultant_id": consultant_id,
        "consultant_name": sr.get("consultant_name", consultant_id),
        "note": "Mark as Sighted via resight flow — mini-case created",
    })
    await _audit_log(db, new_case_id, "CASE_CREATED_FROM_RESUBMISSION",
                     uploaded_by, user.get("id"), _get_ip(request), {
        "original_case_id": case_id,
        "original_reference": original_ref,
        "consultant_id": consultant_id,
        "consultant_name": sr.get("consultant_name", consultant_id),
    })
    await _audit_log(db, new_case_id, "CHECK_GENERATED",
                     uploaded_by, user.get("id"), _get_ip(request), {
        "stamp": f"Generated by: Hexa Check Engine | Ref: {mini_ref} | Generated: {now}",
        "consultantCount": check_data.get("consultantCount", 1),
        "flagCount": check_data.get("flagCount", 0),
    })
    await _audit_log(db, case_id, "RESUBMISSION_CASE_CREATED",
                     uploaded_by, user.get("id"), _get_ip(request), {
        "new_case_id": new_case_id,
        "new_reference": mini_ref,
        "consultant_id": consultant_id,
        "consultant_name": sr.get("consultant_name", consultant_id),
    })

    return HTMLResponse("", headers={"HX-Redirect": f"/cases/{new_case_id}"})


@router.post("/cases/{case_id}/undo-sighting")
async def undo_sighting(case_id: str, request: Request,
                        consultant_id: str = Form(...)):
    """Revert a consultant from 'sighted' back to 'missing' so they can go
    through Mark-as-Sighted again — for when their resubmission mini-case
    (created by resight_consultant) no longer exists, e.g. it was deleted
    before a bank file was ever generated for it. Refuses to run while an
    existing mini-case is still live, since un-sighting underneath an
    in-flight payment run would create an inconsistent state."""
    user = get_current_user(request)
    db = get_db()
    kase = db.from_("payroll_cases").select("*").eq("id", case_id).single().execute().data
    if not kase:
        return HTMLResponse('<div class="error-msg">Case not found.</div>')
    if kase.get("status") not in _EXCL_PANEL_STATUSES:
        return HTMLResponse(
            f'<div class="error-msg">Undo sighting requires case status in closed statuses. '
            f'Current: {kase.get("status")}</div>')

    consultant_id = (consultant_id or "").strip()
    sr = db.from_("consultant_sighting").select("*").eq("case_id", case_id).eq(
        "employee_id", consultant_id).execute().data
    if not sr:
        return HTMLResponse(f'<div class="error-msg">Consultant {consultant_id} not found in sighting table.</div>')
    sr = sr[0]
    if sr.get("status") != "sighted":
        return HTMLResponse('<div class="error-msg">Consultant is not marked sighted — nothing to undo.</div>')

    rlogs = db.from_("payroll_audit_log").select("metadata").eq(
        "case_id", case_id).eq("event_type", "RESUBMISSION_CASE_CREATED").execute().data or []
    for rl in rlogs:
        md = rl.get("metadata") or {}
        if str(md.get("consultant_id", "")) != consultant_id:
            continue
        ncid = md.get("new_case_id", "")
        if ncid and db.from_("payroll_cases").select("id").eq("id", ncid).execute().data:
            return HTMLResponse(
                f'<div class="error-msg">Cannot undo — resubmission case {md.get("new_reference", ncid)} '
                f'still exists for this consultant. Delete that case first if it should not proceed.</div>')

    now = _now()
    by = user.get("name") or user.get("email") or "unknown"
    db.from_("consultant_sighting").update({
        "status": "missing", "sighted_by": by, "sighted_at": now,
    }).eq("case_id", case_id).eq("employee_id", consultant_id).execute()

    await _audit_log(db, case_id, "CONSULTANT_SIGHTING_UNDONE", by, user.get("id"), _get_ip(request), {
        "consultant_id": consultant_id,
        "consultant_name": sr.get("consultant_name", consultant_id),
        "note": "Sighting undone — reverted to missing so Mark as Sighted can be redone "
                "(prior resubmission case no longer exists)",
    })

    return await _refresh_detail(case_id, db, request, user, _get_active_step(kase.get("status", "")))


# ─── Step 2 (ingested): FE declaration (PIN-signed) ──────────────────────────

_FE_DECLARATION_TEXT = (
    "I confirm that I have reviewed and sighted all supporting documents for this run. "
    "Timesheets are client-signed and cover the billing period. POs/contracts are active "
    "and amounts are within authorised limits. Statutory computations have been verified "
    "against applicable rate tables. Bank account details have been verified. I am satisfied "
    "this run is accurate, complete, and authorised for payment."
)


@router.post("/cases/{case_id}/sign-declaration")
async def sign_declaration(case_id: str, request: Request, pin: str = Form(...)):
    user = get_current_user(request)
    db = get_db()
    resp = db.from_("payroll_cases").select("*").eq("id", case_id).single().execute()
    kase = resp.data
    if not kase:
        return HTMLResponse('<div class="error-msg">Case not found.</div>')
    if kase.get("status") != "documents_pending_review":
        return HTMLResponse(f'<div class="error-msg">The declaration can only be signed while a case is '
                            f'pending document review. Current: {kase["status"]}</div>')

    # Verify the PIN against the logged-in user's password — same bcrypt pattern as auth.py.
    email = (user.get("email") or "").lower().strip()
    urow = db.from_("users").select("*").eq("email", email).single().execute().data
    if not urow or not urow.get("password_hash"):
        return HTMLResponse('<div class="error-msg">No password set for your account — cannot sign.</div>')
    try:
        ok = bcrypt.checkpw((pin or "").encode(), urow["password_hash"].encode())
    except Exception:
        ok = False
    if not ok:
        return HTMLResponse('<div class="error-msg">Incorrect PIN — the declaration was not signed.</div>')

    # Prevent double-signing.
    existing = db.from_("payroll_audit_log").select("id").eq(
        "case_id", case_id).eq("event_type", "FE_DECLARATION_SIGNED").limit(1).execute()
    if existing.data:
        return HTMLResponse('<div class="error-msg">The FE declaration has already been signed for this case.</div>')

    now = _now()
    await _audit_log(db, case_id, "FE_DECLARATION_SIGNED", user.get("name") or email,
                     user.get("id"), _get_ip(request), {
        "case_id": case_id,
        "declared_by_name": user.get("name") or email,
        "declared_by_email": email,
        "signed_at": now,
        "declaration_text": _FE_DECLARATION_TEXT,
    })

    return await _refresh_detail(case_id, db, request, user, _get_active_step(kase.get("status", "")))


# ─── Step 2b: Return to preparer ─────────────────────────────────────────────

@router.post("/cases/{case_id}/return-to-preparer")
async def return_to_preparer(case_id: str, request: Request):
    user = get_current_user(request)
    db = get_db()
    resp = db.from_("payroll_cases").select("*").eq("id", case_id).single().execute()
    kase = resp.data
    if not kase:
        return HTMLResponse('<div class="error-msg">Case not found.</div>')
    if kase.get("status") != "check_generated":
        return HTMLResponse(f'<div class="error-msg">Can only return cases in check_generated status. Current: {kase["status"]}</div>')

    check = kase.get("check_data") or {}
    if not check.get("flagCount", 0):
        return HTMLResponse('<div class="error-msg">No exceptions flagged — nothing to return to preparer.</div>')

    now = _now()
    returned_by = user.get("name") or user.get("email", "")
    db.from_("payroll_cases").update({
        "status": "returned",
        "check_data": None,  # clear check so they must re-generate after re-upload
    }).eq("id", case_id).execute()

    await _audit_log(db, case_id, "RETURNED_TO_PREPARER", returned_by, user.get("id"), _get_ip(request), {
        "returnedBy": returned_by,
        "flagCount": check.get("flagCount"),
        "flags": check.get("flags", []),
        "stamp": f"Returned by: {returned_by} | Flags: {check.get('flagCount')} | Date-Time: {now}",
    })

    try:
        email_return_to_preparer(kase.get("uploaded_by_email", ""), kase, returned_by)
    except Exception:
        pass

    # Notify arrangers when a CSI case is returned so they can fix consultant data
    if kase.get("type") == "CSI":
        try:
            email_arranger_exceptions(_get_arranger_emails(db, get_entity_country(kase.get("entity", ""))), kase)
        except Exception:
            pass

    return await _refresh_detail(case_id, db, request, user, 1)


# ─── Step 1b: Re-upload (after return to preparer) ────────────────────────────

@router.post("/cases/{case_id}/reupload")
async def reupload_case(
    case_id: str,
    request: Request,
    file: UploadFile = File(...),
):
    user = get_current_user(request)
    db = get_db()
    resp = db.from_("payroll_cases").select("*").eq("id", case_id).single().execute()
    kase = resp.data
    if not kase:
        return HTMLResponse('<div class="error-msg">Case not found.</div>')
    if kase.get("status") not in ("returned", "uploaded"):
        return HTMLResponse(f'<div class="error-msg">Re-upload only allowed for returned cases. Current: {kase["status"]}</div>')
    if not file or not file.filename.endswith((".xlsx", ".xls", ".xlsm")):
        return HTMLResponse('<div class="error-msg">Please upload an Excel file (.xlsx, .xlsm, or .xls).</div>')

    content = await file.read()
    try:
        if kase.get("type") == "PAYROLL" and get_entity_country(kase.get("entity", "")) != "NP":
            parsed_entities = parse_payroll_excel_buffer(content)
        else:
            parsed_entities = parse_excel_buffer(content, get_entity_country(kase.get("entity", "")))
            if get_entity_country(kase.get("entity", "")) == "NP":
                parsed_entities = np_entities_for_case(parsed_entities, kase.get("type") or "CSI")
    except Exception as e:
        return HTMLResponse(f'<div class="error-msg">Parse error: {str(e)}</div>')

    if not parsed_entities:
        return HTMLResponse('<div class="error-msg">No valid data found. Check column headers.</div>')

    airtable_list = None
    # Raw Airtable for statutory enrichment (nationality/contract type/EPF
    # scheme — consultant_master doesn't carry these fields). Bank-detail
    # matching below deliberately excludes Airtable: it's deprecated and can
    # carry stale/duplicate Employee IDs that collide with a clean
    # consultant_master record, making the match ambiguous and silently
    # excluding someone who actually has valid bank data on file.
    try:
        at = await fetch_airtable_consultants()
    except Exception:
        at = []
    get_statutory_module(get_entity_country(kase.get("entity", ""))).enrich(
        parsed_entities, at, period=kase.get("period"))

    try:
        airtable_list = build_consultant_list(db, [])
    except Exception:
        airtable_list = None

    check_data = (
        _build_check_data_payroll(parsed_entities)
        if kase.get("type") == "PAYROLL" and get_entity_country(kase.get("entity", "")) != "NP"
        else _build_check_data(parsed_entities, airtable_list,
                               currency=get_entity_currency(kase.get("entity", "")), country=get_entity_country(kase.get("entity", "")))
    )

    file_hash = _sha256(content)
    ip = _get_ip(request)
    now = _now()
    uploader = user.get("name") or user.get("email", "")

    db.from_("payroll_cases").update({
        "status":             "check_generated",
        "original_file_name": file.filename,
        "original_file_hash": file_hash,
        "parsed_data":        {"entities": parsed_entities},
        "check_data":         check_data,
        "check_generated_at": now,
        "zoho_journal_ids":   [],
        "uploaded_at":        now,
        "uploaded_by_id":     str(user.get("id", "")),
        "uploaded_by_name":   uploader,
        "uploaded_by_email":  user.get("email", ""),
        "upload_ip":          ip,
    }).eq("id", case_id).execute()

    await _audit_log(db, case_id, "REUPLOAD", uploader, user.get("id"), ip, {
        "fileName": file.filename, "fileHash": file_hash,
        "stamp": f"Re-uploaded by: {uploader} | Date-Time: {now} | IP: {ip} | File: {file.filename}",
        "entityCount": len(parsed_entities),
    })
    await _audit_log(db, case_id, "CHECK_GENERATED", uploader, user.get("id"), ip, {
        "stamp": f"Auto-generated by: Hexa Check Engine | Ref: {kase['reference']} | Generated: {now}",
        "consultantCount": check_data["consultantCount"], "flagCount": check_data["flagCount"],
    })

    # Notify arrangers when a CSI re-upload still has exceptions
    if kase.get("type") == "CSI" and check_data.get("flagCount", 0) > 0:
        fresh = {**kase, "check_data": check_data}
        try:
            email_arranger_exceptions(_get_arranger_emails(db, get_entity_country(kase.get("entity", ""))), fresh)
        except Exception:
            pass

    return await _refresh_detail(case_id, db, request, user, 3)


# ─── Step 3a: Send check approval ────────────────────────────────────────────

@router.post("/cases/{case_id}/send-check-approval")
async def send_check_approval(case_id: str, request: Request):
    user = get_current_user(request)
    db = get_db()
    resp = db.from_("payroll_cases").select("*").eq("id", case_id).single().execute()
    kase = resp.data
    if not kase:
        return HTMLResponse('<div class="error-msg">Case not found.</div>')
    if kase.get("status") != "check_generated":
        return await _refresh_detail(case_id, db, request, user, _get_active_step(kase.get("status","")))

    reviewer = _resolve_reviewer(kase)
    # No reviewer step for this entity: the first (and only) check sign-off is
    # the final approver's, so the case starts at "Pending Final Approver".
    role, role_label, sent_status = (("reviewer", "First Reviewer", "check_approval_sent") if reviewer
                                     else ("final", "Final Approver", "check_reviewer_approved"))
    reviewer = reviewer or APPROVERS["final"]

    # Wrap the token insert like send_payment_approval does: if this throws, the
    # whole request would 500 and htmx — which never swaps on a non-2xx — would
    # leave the "Send for Approval" click looking completely dead. Instead we
    # record the error and re-render the panel so the user actually sees it.
    token = secrets.token_hex(32)
    try:
        db.from_("payroll_approval_tokens").insert({
            "case_id": case_id, "step": 3,
            "approver_email": reviewer["email"],
            "approver_name": reviewer["name"],
            "approver_role": role, "token": token, "status": "pending",
        }).execute()
    except Exception as e:
        logger.exception("Failed to create %s approval token for case %s", role, case_id)
        await _audit_log(db, case_id, "CHECK_APPROVAL_ERROR", user.get("name") or user.get("email"), user.get("id"), _get_ip(request), {"error": str(e)})
        return await _refresh_detail(case_id, db, request, user, 3)

    base_url = f"{APP_URL}/api/payroll-cases/approve/{token}"
    email_ok = True
    try:
        email_check_approval(
            reviewer["email"], reviewer["name"], role_label,
            kase, f"{base_url}?action=approve", f"{base_url}?action=reject"
        )
    except Exception as e:
        # Email delivery is best-effort — the status still advances. Log it and
        # record an audit event so the Step 3 panel can warn that the reviewer
        # was NOT actually notified (instead of claiming the email went out).
        email_ok = False
        logger.exception("Failed to send check-approval email for case %s to %s", case_id, reviewer["email"])
        await _audit_log(db, case_id, "CHECK_APPROVAL_EMAIL_FAILED", user.get("name") or user.get("email"), user.get("id"), _get_ip(request), {"to": reviewer["email"], "role": role, "error": str(e)})
    if email_ok:
        await _audit_log(db, case_id, "CHECK_APPROVAL_EMAIL_SENT", user.get("name") or user.get("email"), user.get("id"), _get_ip(request), {"to": reviewer["email"], "role": role})

    now = _now()
    db.from_("payroll_cases").update({
        "status": sent_status, "check_approval_sent_at": now,
    }).eq("id", case_id).execute()

    await _audit_log(db, case_id, "CHECK_APPROVAL_SENT", user.get("name") or user.get("email"), user.get("id"), _get_ip(request), {"sentTo": reviewer["email"]})

    # Zoho accrual posting is intentionally NOT done inline here — it is slow
    # (one API call per employee) and would hold the HTTP response, leaving the
    # page spinner up long after the status has actually changed. The status is
    # already updated above, so we return immediately; the Step 3 panel then
    # auto-fires POST /post-accrual once to book the accrual in its own request.
    return await _refresh_detail(case_id, db, request, user, 3)


_MARGIN_KEYS = ("totalMgmtFee", "mgmtFeeDerivedCount", "gpMarginPct", "markupPct")


def _refresh_margin_figures(db, kase: dict) -> dict:
    """Recompute the management fee, margin and markup of a CSI case from its
    stored rows before an email is resent, so a case checked before the
    Billing − CTC Client fallback (2026-12-30) no longer shows 0.0%. Only
    these figures change; nothing else in the check, the token or the status."""
    if kase.get("type", "CSI") == "PAYROLL":
        return kase
    try:
        fresh = _build_check_data((kase.get("parsed_data") or {}).get("entities", []),
                                  currency=get_entity_currency(kase.get("entity", "")),
                                  country=get_entity_country(kase.get("entity", "")))
        check = dict(kase.get("check_data") or {})
        if all(check.get(k) == fresh.get(k) for k in _MARGIN_KEYS):
            return kase
        check.update({k: fresh.get(k) for k in _MARGIN_KEYS})
        db.from_("payroll_cases").update({"check_data": check}).eq("id", kase["id"]).execute()
        return {**kase, "check_data": check}
    except Exception:
        logger.exception("Margin refresh failed for case %s", kase.get("id"))
        return kase


# ─── Step 3a1: Resend the approval email (retry after a Resend failure) ───────

@router.post("/cases/{case_id}/resend-check-email")
async def resend_check_email(case_id: str, request: Request):
    user = get_current_user(request)
    db = get_db()
    resp = db.from_("payroll_cases").select("*").eq("id", case_id).single().execute()
    kase = resp.data
    if not kase:
        return HTMLResponse('<div class="error-msg">Case not found.</div>')
    if kase.get("status") not in ("check_approval_sent", "check_reviewer_approved"):
        return await _refresh_detail(case_id, db, request, user, _get_active_step(kase.get("status", "")))

    # Reviewer step removed since this was sent: rerouting already emails the
    # final approver, so there is nothing left to resend.
    if (await _skip_removed_reviewer(db, kase, user.get("name") or user.get("email")))["status"] != kase["status"]:
        return await _refresh_detail(case_id, db, request, user, 3)

    # Re-send against the existing pending token — no new token, no status change,
    # so the single-use approve/reject links already issued stay valid.
    tok_resp = (db.from_("payroll_approval_tokens")
                .select("*").eq("case_id", case_id).eq("step", 3).eq("status", "pending")
                .order("created_at", desc=True).execute())
    tok = (tok_resp.data or [None])[0]
    if not tok:
        await _audit_log(db, case_id, "CHECK_APPROVAL_EMAIL_FAILED", user.get("name") or user.get("email"), user.get("id"), _get_ip(request), {"error": "No pending approval token to resend"})
        return await _refresh_detail(case_id, db, request, user, 3)

    kase = _refresh_margin_figures(db, kase)
    base_url = f"{APP_URL}/api/payroll-cases/approve/{tok['token']}"
    is_final = tok["approver_role"] == "final"
    try:
        email_check_approval(
            tok["approver_email"], tok["approver_name"],
            "Final Approver" if is_final else "First Reviewer",
            {**kase, "check_reviewer_name": kase.get("check_reviewer_name")} if is_final else kase,
            f"{base_url}?action=approve", f"{base_url}?action=reject",
        )
        await _audit_log(db, case_id, "CHECK_APPROVAL_EMAIL_SENT", user.get("name") or user.get("email"), user.get("id"), _get_ip(request), {"to": tok["approver_email"], "role": tok["approver_role"], "resend": True})
    except Exception as e:
        logger.exception("Resend of check-approval email failed for case %s to %s", case_id, tok["approver_email"])
        await _audit_log(db, case_id, "CHECK_APPROVAL_EMAIL_FAILED", user.get("name") or user.get("email"), user.get("id"), _get_ip(request), {"to": tok["approver_email"], "role": tok["approver_role"], "error": str(e), "resend": True})

    return await _refresh_detail(case_id, db, request, user, 3)


# ─── Step 3a2: Manual accrual post (retry) ───────────────────────────────────

@router.post("/cases/{case_id}/post-accrual")
async def post_accrual_manual(case_id: str, request: Request):
    user = get_current_user(request)
    db = get_db()
    resp = db.from_("payroll_cases").select("*").eq("id", case_id).single().execute()
    kase = resp.data
    if not kase:
        return HTMLResponse('<div class="error-msg">Case not found.</div>')

    ALLOWED = {"check_approval_sent", "check_reviewer_approved", "check_approved",
               "bank_file_generated", "bank_uploaded", "payment_approval_sent",
               "payment_approved", "payment_rejected", "zoho_posted"}
    if kase.get("status") not in ALLOWED:
        return await _refresh_detail(case_id, db, request, user, 3)

    # Cost and revenue accruals are guarded separately so a retry posts only the
    # part that hasn't succeeded — never a duplicate Zoho journal.
    logs_resp = db.from_("payroll_audit_log").select("event_type,metadata").eq("case_id", case_id).execute()
    cost_done, rev_done, rev_posted_clients, rev_posted_people = False, False, set(), set()
    for log in (logs_resp.data or []):
        meta = log.get("metadata") or {}
        if log.get("event_type") == "ZOHO_ACCRUAL_AUTO":
            cost_done = cost_done or bool(meta.get("success"))
        elif log.get("event_type") == "ZOHO_REVENUE_ACCRUAL":
            rev_done = rev_done or bool(meta.get("success"))
            rev_posted_clients.update(meta.get("posted_clients") or [])
            rev_posted_people.update(meta.get("posted_people") or [])
    if cost_done and rev_done:
        return await _refresh_detail(case_id, db, request, user, 3)

    # Resubmission cases skip the accrual journal — CTC already posted in original run
    skip_accrual = (kase.get("parsed_data") or {}).get("skip_accrual", False)
    if skip_accrual:
        await _audit_log(db, case_id, "ZOHO_ACCRUAL_STARTED",
                         user.get("name") or user.get("email"), user.get("id"), _get_ip(request), {})
        await _audit_log(db, case_id, "ACCRUAL_SKIPPED", "System", None, None, {
            "reason": "Resubmission case — accrual already posted in original case",
            "original_case_id": (kase.get("parsed_data") or {}).get("resubmission_of"),
        })
        await _audit_log(db, case_id, "ZOHO_ACCRUAL_AUTO",
                         user.get("name") or user.get("email"), user.get("id"), _get_ip(request),
                         {"success": True, "resubmission_skip": True})
        await _audit_log(db, case_id, "ZOHO_REVENUE_ACCRUAL", "System", None, None,
                         {"success": True, "resubmission_skip": True})
        return await _refresh_detail(case_id, db, request, user, 3)

    # Mark in-progress BEFORE the slow Zoho work so the 3s detail poller sees
    # the accrual is already running and suppresses its auto-fire — otherwise a
    # second concurrent post-accrual could double-post the journal entry.
    await _audit_log(db, case_id, "ZOHO_ACCRUAL_STARTED", user.get("name") or user.get("email"), user.get("id"), _get_ip(request), {})

    case_type = kase.get("type", "CSI")
    if not cost_done:
        try:
            if case_type == "PAYROLL":
                accrual_result = await _auto_book_accruals_payroll(kase, db)
            else:
                accrual_result = await _auto_book_accruals(kase, db)
        except Exception as e:
            accrual_result = {"success": False, "error": str(e)}

        await _audit_log(db, case_id, "ZOHO_ACCRUAL_AUTO",
                         user.get("name") or user.get("email"), user.get("id"),
                         _get_ip(request), accrual_result)

    if not rev_done:
        try:
            revenue_result = await _auto_book_revenue_accrual(kase, db, rev_posted_clients, rev_posted_people)
        except Exception as e:
            revenue_result = {"success": False, "error": str(e)}
        await _audit_log(db, case_id, "ZOHO_REVENUE_ACCRUAL",
                         user.get("name") or user.get("email"), user.get("id"),
                         _get_ip(request), revenue_result)

    return await _refresh_detail(case_id, db, request, user, 3)


# ─── Step 3a2b: PTHIT held consultants (partial posting) ─────────────────────

@router.post("/cases/{case_id}/fix-held")
async def fix_held(case_id: str, request: Request):
    """Finance supplies what a held PTHIT consultant's journal is missing —
    the kind of their Non-Taxable Deduction, or their Total Billing — after
    the check is approved, so Retry can post them. Nothing paid changes: the
    kind only picks the Zoho account, and billing only feeds the revenue
    accrual. Every change is audit-logged with its old value."""
    user = get_current_user(request)
    db = get_db()
    kase = db.from_("payroll_cases").select("*").eq("id", case_id).single().execute().data
    if not kase:
        return HTMLResponse('<div class="error-msg">Case not found.</div>')
    if get_entity_country(kase.get("entity", "")) != "ID":
        return HTMLResponse('<div class="error-msg">Held consultants are for PTHIT cases only.</div>')
    if user.get("role") == "arranger":
        return HTMLResponse('<div class="error-msg">Held consultants are fixed by Finance, not the preparer.</div>')
    logs = db.from_("payroll_audit_log").select("event_type,metadata").eq("case_id", case_id) \
        .order("created_at").execute().data or []
    held = {h["key"]: h for h in _id_held_rows(kase, logs) if h.get("fix")}
    form = await request.form()
    parsed = kase.get("parsed_data") or {}
    changes, errors = [], []
    for key, h in held.items():
        value = str(form.get(f"{h['fix']}_{key}") or "").strip()
        if not value:
            continue
        m = _re.fullmatch(r"e(\d+)_(\d+)", key)
        try:
            emp = parsed["entities"][int(m.group(1))]["employees"][int(m.group(2))]
        except (AttributeError, IndexError, KeyError, TypeError):
            continue
        if _id_person_name(emp) != h["name"]:
            errors.append(f"{h['name']}: the case's rows changed — reload the page")
            continue
        if h["fix"] == "kind":
            kinds, problem = parse_id_deduction_kinds(value, "", float(emp.get("nonTaxableDeduction") or 0))
            if problem:
                errors.append(f"{h['name']}: {problem.split(' Write its kind')[0]}")
                continue
            changes.append({"name": h["name"], "field": "Non-Taxable Deduction Type",
                            "old": emp.get("nonTaxableDeductionType") or "", "new": value})
            emp.update({"nonTaxableDeductionType": value, "nonTaxableDeductions": kinds,
                        "nonTaxableDeductionProblem": ""})
        else:
            try:
                amount = round(float(value.replace(",", "")), 2)
            except ValueError:
                amount = 0
            if amount <= 0:
                errors.append(f"{h['name']}: Total Billing must be a positive amount")
                continue
            changes.append({"name": h["name"], "field": "Total Billing",
                            "old": emp.get("totalBilling") or 0, "new": amount})
            emp["totalBilling"] = amount
    if changes:
        db.from_("payroll_cases").update({"parsed_data": parsed}).eq("id", case_id).execute()
        await _audit_log(db, case_id, "HELD_CONSULTANT_FIXED", user.get("name") or user.get("email"),
                         user.get("id"), _get_ip(request), {"changes": changes})
    resp = await _refresh_detail(case_id, db, request, user, 3)
    if errors:
        note = "".join(f"<li>{html_escape(e)}</li>" for e in errors)
        return HTMLResponse(f'<div class="error-msg"><ul style="margin:0;padding-left:16px">{note}</ul></div>'
                            + bytes(resp.body).decode())
    return resp


# ─── Step 3a3: Finance review of 13th month (AWS) payout differences ─────────

@router.post("/cases/{case_id}/approve-aws-diff")
async def approve_aws_diff(case_id: str, request: Request):
    """Finance confirms the 13th month paid-vs-accrued differences
    (_aws_review_problem) so the accrual can post. The review records the
    exact differences it saw; preparers (arrangers) can't give it."""
    user = get_current_user(request)
    db = get_db()
    kase = db.from_("payroll_cases").select("*").eq("id", case_id).single().execute().data
    if not kase:
        return HTMLResponse('<div class="error-msg">Case not found.</div>')
    if user.get("role") == "arranger":
        return HTMLResponse('<div class="error-msg">The 13th month difference must be reviewed by Finance, '
                            'not the preparer.</div>')
    employees = [emp for ent in (kase.get("parsed_data") or {}).get("entities", [])
                 for emp in ent.get("employees", [])]
    diffs = _aws_differences(employees)
    if diffs:
        await _audit_log(db, case_id, "AWS_DIFF_APPROVED", user.get("name") or user.get("email"),
                         user.get("id"), _get_ip(request), {"differences": diffs})
    return await _refresh_detail(case_id, db, request, user, 3)


# ─── Step 3b: Email approve/reject token ─────────────────────────────────────

@router.get("/api/payroll-cases/approve/{token}")
async def email_approve(token: str, action: str = "approve"):
    if action not in ("approve", "reject"):
        return HTMLResponse(_approval_page_html("Invalid Link", "#ef4444", "Invalid action."))

    db = get_db()
    if not db:
        return HTMLResponse(_approval_page_html("Unavailable", "#ef4444", "Service temporarily unavailable."))

    tok_resp = db.from_("payroll_approval_tokens").select("*, payroll_cases(*)").eq("token", token).execute()
    tok = (tok_resp.data or [None])[0]
    if not tok:
        return HTMLResponse(_approval_page_html("Not Found", "#ef4444", "This approval link is invalid or expired."))

    # This entity's reviewer step was removed after the link went out: the
    # reviewer can no longer approve or reject — hand the case to the final
    # approver (no-op if that already happened, e.g. someone opened the case).
    if (tok.get("approver_role") == "reviewer" and tok.get("status") in ("pending", "superseded")
            and _resolve_reviewer(tok["payroll_cases"] or {}) is None):
        await _skip_removed_reviewer(db, tok["payroll_cases"], tok.get("approver_name") or "System")
        return HTMLResponse(_approval_page_html("Link No Longer Valid", "#6366f1",
            f"The reviewer step for {tok['payroll_cases'].get('entity')} has been removed. "
            f"This check has been sent directly to {APPROVERS['final']['name']} for approval."))
    if tok.get("status") == "superseded":
        return HTMLResponse(_approval_page_html("Link No Longer Valid", "#6366f1",
            "The bank file for this case was corrected and regenerated after this approval request was sent. "
            "Please check the case for a fresh approval request."))
    if tok.get("status") != "pending":
        return HTMLResponse(_approval_page_html(f"Already {tok['status']}", "#6366f1", "This approval was already recorded."))

    kase = tok["payroll_cases"]
    now = _now()

    if action == "reject":
        try:
            db.from_("payroll_approval_tokens").update({"status": "rejected", "action_at": now}).eq("id", tok["id"]).execute()
            db.from_("payroll_cases").update({
                "status": "check_rejected", "check_rejected_at": now,
                "check_rejection_reason": f"Rejected by {tok['approver_name']} at {now}",
            }).eq("id", kase["id"]).execute()
        except Exception:
            logger.exception("Failed to record check rejection for case %s", kase["id"])
            return HTMLResponse(_approval_page_html("Error", "#ef4444", "Something went wrong recording this rejection. Please try again or contact support."))
        await _audit_log(db, kase["id"], "CHECK_REJECTED", tok["approver_name"], None, None, {"role": tok["approver_role"], "stamp": f"Rejected by: {tok['approver_name']} | Date-Time: {now}"})
        return HTMLResponse(_approval_page_html("Rejected", "#ef4444", f"Check file for {kase['reference']} has been rejected."))

    # Approve
    try:
        db.from_("payroll_approval_tokens").update({"status": "approved", "action_at": now}).eq("id", tok["id"]).execute()
    except Exception:
        logger.exception("Failed to record approval for case %s", kase["id"])
        return HTMLResponse(_approval_page_html("Error", "#ef4444", "Something went wrong recording this approval. Please try again or contact support."))
    await _audit_log(db, kase["id"], f"CHECK_{tok['approver_role'].upper()}_APPROVED", tok["approver_name"], None, None, {"stamp": f"Approved by: {tok['approver_name']} | Role: {tok['approver_role']} | Date-Time: {now}"})

    if tok["approver_role"] == "reviewer":
        try:
            db.from_("payroll_cases").update({
                "status": "check_reviewer_approved",
                "check_reviewer_name": tok["approver_name"],
                "check_reviewer_approved_at": now,
            }).eq("id", kase["id"]).execute()

            next_token = secrets.token_hex(32)
            db.from_("payroll_approval_tokens").insert({
                "case_id": kase["id"], "step": 3,
                "approver_email": APPROVERS["final"]["email"],
                "approver_name": APPROVERS["final"]["name"],
                "approver_role": "final", "token": next_token, "status": "pending",
            }).execute()
        except Exception:
            logger.exception("Failed to advance case %s to final approval after reviewer sign-off", kase["id"])
            return HTMLResponse(_approval_page_html("Error", "#ef4444", "Your approval was recorded, but something went wrong notifying the final approver. Please contact support."))

        base_url = f"{APP_URL}/api/payroll-cases/approve/{next_token}"
        try:
            email_check_approval(
                APPROVERS["final"]["email"], APPROVERS["final"]["name"], "Final Approver",
                {**kase, "check_reviewer_name": tok["approver_name"]},
                f"{base_url}?action=approve", f"{base_url}?action=reject",
            )
            await _audit_log(db, kase["id"], "CHECK_APPROVAL_EMAIL_SENT", tok["approver_name"], None, None, {"to": APPROVERS["final"]["email"], "role": "final"})
        except Exception as e:
            logger.exception("Failed to send final-approver email for case %s to %s", kase["id"], APPROVERS["final"]["email"])
            await _audit_log(db, kase["id"], "CHECK_APPROVAL_EMAIL_FAILED", tok["approver_name"], None, None, {"to": APPROVERS["final"]["email"], "role": "final", "error": str(e)})

        return HTMLResponse(_approval_page_html("Approved", "#22c55e", f"Thank you {tok['approver_name']}. The final approver has been notified."))

    # Final approver
    cert = {
        "type": "CSI_CHECK_APPROVAL", "reference": kase["reference"],
        "approvedBy": tok["approver_name"], "reviewedBy": kase.get("check_reviewer_name"),
        "entity": kase.get("entity_name") or kase.get("entity"), "period": kase.get("period"),
        "consultantCount": (kase.get("check_data") or {}).get("consultantCount"),
        "ctcTotal": (kase.get("check_data") or {}).get("ctcTotal"),
        "flagCount": (kase.get("check_data") or {}).get("flagCount"),
        "timestamp": now,
        "stamp": (f"Approved by: {tok['approver_name']} | "
                  + (f"Reviewed by: {kase['check_reviewer_name']} | " if kase.get("check_reviewer_name") else "")
                  + f"Date-Time: {now}"),
    }

    try:
        db.from_("payroll_cases").update({
            "status": "check_approved",
            "check_final_approver_name": tok["approver_name"],
            "check_approved_at": now,
            "check_approval_cert": cert,
        }).eq("id", kase["id"]).execute()
    except Exception:
        logger.exception("Failed to record final approval for case %s", kase["id"])
        return HTMLResponse(_approval_page_html("Error", "#ef4444", "Something went wrong recording this approval. Please try again or contact support."))

    await _audit_log(db, kase["id"], "CHECK_FULLY_APPROVED", tok["approver_name"], None, None, {"cert": cert})

    # Auto-generate bank files
    fresh_kase = {**kase, "check_final_approver_name": tok["approver_name"], "check_approval_cert": cert}
    bank_msg = "Log in to generate the bank upload file (Step 4)."
    try:
        if kase.get("type") == "PAYROLL" and get_entity_country(kase.get("entity", "")) != "NP":
            result = await generate_and_store_bank_files_payroll(_bank_kase(fresh_kase), db, tok["approver_name"])
            bank_msg = f"Payroll bank files auto-generated ({result['matched']}/{result['total']} employees with bank accounts). Log in to download and proceed to Step 5."
        else:
            result = await get_bank_file_generator(get_entity_country(kase.get("entity", "")))(_bank_kase(fresh_kase), db, tok["approver_name"])
            bank_msg = f"Bank upload files have been auto-generated ({result['matched']}/{result['total']} consultants matched from Airtable). Log in to download and proceed to Step 5."
        await _audit_log(db, kase["id"], "BANK_FILE_AUTO_GENERATED", tok["approver_name"], None, None, {
            "xlsxName": result["xlsxName"], "matched": result["matched"], "total": result["total"],
        })
    except Exception:
        logger.exception("Auto-generate bank files failed for case %s", kase["id"])

    try:
        email_notify(
            kase.get("uploaded_by_email", ""), kase,
            "Check Approved — Bank Files Ready",
            f"The check file for {kase['reference']} has been fully approved by {tok['approver_name']}. {bank_msg}",
        )
    except Exception:
        logger.exception("Failed to send check-approved notify email for case %s", kase["id"])

    # Create / update statutory submissions (CSI only)
    if kase.get("type") == "CSI":
        try:
            await _create_or_update_statutory(fresh_kase, db, tok["approver_name"])
        except Exception:
            pass

    return HTMLResponse(_approval_page_html("Fully Approved", "#22c55e", f"Check file for {kase['reference']} has been approved and bank files have been auto-generated."))


# ─── Step 4: Download bank files ─────────────────────────────────────────────

@router.get("/cases/{case_id}/bank-file-xlsx")
async def download_bank_xlsx(case_id: str, request: Request):
    get_current_user(request)
    db = get_db()
    resp = db.from_("payroll_cases").select("bank_file_name,bank_file_data,check_data").eq("id", case_id).single().execute()
    kase = resp.data
    if not kase or not kase.get("bank_file_data"):
        raise HTTPException(404, "Bank file not found. Generate bank files first.")
    gate = _bank_gate(kase)
    if gate["blocked"]:
        raise HTTPException(403, "Bank file is blocked by a failed control: "
                                 + "; ".join(gate["reasons"]) + ". Resolve it or obtain an audited override.")
    file_bytes = base64.b64decode(kase["bank_file_data"])
    is_xlsm = (kase.get("bank_file_name") or "").lower().endswith(".xlsm")
    return Response(
        content=file_bytes,
        media_type=("application/vnd.ms-excel.sheet.macroEnabled.12" if is_xlsm
                    else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
        headers={"Content-Disposition": f'attachment; filename="{kase["bank_file_name"]}"'},
    )


@router.get("/cases/{case_id}/bank-file-txt")
async def download_bank_txt(case_id: str, request: Request, ccy: str = ""):
    """The bank upload file; ?ccy=usd gives PTHIT's separate USD Kopra file."""
    get_current_user(request)
    db = get_db()
    resp = db.from_("payroll_cases").select("check_data").eq("id", case_id).single().execute()
    kase = resp.data
    bank_txt = ((kase or {}).get("check_data") or {}).get("bankTxtUsd" if ccy.lower() == "usd" else "bankTxt")
    if not bank_txt or not bank_txt.get("data"):
        raise HTTPException(404, "TXT file not available. Re-generate the bank file once the running-number counter is set up.")
    gate = _bank_gate(kase or {})
    if gate["blocked"]:
        raise HTTPException(403, "Bank file is blocked by a failed control: "
                                 + "; ".join(gate["reasons"]) + ". Resolve it or obtain an audited override.")
    file_bytes = base64.b64decode(bank_txt["data"])
    return Response(
        content=file_bytes,
        media_type=("application/vnd.ms-excel" if bank_txt["name"].lower().endswith(".xls")
                    else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
                    if bank_txt["name"].lower().endswith(".xlsx") else "text/plain"),
        headers={"Content-Disposition": f'attachment; filename="{bank_txt["name"]}"'},
    )


@router.get("/cases/{case_id}/bank-file-part/{part}")
async def download_bank_part(case_id: str, part: int, request: Request, kind: str = "txt"):
    """Malaysia: one Staff Payroll bulk file (≤ RM 250,000) — its RCgen .txt or
    its RCGEN2 workbook (?kind=xlsm)."""
    get_current_user(request)
    db = get_db()
    kase = db.from_("payroll_cases").select("check_data").eq("id", case_id).single().execute().data or {}
    parts = (kase.get("check_data") or {}).get("bankParts") or []
    p = next((x for x in parts if x.get("part") == part), None)
    if not p:
        raise HTTPException(404, "That bulk file is not available. Regenerate the bank file.")
    gate = _bank_gate(kase)
    if gate["blocked"]:
        raise HTTPException(403, "Bank file is blocked by a failed control: "
                                 + "; ".join(gate["reasons"]) + ". Resolve it or obtain an audited override.")
    if kind == "xlsm":
        return Response(content=base64.b64decode(p["xlsm"]),
                        media_type="application/vnd.ms-excel.sheet.macroEnabled.12",
                        headers={"Content-Disposition": f'attachment; filename="{p["xlsmName"]}"'})
    txt = p.get("txt") or {}
    if not txt.get("data"):
        raise HTTPException(404, "The .txt for this file was not generated — use its workbook (.xlsm) instead.")
    return Response(content=base64.b64decode(txt["data"]), media_type="text/plain",
                    headers={"Content-Disposition": f'attachment; filename="{txt["name"]}"'})


_BANK_FILE_REGEN_STATUSES = (
    "check_approved", "bank_file_generated", "bank_uploaded", "payment_approval_sent",
)


@router.post("/cases/{case_id}/gen-bank-file")
async def gen_bank_file(case_id: str, request: Request):
    """Also doubles as the "regenerate after a late data correction" action:
    consultant bank/ID data is sometimes fixed AFTER Step 4 already ran (e.g.
    a consultant_bank_overrides edit), and that fix needs to land in the
    actual bank file before it goes to the bank. Allowed up through
    payment_approval_sent — once payment_approved/zoho_posted, Zoho has
    already booked the payment and the file must not silently change under
    it. generate_and_store_bank_files() always resets status back to
    bank_file_generated, which correctly forces Steps 5-6 (bank upload log,
    payment approval) to be redone against the corrected file — so any
    still-pending director-approval token from before this regeneration is
    now stale and must not be honourable; it's explicitly invalidated below,
    otherwise clicking that old email link would fast-track the case to
    payment_approved (and trigger Zoho posting) without anyone having
    re-confirmed the corrected file."""
    user = get_current_user(request)
    db = get_db()
    resp = db.from_("payroll_cases").select("*").eq("id", case_id).single().execute()
    kase = resp.data
    if not kase:
        return HTMLResponse('<div class="error-msg">Case not found.</div>')
    prior_status = kase.get("status")
    if prior_status not in _BANK_FILE_REGEN_STATUSES:
        return HTMLResponse(f'<div class="error-msg">Bank file requires check approval, and can no longer be '
                            f'regenerated once payment is approved. Status: {prior_status}</div>')

    try:
        triggered_by = user.get("name") or user.get("email", "")
        if kase.get("type") == "PAYROLL" and get_entity_country(kase.get("entity", "")) != "NP":
            await generate_and_store_bank_files_payroll(_bank_kase(kase), db, triggered_by)
        else:
            await get_bank_file_generator(get_entity_country(kase.get("entity", "")))(_bank_kase(kase), db, triggered_by)
    except Exception as e:
        return HTMLResponse(f'<div class="error-msg">Bank file error: {str(e)}</div>')

    if prior_status in ("bank_uploaded", "payment_approval_sent"):
        try:
            stale = db.from_("payroll_approval_tokens").select("id").eq(
                "case_id", case_id).eq("status", "pending").execute().data or []
            for tok in stale:
                db.from_("payroll_approval_tokens").update(
                    {"status": "superseded", "action_at": _now()}
                ).eq("id", tok["id"]).execute()
            if stale:
                await _audit_log(db, case_id, "BANK_FILE_REGENERATED_TOKENS_SUPERSEDED",
                                  triggered_by, user.get("id"), _get_ip(request),
                                  {"priorStatus": prior_status, "supersededTokenCount": len(stale)})
        except Exception:
            logger.exception("Failed to supersede stale approval tokens after bank-file regen for case %s", case_id)

    return await _refresh_detail(case_id, db, request, user, 4)


# ─── Split off a batch case for consultants with missing documents ───────────

@router.post("/cases/{case_id}/create-batch-case")
async def create_batch_case(case_id: str, request: Request):
    """Consultants marked 'missing' in consultant_sighting stay permanently
    excluded from THIS case's bank file (generate_and_store_bank_files only
    ever reads that status, never clears it) -- there is no in-app way to pay
    them once their documents actually arrive, short of a full new upload.

    This spins off a fresh case containing just the still-missing consultants,
    starting at documents_pending_review so their documents can be sighted
    from scratch (Step 2 works normally, since it only needs parsed_data +
    consultant_sighting, not the original's HexaFlow/document-gate plumbing).
    From there it runs the ordinary Step 3-6 pipeline on its own.

    skip_accrual=True is mandatory: the ORIGINAL case's accrual (booked at
    Step 3 send-check-approval) already covers every consultant in its
    parsed_data, including these -- their wages are not conditioned on
    document sighting, only their PAYMENT is. A second accrual here would
    double-book the wage in Zoho; only the payment leg is missing.

    Callable again on the new batch case itself if some of ITS consultants
    are still missing when it's checked -- the same mechanism splits off a
    further batch, so this can be repeated until everyone is paid."""
    user = get_current_user(request)
    db = get_db()
    resp = db.from_("payroll_cases").select("*").eq("id", case_id).single().execute()
    kase = resp.data
    if not kase:
        return HTMLResponse('<div class="error-msg">Case not found.</div>')

    sighting_rows = db.from_("consultant_sighting").select(
        "employee_id,consultant_name,status").eq("case_id", case_id).eq(
        "status", "missing").execute().data or []
    if not sighting_rows:
        return HTMLResponse('<div class="error-msg">No consultants are currently marked missing on this case.</div>')

    # Don't re-batch someone already split off into an earlier batch case.
    prior = db.from_("payroll_audit_log").select("metadata").eq(
        "case_id", case_id).eq("event_type", "BATCH_CASE_CREATED").execute().data or []
    already_batched: set[str] = set()
    for row in prior:
        already_batched.update((row.get("metadata") or {}).get("employeeIds", []))

    candidates = [r for r in sighting_rows if r["employee_id"] not in already_batched]
    if not candidates:
        return HTMLResponse('<div class="error-msg">Every missing-document consultant here has already '
                            'been split into a batch case — check its status instead.</div>')
    candidate_ids = {r["employee_id"] for r in candidates}

    entities = (kase.get("parsed_data") or {}).get("entities", [])
    batch_entities = []
    for ent in entities:
        emps = [e for e in ent.get("employees", []) if str(e.get("employeeId", "")).strip() in candidate_ids]
        if emps:
            batch_entities.append({**ent, "employees": emps})
    if not batch_entities:
        return HTMLResponse('<div class="error-msg">Could not find these consultants in the case data.</div>')

    triggered_by = user.get("name") or user.get("email", "")
    now = _now()
    batch_num = len(prior) + 1
    batch_ref = f"{kase['reference']}-BATCH-{batch_num}"

    try:
        insert_resp = db.from_("payroll_cases").insert({
            "reference":         batch_ref,
            "type":              kase.get("type", "CSI"),
            "entity":            kase.get("entity", ""),
            "entity_name":       kase.get("entity_name", ""),
            "period":            kase.get("period", ""),
            "seq_no":            1,
            "status":            "documents_pending_review",
            "parsed_data": {
                "entities":          batch_entities,
                "source":            "BATCH_RESUBMISSION",
                "resubmission_of":   case_id,
                "original_run_ref":  kase.get("reference"),
                "skip_accrual":      True,
                "generated_by":      triggered_by,
                "generated_at":      now,
            },
            "uploaded_by_name":  triggered_by,
            "uploaded_by_email": user.get("email", ""),
            "uploaded_at":       now,
            "upload_ip":         _get_ip(request),
        }).select().execute()
    except Exception as e:
        return HTMLResponse(f'<div class="error-msg">Failed to create batch case: {e}</div>')

    batch_kase = (insert_resp.data or [None])[0]
    if not batch_kase:
        return HTMLResponse('<div class="error-msg">Batch case insert returned no data.</div>')
    new_case_id = str(batch_kase["id"])

    await _audit_log(db, new_case_id, "CASE_CREATED_FROM_BATCH", triggered_by,
                     user.get("id"), _get_ip(request), {
        "original_case_id":   case_id,
        "original_reference": kase.get("reference"),
        "employeeIds":        sorted(candidate_ids),
        "consultantCount":    len(candidate_ids),
    })
    await _audit_log(db, case_id, "BATCH_CASE_CREATED", triggered_by,
                     user.get("id"), _get_ip(request), {
        "new_case_id":   new_case_id,
        "new_reference": batch_ref,
        "employeeIds":   sorted(candidate_ids),
        "consultantCount": len(candidate_ids),
    })

    return HTMLResponse("", headers={"HX-Redirect": f"/cases/{new_case_id}"})


# ─── Step 5a: Log bank upload ─────────────────────────────────────────────────

@router.post("/cases/{case_id}/log-bank-upload")
async def log_bank_upload(case_id: str, request: Request):
    user = get_current_user(request)
    db = get_db()
    body = await request.form()
    bank_portal_ref = str(body.get("bankPortalRef", "")).strip()

    if not bank_portal_ref:
        return HTMLResponse('<div class="error-msg">Bank portal reference number is required.</div>')

    resp = db.from_("payroll_cases").select("id,status,check_data").eq("id", case_id).single().execute()
    kase = resp.data
    if not kase:
        return HTMLResponse('<div class="error-msg">Case not found.</div>')
    if kase.get("status") != "bank_file_generated":
        return await _refresh_detail(case_id, db, request, user, _get_active_step(kase.get("status", "")))
    if _bank_gate(kase)["blocked"]:
        return HTMLResponse('<div class="error-msg">Cannot log a bank upload — the bank file is '
                            'blocked by a failed control. Resolve it or obtain an audited override on Step 4.</div>')

    now = _now()
    db.from_("payroll_cases").update({
        "status":          "bank_uploaded",
        "bank_upload_by":  user.get("name") or user.get("email"),
        "bank_portal_ref": bank_portal_ref,
        "bank_upload_at":  now,
    }).eq("id", case_id).execute()

    await _audit_log(db, case_id, "BANK_UPLOADED", user.get("name") or user.get("email"), user.get("id"), _get_ip(request), {
        "bankPortalRef": bank_portal_ref,
        "stamp": f"Uploaded to bank by: {user.get('name')} | Bank Portal Ref: {bank_portal_ref} | Date-Time: {now}",
    })

    return await _refresh_detail(case_id, db, request, user, 5)


@router.post("/cases/{case_id}/override-bank-gate")
async def override_bank_gate(case_id: str, request: Request):
    """Audited second-person override of the bank-file hard gate. Requires a
    reason and a DIFFERENT user from the one who uploaded the case (segregation of
    duties). Records who/when/why into check_data and the audit log, then releases
    the gate so the file can be downloaded."""
    user = get_current_user(request)
    db = get_db()
    body = await request.form()
    reason = str(body.get("reason", "")).strip()
    if len(reason) < 5:
        return HTMLResponse('<div class="error-msg">A reason (min 5 characters) is required to override the gate.</div>')

    resp = db.from_("payroll_cases").select(
        "id,status,check_data,uploaded_by_email,uploaded_by_name").eq("id", case_id).single().execute()
    kase = resp.data
    if not kase:
        return HTMLResponse('<div class="error-msg">Case not found.</div>')

    gate = _bank_gate(kase)
    if not gate["hasIssues"]:
        return HTMLResponse('<div class="error-msg">Nothing to override — no critical control has failed.</div>')
    if gate["override"]:
        return await _refresh_detail(case_id, db, request, user, 4)

    # Segregation of duties: the overrider must not be the case preparer.
    overrider_email = (user.get("email") or "").strip().lower()
    if overrider_email and overrider_email == (kase.get("uploaded_by_email") or "").strip().lower():
        return HTMLResponse('<div class="error-msg">Override must be made by a different user than the one '
                            'who prepared this case (segregation of duties).</div>')

    now = _now()
    cd = dict(kase.get("check_data") or {})
    cd["bankGateOverride"] = {
        "by":     user.get("name") or user.get("email"),
        "byEmail": user.get("email", ""),
        "at":     now,
        "reason": reason,
        "reasons": gate["reasons"],   # what was overridden
    }
    db.from_("payroll_cases").update({"check_data": cd}).eq("id", case_id).execute()

    await _audit_log(db, case_id, "BANK_GATE_OVERRIDE", user.get("name") or user.get("email"),
                     user.get("id"), _get_ip(request), {
        "reason": reason, "overrodeControls": gate["reasons"],
        "stamp": f"Bank-file gate OVERRIDDEN by: {user.get('name')} | Reason: {reason} | "
                 f"Controls bypassed: {'; '.join(gate['reasons'])} | Date-Time: {now}",
    })

    return await _refresh_detail(case_id, db, request, user, 4)


# ─── Step 5b: Send payment approval to director ───────────────────────────────

@router.post("/cases/{case_id}/send-payment-approval")
async def send_payment_approval(case_id: str, request: Request):
    user = get_current_user(request)
    db = get_db()
    resp = db.from_("payroll_cases").select("*").eq("id", case_id).single().execute()
    kase = resp.data
    if not kase:
        return HTMLResponse('<div class="error-msg">Case not found.</div>')
    if kase.get("status") != "bank_uploaded":
        return await _refresh_detail(case_id, db, request, user, _get_active_step(kase.get("status", "")))

    try:
        token = secrets.token_hex(32)
        db.from_("payroll_approval_tokens").insert({
            "case_id": case_id, "step": 6,
            "approver_email": APPROVERS["director"]["email"],
            "approver_name": APPROVERS["director"]["name"],
            "approver_role": "director", "token": token, "status": "pending",
        }).execute()
    except Exception as e:
        await _audit_log(db, case_id, "PAYMENT_APPROVAL_ERROR", user.get("name") or user.get("email"), user.get("id"), _get_ip(request), {"error": str(e)})
        return await _refresh_detail(case_id, db, request, user, 5)

    base_url = f"{APP_URL}/api/payroll-cases/director/{token}"
    try:
        email_payment_approval(kase, f"{base_url}?action=approve", f"{base_url}?action=reject", APPROVERS["director"])
    except Exception:
        logger.exception("Failed to send payment-approval email for case %s to %s", case_id, APPROVERS["director"]["email"])

    db.from_("payroll_cases").update({
        "status": "payment_approval_sent",
        "payment_approval_sent_at": _now(),
    }).eq("id", case_id).execute()

    await _audit_log(db, case_id, "PAYMENT_APPROVAL_SENT", user.get("name") or user.get("email"), user.get("id"), _get_ip(request), {"sentTo": APPROVERS["director"]["email"]})

    return await _refresh_detail(case_id, db, request, user, 6)


# ─── Step 6b: Director email link ────────────────────────────────────────────

@router.get("/api/payroll-cases/director/{token}")
async def director_approve(token: str, action: str = "approve"):
    if action not in ("approve", "reject"):
        return HTMLResponse(_approval_page_html("Invalid Link", "#ef4444", "Invalid action."))

    db = get_db()
    if not db:
        return HTMLResponse(_approval_page_html("Unavailable", "#ef4444", "Service temporarily unavailable."))

    tok_resp = db.from_("payroll_approval_tokens").select("*, payroll_cases(*)").eq("token", token).execute()
    tok = (tok_resp.data or [None])[0]
    if not tok:
        return HTMLResponse(_approval_page_html("Not Found", "#ef4444", "This link is invalid or expired."))
    if tok.get("status") == "superseded":
        return HTMLResponse(_approval_page_html("Link No Longer Valid", "#6366f1",
            "The bank file for this case was corrected and regenerated after this approval request was sent. "
            "Please check the case for a fresh approval request."))
    if tok.get("status") != "pending":
        return HTMLResponse(_approval_page_html(f"Already {tok['status']}", "#6366f1", "This approval was already recorded."))

    kase = tok["payroll_cases"]
    now = _now()
    check = kase.get("check_data") or {}

    if action == "reject":
        try:
            db.from_("payroll_approval_tokens").update({"status": "rejected", "action_at": now}).eq("id", tok["id"]).execute()
            db.from_("payroll_cases").update({
                "status": "payment_rejected", "payment_rejected_at": now,
                "payment_rejection_reason": f"Rejected by {tok['approver_name']} at {now}",
            }).eq("id", kase["id"]).execute()
        except Exception:
            logger.exception("Failed to record payment rejection for case %s", kase["id"])
            return HTMLResponse(_approval_page_html("Error", "#ef4444", "Something went wrong recording this rejection. Please try again or contact support."))
        await _audit_log(db, kase["id"], "PAYMENT_REJECTED", tok["approver_name"], None, None, {"stamp": f"Rejected by: {tok['approver_name']} | Date-Time: {now}"})
        return HTMLResponse(_approval_page_html("Payment Rejected", "#ef4444", f"Payment for {kase['reference']} has been rejected."))

    cert = {
        "type": "PAYMENT_APPROVAL", "reference": kase["reference"],
        "approvedBy": tok["approver_name"],
        "amount": fmt_currency(check.get("ctcTotal"), check.get("currency", "MYR")),
        "consultantCount": check.get("consultantCount"),
        "bankPortalRef": kase.get("bank_portal_ref"),
        "entity": kase.get("entity_name") or kase.get("entity"), "period": kase.get("period"),
        "timestamp": now,
        "stamp": f"Payment Approved by: {tok['approver_name']} | Amount: {fmt_currency(check.get('ctcTotal'), check.get('currency', 'MYR'))} | Ref: {kase['reference']} | Date-Time: {now}",
    }

    try:
        db.from_("payroll_approval_tokens").update({"status": "approved", "action_at": now}).eq("id", tok["id"]).execute()
        db.from_("payroll_cases").update({
            "status":                "payment_approved",
            "payment_approved_by":   tok["approver_name"],
            "payment_approved_at":   now,
            "payment_approval_cert": cert,
            "payment_date":          now[:10],  # director email approval — use approval date as payment date
        }).eq("id", kase["id"]).execute()
    except Exception:
        logger.exception("Failed to record payment approval for case %s", kase["id"])
        return HTMLResponse(_approval_page_html("Error", "#ef4444", "Something went wrong recording this approval. Please try again or contact support."))

    await _audit_log(db, kase["id"], "PAYMENT_APPROVED", tok["approver_name"], None, None, {"cert": cert})

    # Auto-book payment journal in Zoho — use now[:10] as payment date (director approval date)
    fresh_kase = {
        **kase,
        "payment_approved_by":   tok["approver_name"],
        "payment_approval_cert": cert,
        "payment_date":          now[:10],
    }
    try:
        if kase.get("type") == "PAYROLL":
            pay_result = await _auto_book_payment_payroll(fresh_kase, db)
        else:
            pay_result = await _auto_book_payment(fresh_kase, db)
    except Exception as e:
        pay_result = {"success": False, "error": str(e)}
    await _audit_log(db, kase["id"], "ZOHO_PAYMENT_AUTO", tok["approver_name"], None, None, pay_result)

    try:
        email_notify(
            kase.get("uploaded_by_email", ""), kase,
            "Payment Approved & Zoho Posted",
            f"Payment for {kase['reference']} approved by {tok['approver_name']} ({fmt_currency(check.get('ctcTotal'), check.get('currency', 'MYR'))})."
            + (f" Zoho journal {pay_result.get('journal_id')} posted." if pay_result.get("success") else f" Zoho posting failed: {pay_result.get('error')}"),
        )
    except Exception:
        pass

    return HTMLResponse(_approval_page_html("Payment Approved", "#22c55e", f"Payment for {kase['reference']} approved. Amount: {fmt_currency(check.get('ctcTotal'), check.get('currency', 'MYR'))}."))


# ─── Step 6c: In-app payment confirmation ────────────────────────────────────

@router.post("/cases/{case_id}/confirm-payment")
async def confirm_payment(case_id: str, request: Request):
    user = get_current_user(request)
    db = get_db()
    body = await request.form()
    actual_payment_date = str(body.get("actualPaymentDate", "")).strip()

    if not actual_payment_date:
        return HTMLResponse('<div class="error-msg">Actual payment date is required.</div>')

    resp = db.from_("payroll_cases").select("*").eq("id", case_id).single().execute()
    kase = resp.data
    if not kase:
        return HTMLResponse('<div class="error-msg">Case not found.</div>')
    if kase.get("status") not in ("payment_approval_sent", "bank_uploaded"):
        return await _refresh_detail(case_id, db, request, user, _get_active_step(kase.get("status", "")))

    now = _now()
    check = kase.get("check_data") or {}
    cert = {
        "type": "PAYMENT_APPROVAL", "reference": kase["reference"],
        "approvedBy": user.get("name") or user.get("email"),
        "amount": fmt_currency(check.get("ctcTotal"), check.get("currency", "MYR")),
        "consultantCount": check.get("consultantCount"),
        "bankPortalRef": kase.get("bank_portal_ref"),
        "entity": kase.get("entity_name") or kase.get("entity"), "period": kase.get("period"),
        "timestamp": now, "confirmedVia": "in-app",
        "stamp": f"Payment Approved in Bank by: {user.get('name')} | Ref: {kase['reference']} | Payment Date: {actual_payment_date} | Date-Time: {now} | Confirmed via: In-App",
    }

    db.from_("payroll_cases").update({
        "status":                "payment_approved",
        "payment_approved_by":   user.get("name") or user.get("email"),
        "payment_approved_at":   now,
        "payment_approval_cert": cert,
        "payment_date":          actual_payment_date,  # confirmed actual date for Zoho reconciliation
    }).eq("id", case_id).execute()

    await _audit_log(db, case_id, "PAYMENT_CONFIRMED_INAPP", user.get("name") or user.get("email"), user.get("id"), _get_ip(request), {"cert": cert})

    # Auto-book payment journal in Zoho — include confirmed payment_date so Zoho uses the right date
    fresh_kase = {
        **kase,
        "payment_approved_by":   user.get("name") or user.get("email"),
        "payment_approval_cert": cert,
        "payment_date":          actual_payment_date,
    }
    try:
        if kase.get("type") == "PAYROLL":
            pay_result = await _auto_book_payment_payroll(fresh_kase, db)
        else:
            pay_result = await _auto_book_payment(fresh_kase, db)
    except Exception as e:
        pay_result = {"success": False, "error": str(e)}
    await _audit_log(db, case_id, "ZOHO_PAYMENT_AUTO", user.get("name") or user.get("email"), user.get("id"), _get_ip(request), pay_result)

    return await _refresh_detail(case_id, db, request, user, 9)


@router.post("/cases/{case_id}/retry-payment-post")
async def retry_payment_post(case_id: str, request: Request):
    """PTHIT: post the payment journals not yet in Zoho — after the time
    limit or a Zoho error stopped part of them. Journals already posted are
    recorded and skipped (_id_post_journals), so nothing is posted twice."""
    user = get_current_user(request)
    db = get_db()
    kase = db.from_("payroll_cases").select("*").eq("id", case_id).single().execute().data
    if not kase:
        return HTMLResponse('<div class="error-msg">Case not found.</div>')
    if get_entity_country(kase.get("entity", "")) != "ID" or kase.get("type") == "PAYROLL":
        return HTMLResponse('<div class="error-msg">Retry is for PTHIT CSI payment journals only.</div>')
    if kase.get("status") != "payment_approved":
        return await _refresh_detail(case_id, db, request, user, 9)
    try:
        pay_result = await _auto_book_payment(kase, db)
    except Exception as e:
        pay_result = {"success": False, "error": str(e)}
    await _audit_log(db, case_id, "ZOHO_PAYMENT_AUTO", user.get("name") or user.get("email"), user.get("id"),
                     _get_ip(request), pay_result)
    return await _refresh_detail(case_id, db, request, user, 9)


# ─── Step 7: Post to Zoho ─────────────────────────────────────────────────────

@router.post("/cases/{case_id}/post-zoho")
async def post_zoho(case_id: str, request: Request):
    user = get_current_user(request)
    db = get_db()
    resp = db.from_("payroll_cases").select("*").eq("id", case_id).single().execute()
    kase = resp.data
    if not kase:
        return HTMLResponse('<div class="error-msg">Case not found.</div>')
    if kase.get("status") != "payment_approved":
        return HTMLResponse(f'<div class="error-msg">Zoho posting requires payment approval. Status: {kase["status"]}</div>')

    body = await request.form()
    org_id = str(body.get("orgId", "")).strip()
    journal_date = str(body.get("journalDate", "")).strip()
    payable_account_id = str(body.get("payableAccountId", "")).strip()
    bank_account_id = str(body.get("bankAccountId", "")).strip()
    sheet_name = str(body.get("sheetName", "")).strip()

    if not all([org_id, journal_date, payable_account_id, bank_account_id, sheet_name]):
        return HTMLResponse('<div class="error-msg">All fields are required.</div>')

    entities = (kase.get("parsed_data") or {}).get("entities", [])
    check = kase.get("check_data") or {}

    excluded_ids: set[str] = set()
    for fl in (check.get("excludedNoFavourite") or []):
        excluded_ids.add(str(fl.get("employeeId", "")))
    for fl in (check.get("excludedDocGate") or []):
        excluded_ids.add(str(fl.get("employeeId", "")))
    for fl in (check.get("idConflicts") or []):
        excluded_ids.add(str(fl.get("csiEmployeeId", "")))

    all_employees = [
        {**emp, "entityName": ent["sheetName"]}
        for ent in entities
        for emp in ent.get("employees", [])
        if str(emp.get("employeeId", "")) not in excluded_ids
    ]

    if not all_employees:
        return HTMLResponse('<div class="error-msg">No employee data found in case.</div>')

    now = _now()
    results = []
    for emp in all_employees:
        amount = _round2(emp.get("ctcHexa", 0))
        try:
            expense = await create_expense(org_id, {
                "account_id": payable_account_id,
                "paid_through_account_id": bank_account_id,
                "date": journal_date,
                "amount": amount,
                "description": f"{kase['type']} Salary Payment – {emp['name']} ({emp['employeeId']}) – {kase['period']} – Ref: {kase['reference']} – Approved: {kase.get('payment_approved_by')}",
                "reference_number": f"PMT-{kase['period']}-{kase['entity']}-{emp['employeeId']}-{str(kase['id'])[-8:]}",
                "currency_code": get_entity_currency(kase.get("entity", "")), "exchange_rate": 1, "is_billable": False,
            })
            results.append({"employeeId": emp["employeeId"], "name": emp["name"], "amount": amount, "journalId": expense.get("expense_id"), "success": True})
        except Exception as e:
            results.append({"employeeId": emp["employeeId"], "name": emp["name"], "amount": amount, "error": str(e), "success": False})

    posted = [r for r in results if r["success"]]
    failed = [r for r in results if not r["success"]]
    journal_ids = [r["journalId"] for r in posted if r.get("journalId")]

    if not posted:
        return HTMLResponse(f'<div class="error-msg">All payment entries failed. Check Zoho credentials.</div>')

    # Attach PDFs to first accrual journal
    if kase.get("zoho_journal_ids") and len(kase["zoho_journal_ids"]) > 0:
        first_journal = kase["zoho_journal_ids"][0]
        try:
            logs_resp = db.from_("payroll_audit_log").select("*").eq("case_id", case_id).order("created_at").execute()
            logs = logs_resp.data or []
            check_pdf = build_check_report_pdf(kase)
            audit_pdf = build_audit_package_pdf(kase, logs)
            await attach_journal_document(org_id, first_journal, check_pdf, f"CheckReport-{kase['reference']}.pdf", "application/pdf")
            await attach_journal_document(org_id, first_journal, audit_pdf, f"AuditPackage-{kase['reference']}.pdf", "application/pdf")
        except Exception:
            pass

    db.from_("payroll_cases").update({
        "status": "zoho_posted", "zoho_org_id": org_id,
        "zoho_journal_ids": journal_ids,
        "zoho_posted_at": now, "zoho_posted_by": user.get("name") or user.get("email"),
        "audit_assembled_at": now,
    }).eq("id", case_id).execute()

    total = _round2(sum(e.get("ctcHexa", 0) for e in all_employees))
    ledger_written = _record_journal_post(
        db, kase, org_id=org_id, journal_id=(journal_ids[0] if journal_ids else None),
        journal_date=journal_date, posted_count=len(posted), total_amount=total,
        posted_by_email=user.get("email", ""),
        posted_by_name=user.get("name") or user.get("email", ""),
    )
    if not ledger_written:
        await _audit_log(db, case_id, "JOURNAL_LEDGER_SKIPPED", user.get("name") or user.get("email"),
                         user.get("id"), _get_ip(request),
                         {"reason": "insert failed or row already exists", "ref": kase["reference"]})

    await _audit_log(db, case_id, "ZOHO_POSTED", user.get("name") or user.get("email"), user.get("id"), _get_ip(request), {
        "journalIds": journal_ids, "posted": len(posted), "failed": len(failed), "orgId": org_id,
        "stamp": f"Posted by: System API | Initiated by: {user.get('name')} | {len(posted)} journals | Ref: {kase['reference']} | Date-Time: {now}",
    })

    # ARIA notification — best-effort, after the status flip; CSI runs only.
    if kase.get("type") == "CSI":
        await fire_aria_webhook(db, case_id)

    return await _refresh_detail(case_id, db, request, user, 9)


# ─── Audit package PDF download ───────────────────────────────────────────────

@router.get("/cases/{case_id}/audit-package.pdf")
async def download_audit_pdf(case_id: str, request: Request):
    get_current_user(request)
    db = get_db()
    resp = db.from_("payroll_cases").select("*").eq("id", case_id).single().execute()
    kase = resp.data
    if not kase:
        raise HTTPException(404)
    logs_resp = db.from_("payroll_audit_log").select("*").eq("case_id", case_id).order("created_at").execute()
    logs = logs_resp.data or []
    pdf_bytes = build_audit_package_pdf(kase, logs)
    return Response(
        content=pdf_bytes, media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="AuditPackage-{kase["reference"]}.pdf"'},
    )


@router.get("/cases/{case_id}/check-report.pdf")
async def download_check_pdf(case_id: str, request: Request):
    get_current_user(request)
    db = get_db()
    resp = db.from_("payroll_cases").select("*").eq("id", case_id).single().execute()
    kase = resp.data
    if not kase:
        raise HTTPException(404)
    pdf_bytes = build_check_report_pdf(kase)
    return Response(
        content=pdf_bytes, media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="CheckReport-{kase["reference"]}.pdf"'},
    )


# ─── Delete case ──────────────────────────────────────────────────────────────

@router.delete("/cases/{case_id}")
async def delete_case(case_id: str, request: Request):
    user = get_current_user(request)
    db = get_db()
    resp = db.from_("payroll_cases").select(
        "id,status,reference,type,zoho_org_id,zoho_journal_ids"
    ).eq("id", case_id).single().execute()
    kase = resp.data
    if not kase:
        return HTMLResponse('<div class="error-msg">Case not found.</div>')

    posted = kase.get("status") == "zoho_posted"
    if posted and user.get("role") != "admin":
        return HTMLResponse(
            '<div class="error-msg">Only an admin can delete a completed (Zoho-posted) run.</div>')

    # For a posted run, delete its Zoho entries first (delete what's possible).
    # zoho_journal_ids mixes accrual JOURNAL ids and payment EXPENSE ids (payments
    # are booked via create_expense), so try the journal endpoint then fall back
    # to the expense endpoint — this clears both, including old mixed records.
    flash = None
    if posted:
        org_id = (kase.get("zoho_org_id") or "").strip()
        jids = [str(j) for j in (kase.get("zoho_journal_ids") or [])]
        deleted, failed = 0, []
        for jid in jids:
            try:
                await delete_journal_entry(org_id, jid)
                deleted += 1
            except Exception:
                try:
                    await delete_expense(org_id, jid)   # it was a payment expense, not a journal
                    deleted += 1
                except Exception:
                    failed.append(jid)
        # Revenue accruals booked in the invoicing entity's org (another org).
        cross = (kase.get("parsed_data") or {}).get("crossOrgJournals") or []
        for j in cross:
            try:
                await delete_journal_entry(str(j["org_id"]), str(j["journal_id"]))
                deleted += 1
            except Exception:
                failed.append(f"{j.get('entity')}:{j.get('journal_id')}")
        jids = jids + [str(j.get("journal_id")) for j in cross]
        ref = kase.get("reference", "")
        if failed:
            shown = ", ".join(failed[:8]) + ("…" if len(failed) > 8 else "")
            flash = {"kind": "warning",
                     "msg": f"Deleted {ref}. Zoho entries removed {deleted}/{len(jids)}; "
                            f"{len(failed)} could NOT be deleted (e.g. locked period) and remain "
                            f"in Zoho: {shown}"}
        else:
            flash = {"kind": "success",
                     "msg": f"Deleted {ref} and removed all {deleted} Zoho entr{'y' if deleted == 1 else 'ies'}."}

    # Statutory submissions bundle multiple cases (keyed by entity+type+wage_month,
    # accumulating case_ids). Only delete a submission when THIS case was its sole
    # member — otherwise just unlink this case so the other runs' statutory data is
    # preserved. (The submission's merged employee_data is left intact; regenerate
    # the statutory file if this run's employees must be dropped.)
    shared_statutory = []
    for s in (db.from_("statutory_submissions").select("id,case_ids,statutory_type,entity,wage_month").execute().data or []):
        cids = s.get("case_ids") or []
        if case_id not in cids:
            continue
        remaining = [c for c in cids if c != case_id]
        if remaining:
            db.from_("statutory_submissions").update({"case_ids": remaining}).eq("id", s["id"]).execute()
            shared_statutory.append(f"{s.get('statutory_type','?')} {s.get('entity','')} {s.get('wage_month','')}".strip())
        else:
            db.from_("statutory_submissions").delete().eq("id", s["id"]).execute()
    if shared_statutory and flash is None:
        flash = {"kind": "warning", "msg": ""}
    if shared_statutory:
        note = ("This run was unlinked from shared statutory submission(s) still used by other runs: "
                + "; ".join(shared_statutory) + ". Re-generate those if this run's employees must be removed.")
        flash["msg"] = (flash["msg"] + " " + note).strip() if flash.get("msg") else note

    db.from_("payroll_approval_tokens").delete().eq("case_id", case_id).execute()
    db.from_("payroll_audit_log").delete().eq("case_id", case_id).execute()
    db.from_("consultant_sighting").delete().eq("case_id", case_id).execute()
    db.from_("consultant_documents").delete().eq("case_id", case_id).execute()
    db.from_("consultant_finance_profiles").delete().eq("case_id", case_id).execute()
    db.from_("payroll_cases").delete().eq("id", case_id).execute()

    case_type = kase.get("type", "CSI")
    module = "csi" if case_type == "CSI" else "payroll"
    q = db.from_("payroll_cases").select(
        "id,reference,type,entity,entity_name,period,status,uploaded_by_name,uploaded_at,check_data,zoho_journal_ids,zoho_posted_at,check_approved_at,payment_approved_at"
    ).eq("type", case_type).order("created_at", desc=True).limit(100)
    cases_resp = q.execute()
    cases = _with_currency_prefix(cases_resp.data or [])

    ctx = {"request": request, "user": user, "cases": cases, "module": module,
           "case_type": case_type, "section": module, "flash": flash}
    return templates.TemplateResponse(request, "payroll/list.html", ctx)


# ─── Internal refresh helper ──────────────────────────────────────────────────

async def _refresh_detail(case_id: str, db, request: Request, user: dict, step: int):
    resp = db.from_("payroll_cases").select("*").eq("id", case_id).single().execute()
    kase = resp.data or {}
    logs_resp = db.from_("payroll_audit_log").select("*").eq("case_id", case_id).order("created_at").execute()
    logs = logs_resp.data or []
    module = "csi" if kase.get("type") == "CSI" else "payroll"
    ctx = {**_case_detail_ctx(kase, logs, step, db=db), "request": request, "user": user, "module": module, "section": module,
           "step_state": _step_state, "get_active_step": _get_active_step, "orgs": ORGS}
    return templates.TemplateResponse(request, "payroll/detail_inner.html", ctx)