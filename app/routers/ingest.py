"""APEX CSI-Generator ingest endpoint.

Receives a finished CSI run (consultants + their supporting documents) from the
CSI Generator, verifies every document against its declared SHA-256 hash by
re-downloading it, and — only if nothing was tampered with — stores the files
(base64, like every other file in this app) and opens a payroll case for review.

Notes specific to this codebase:
  • Responses are always JSONResponse. The global HTTPException handler renders
    HTML error pages and redirects 401 → /login (browser flows), which is wrong
    for a machine API — so we never raise HTTPException here.
  • Steps 5–8 run in ONE raw psycopg transaction (the PgClient shim is
    autocommit-only and cannot roll back). The audit log (step 9) is written
    AFTER commit, best-effort, exactly as everywhere else in the app.
"""
import base64
import logging
import re
import secrets

import httpx
import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from app.config import APEX_INGEST_API_KEY, DATABASE_URL, get_entity_country
from app.services.db import get_db
from app.routers.payroll_cases import _audit_log, _get_ip, _now, _sha256
from app.services.statutory_rates import is_local_national
from app.services.hexaflow_finance_profiles import pull_finance_profiles
from app.services import feed_statutory, hnpl_feed, pthit_feed

router = APIRouter()
logger = logging.getLogger("hexa.ingest")

VALID_DOC_TYPES = {
    "TIMESHEET", "PO", "WORK_ORDER", "HIRING_NOTE", "LETTER_TO_HIRE", "WCN",
    "APPROVED_COSTING", "APPROVED_PAYROLL_REPORT", "CONTRACT", "CUSTOM",
}
_PERIOD_RE = re.compile(r"^\d{4}-\d{2}$")   # YYYY-MM
_CASE_STATUS = "documents_pending_review"
# Only these totals keys are persisted from a HexaFlow payload (whitelist —
# the totals dict is never stored wholesale).
_TOTALS_FIELDS = (
    "invoice_total", "net_salary_total", "epf_total", "socso_total",
    "eis_total", "pcb_total", "gp_total",
    # PTHIT (Indonesia) runs
    "pph21_total", "tax_on_billing_total", "invoice_total_incl_tax",
)


# ─── helpers ──────────────────────────────────────────────────────────────────

def _json(status: int, payload: dict) -> JSONResponse:
    return JSONResponse(status_code=status, content=payload)


def _opt(v):
    """Empty string / missing → SQL NULL; otherwise the value unchanged."""
    return v if v not in ("", None) else None


def _safe_float(v, default=0.0):
    """Parse a payload numeric → float; bad/missing/non-numeric → default. Strips
    thousands separators so '1,000' → 1000.0 instead of silently becoming 0."""
    try:
        if v in (None, ""):
            return default
        return float(str(v).replace(",", ""))
    except (TypeError, ValueError):
        return default


# Statutory payload fields per internal employee key. Malaysia's names come
# first; the others let PH/SG/MM runs send their own scheme names. Each key
# takes the FIRST alias present (so one figure is never counted twice), except
# the _ADDITIVE ones below, which are separate charges summed into the bucket.
_STAT_ALIASES: dict = {
    "epfEmployee":    ("epf_employee", "cpf_employee", "pagibig_employee", "hdmf_employee"),
    "epfEmployer":    ("epf_employer", "cpf_employer", "pagibig_employer", "hdmf_employer"),
    "socsoEmployee":  ("socso_employee", "sss_employee", "ssb_employee", "ssc_employee"),
    "socsoEmployer":  ("socso_employer", "sss_employer", "ssb_employer", "ssc_employer"),
    "healthEmployee": ("philhealth_employee", "phic_employee"),
    "healthEmployer": ("philhealth_employer", "phic_employer"),
    "hrdf":           ("hrdf", "sdl"),
    "mtd":            ("mtd", "pcb", "pit", "withholding_tax", "wht", "income_tax"),
}
_ADDITIVE: dict = {
    "socsoEmployer": ("sss_ec", "ec_employer"),                    # PH SSS Employees' Compensation
    "shg":           ("shg", "cdac", "sinda", "mbmf", "ecf", "fwl"),  # SG self-help groups + FWL
}


# E-SOCSO Lindung 24 Jam: the contract field is socso_lindung; the others are
# accepted so a differently named field isn't silently dropped.
_LINDUNG_KEYS = ("socso_lindung", "socso_lindung_24jam", "lindung_24jam", "lindung_24_jam",
                 "lindung", "socso_l24", "lindung_l24")


def _first_present(c: dict, keys):
    """The first of keys that c carries with a non-blank value, else None."""
    for k in keys:
        if c.get(k) not in (None, ""):
            return c.get(k)
    return None


def _stat_value(c: dict, key: str) -> float:
    total = 0.0
    for alias in _STAT_ALIASES.get(key, ()):
        if c.get(alias) not in (None, ""):
            total = _safe_float(c.get(alias))
            break
    return total + sum(_safe_float(c.get(a)) for a in _ADDITIVE.get(key, ()))


def _flat_bucket(c: dict, bucket: str) -> float:
    """A statutory bucket as sent in the flat fields (what the employee dict reads)."""
    if bucket in ("eisEmployee", "eisEmployer"):
        return _safe_float(c.get("eis_employee" if bucket == "eisEmployee" else "eis_employer"))
    if bucket == "socsoLindung":
        return _safe_float(_first_present(c, _LINDUNG_KEYS))
    return _stat_value(c, bucket)


def _feed_statutory(consultants: list, country: str) -> tuple[list, list]:
    """Per consultant, the statutory[] buckets to add to the flat figures, and
    the problems that refuse the run (feed_statutory). PH/SG/MM: a consultant
    whose CTC exceeds gross with no statutory figure at all means HexaFlow's
    statutory didn't reach APEX — refuse rather than book net pay only."""
    per, problems = [], []
    for ci, c in enumerate(consultants):
        who = f"consultants[{ci}] {' '.join(str(c.get('name') or '').split()) or c.get('consultant_id') or '?'}"
        buckets, errs = feed_statutory.statutory_buckets(c, country, who)
        problems += errs
        for b, v in buckets.items():
            if v and _flat_bucket(c, b):
                problems.append(f"{who}: {b} sent both as a flat field and in statutory[]")
        per.append(buckets)
        if country in ("PH", "SG", "MM"):
            any_stat = any(buckets.values()) or any(_flat_bucket(c, b) for b in feed_statutory.BUCKETS)
            gross, ctc = _safe_float(c.get("gross")), _safe_float(c.get("ctc_hexa"))
            if not any_stat and ctc > gross + 0.01:
                problems.append(
                    f"{who}: no statutory figures, yet CTC ({ctc:,.2f}) exceeds gross ({gross:,.2f}) — "
                    f"send the {country} statutory (statutory[] or the flat fields)")
    return per, problems


def _validate(body: dict) -> list[str]:
    """All required fields present and well-formed. Returns a list of problems
    (empty ⇒ valid). Drives the 422 in step 1."""
    errors: list[str] = []
    for f in ("run_ref", "entity", "period_month", "generated_by", "generated_at"):
        if not body.get(f):
            errors.append(f"missing field: {f}")
    pm = body.get("period_month")
    if pm and not _PERIOD_RE.match(str(pm)):
        errors.append("period_month must be YYYY-MM")

    consultants = body.get("consultants")
    if not isinstance(consultants, list) or not consultants:
        errors.append("consultants must be a non-empty list")
        return errors

    for ci, c in enumerate(consultants):
        if not isinstance(c, dict):
            errors.append(f"consultants[{ci}] must be an object")
            continue
        for f in ("consultant_id", "name"):
            if not c.get(f):
                errors.append(f"consultants[{ci}].{f} is required")
        docs = c.get("documents")
        if docs is None:
            docs = []
        if not isinstance(docs, list):
            errors.append(f"consultants[{ci}].documents must be a list")
            continue
        # Phase 1 (HexaFlow Pack 3): empty documents are accepted — HexaFlow
        # sends documents: []. When documents ARE provided, each is still fully
        # validated here and hash-verified at step 3. Pack 4 will require real
        # document refs (or relax this further on the HexaFlow side).
        for di, d in enumerate(docs):
            if not isinstance(d, dict):
                errors.append(f"consultants[{ci}].documents[{di}] must be an object")
                continue
            for f in ("type", "filename", "file_url", "file_hash"):
                if not d.get(f):
                    errors.append(f"consultants[{ci}].documents[{di}].{f} is required")
            dt = d.get("type")
            if dt and dt not in VALID_DOC_TYPES:
                errors.append(f"consultants[{ci}].documents[{di}].type invalid: {dt}")
            p = d.get("period")
            if p and not _PERIOD_RE.match(str(p)):
                errors.append(f"consultants[{ci}].documents[{di}].period must be YYYY-MM")
    return errors


# ─── endpoint ──────────────────────────────────────────────────────────────────

@router.post("/api/apex/ingest")
async def apex_ingest(request: Request):
    # ── Auth FIRST (before body parsing) — constant-time, empty key rejects all ──
    api_key = request.headers.get("x-api-key")
    if not APEX_INGEST_API_KEY or not api_key or not secrets.compare_digest(api_key, APEX_INGEST_API_KEY):
        return _json(401, {"error_code": "UNAUTHORIZED", "message": "Invalid or missing API key"})

    # Real rollback (steps 5–8) needs a raw psycopg transaction; the shim can't.
    if not DATABASE_URL:
        return _json(503, {"error_code": "DB_UNAVAILABLE",
                           "message": "Ingest requires DATABASE_URL (transactional store)"})

    try:
        body = await request.json()
        if not isinstance(body, dict):
            raise ValueError("body is not a JSON object")
    except Exception:
        return _json(422, {"error_code": "INVALID_JSON", "message": "Request body must be a JSON object"})

    # ── Step 1: validate payload ─────────────────────────────────────────────
    errors = _validate(body)
    if errors:
        return _json(422, {"error_code": "VALIDATION_ERROR", "message": "Missing or invalid fields",
                           "errors": errors})

    # ── Step 1b: PTHIT (Indonesia) and HNPL (Nepal) — map statutory[] /
    # pay_components[] onto the uploaded template's employee shape, or refuse
    # the run before anything is stored (unknown codes, bad amounts, …).
    _entity = str(body["entity"]).strip()
    feed_mapper = None
    if pthit_feed.is_pthit_feed(_entity, body):
        feed_mapper = ("PTHIT", lambda cs: pthit_feed.entities_from_feed(cs))
    elif hnpl_feed.is_hnpl_feed(_entity, body):
        feed_mapper = ("HNPL", lambda cs: hnpl_feed.entities_from_feed(cs, str(body.get("currency") or "")))
    if feed_mapper:
        _ents, feed_errors = feed_mapper[1](body["consultants"])
        if feed_errors:
            return _json(422, {"error_code": f"{feed_mapper[0]}_FEED_INVALID",
                               "message": f"{feed_mapper[0]} run cannot be booked as sent — nothing was stored",
                               "errors": feed_errors[:50]})

    # ── Step 1c: other countries — HexaFlow's statutory[] lines (feed_statutory).
    feed_stat: list = []
    if not feed_mapper and isinstance(body.get("consultants"), list):
        feed_stat, stat_errors = _feed_statutory(body["consultants"], get_entity_country(_entity))
        if stat_errors:
            return _json(422, {"error_code": "STATUTORY_FEED_INVALID",
                               "message": "Statutory cannot be booked as sent — nothing was stored",
                               "errors": stat_errors[:50]})

    run_ref       = str(body["run_ref"]).strip()
    entity        = str(body["entity"]).strip()
    period_month  = str(body["period_month"]).strip()
    generated_by  = str(body["generated_by"]).strip()
    generated_at  = str(body["generated_at"]).strip()
    consultants   = body["consultants"]
    # HexaFlow Pack 3 metadata — accepted and persisted into parsed_data (not
    # required; older CSI-Generator payloads omit them).
    apex_run_ref        = _opt(body.get("apex_run_ref"))
    hexaflow_csi_run_id = _opt(body.get("hexaflow_csi_run_id"))
    cycle_code          = _opt(body.get("cycle_code"))
    # Whitelist totals — never persist the dict wholesale (it could carry stray
    # keys). Missing / non-dict totals → None (safe default).
    _raw_totals = body.get("totals")
    totals = (
        {k: _raw_totals.get(k) for k in _TOTALS_FIELDS}
        if isinstance(_raw_totals, dict) else None
    )

    db = get_db()
    if not db:
        return _json(503, {"error_code": "DB_UNAVAILABLE", "message": "Database not configured"})

    # ── Step 2: reject duplicate run_ref (mapped to payroll_cases.reference) ──
    dup = db.from_("payroll_cases").select("id,status,period,uploaded_at").eq("reference", run_ref).limit(1).execute()
    if dup.data:
        prev = dup.data[0]
        # Logged so a 409 can be traced from APEX's side: the sender's UI may
        # show only "conflict" (no PII here — references and counts only).
        logger.warning("ingest 409 DUPLICATE_RUN_REF run_ref=%s entity=%s period=%s existing_case=%s status=%s",
                       run_ref, entity, period_month, prev.get("id"), prev.get("status"))
        return _json(409, {"error_code": "DUPLICATE_RUN_REF",
                           "message": (f"run_ref {run_ref} was already ingested as case {prev.get('id')} "
                                       f"(status {prev.get('status')}). Send a new run_ref for a new run."),
                           "existing_case_id": str(prev.get("id")),
                           "existing_case_status": prev.get("status")})

    # ── Step 2b: drop any consultant already covered by an existing case for
    # this entity+period. run_ref only catches an exact replay of the SAME
    # run; it does nothing when HexaFlow sends a genuinely new run_ref that
    # happens to re-include consultants already paid earlier this period (the
    # failure mode this guards against). Kept consultants still ingest
    # normally — only the overlapping ones are excluded and reported back, the
    # same fail-loud-never-guess pattern used for doc-gate/missing-sighting
    # exclusions in bank_files.py, rather than silently double-accruing them.
    existing = db.from_("payroll_cases").select("reference,parsed_data").eq(
        "type", "CSI").eq("entity", entity).eq("period", period_month).execute()
    already_in: dict[str, str] = {}   # consultant_id -> reference of the case that already has them
    for row in (existing.data or []):
        ref = row.get("reference") or ""
        for ent in ((row.get("parsed_data") or {}).get("entities") or []):
            for emp in (ent.get("employees") or []):
                eid = str(emp.get("employeeId") or "").strip()
                if eid and eid not in already_in:
                    already_in[eid] = ref

    duplicate_consultants = []
    fresh_consultants = []
    for c in consultants:
        cid = str(c.get("consultant_id") or "").strip()
        if cid and cid in already_in:
            duplicate_consultants.append({
                "consultant_id": cid, "name": c.get("name", ""),
                "existing_case_reference": already_in[cid],
            })
        else:
            fresh_consultants.append(c)

    if not fresh_consultants:
        logger.warning("ingest 409 ALL_CONSULTANTS_ALREADY_INGESTED run_ref=%s entity=%s period=%s "
                       "consultants=%d existing_cases=%s", run_ref, entity, period_month, len(consultants),
                       sorted({d["existing_case_reference"] for d in duplicate_consultants}))
        return _json(409, {"error_code": "ALL_CONSULTANTS_ALREADY_INGESTED",
                           "message": f"Every consultant in this run already has a case for "
                                      f"{entity} {period_month}; nothing new to ingest",
                           "duplicates": duplicate_consultants})
    consultants = fresh_consultants

    # ── Step 3: re-download every document and verify its SHA-256 ────────────
    # Keep the verified bytes in memory so step 5 doesn't download twice.
    verified: list[dict] = []      # one entry per (consultant, document) that passed
    mismatches: list[dict] = []
    async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
        for c in consultants:
            for d in (c.get("documents") or []):
                ref = {"consultant_id": c.get("consultant_id"), "consultant_name": c.get("name"),
                       "document_type": d.get("type"), "filename": d.get("filename")}
                try:
                    resp = await client.get(d["file_url"])
                    resp.raise_for_status()
                    content = resp.content
                except Exception as e:
                    mismatches.append({**ref, "reason": f"download failed: {str(e)[:150]}"})
                    continue
                actual = _sha256(content)
                expected = str(d.get("file_hash", "")).strip().lower()
                if actual.lower() != expected:
                    mismatches.append({**ref, "reason": "hash mismatch",
                                       "expected_hash": expected, "actual_hash": actual})
                    continue
                verified.append({"consultant": c, "doc": d, "content": content, "hash": actual})

    # ── Step 4: any mismatch ⇒ store nothing ─────────────────────────────────
    if mismatches:
        return _json(400, {"error_code": "DOCUMENT_TAMPERED",
                           "message": "One or more documents failed hash verification; nothing was stored",
                           "failures": mismatches})

    document_count = len(verified)

    # ── Steps 5–8: ONE raw psycopg transaction (rollback on any failure) ─────
    try:
        with psycopg.connect(DATABASE_URL, row_factory=dict_row) as conn:
            conn.prepare_threshold = None   # PgBouncer transaction-pool safe
            with conn.cursor() as cur:
                # seq_no for this (type, entity, period) — payroll_cases.seq_no is NOT NULL.
                cur.execute(
                    "SELECT count(*) AS c FROM payroll_cases WHERE type=%s AND entity=%s AND period=%s",
                    ("CSI", entity, period_month),
                )
                seq_no = (cur.fetchone()["c"] or 0) + 1

                # Step 5 + 6: store each file as base64 in file_data, hash_verified=true,
                # source=CSI_GENERATOR. case_id stays NULL until step 8.
                inserted_doc_ids: list = []
                for v in verified:
                    c, d, content = v["consultant"], v["doc"], v["content"]
                    cur.execute(
                        """
                        INSERT INTO consultant_documents
                            (consultant_id, consultant_name, entity, period_month, document_type,
                             filename, file_url, file_data, file_hash, hash_verified, source,
                             client_signed, signed_by, signed_at, valid_from, valid_to,
                             po_value, po_currency, uploaded_by, cost_centre)
                        VALUES (%s,%s,%s,%s,%s, %s,%s,%s,%s,%s,%s, %s,%s,%s,%s,%s, %s,%s,%s,%s)
                        RETURNING id
                        """,
                        [
                            str(c["consultant_id"]), str(c["name"]), entity,
                            str(d.get("period") or period_month), d["type"],
                            d["filename"], d.get("file_url"),
                            base64.b64encode(content).decode(), v["hash"], True, "CSI_GENERATOR",
                            bool(d.get("client_signed", False)), _opt(d.get("signed_by")),
                            _opt(d.get("signed_at")), _opt(d.get("valid_from")), _opt(d.get("valid_to")),
                            _opt(d.get("po_value")), _opt(d.get("po_currency")), generated_by,
                            _opt(c.get("cost_centre")),
                        ],
                    )
                    inserted_doc_ids.append(cur.fetchone()["id"])

                # Step 7: open the payroll case (run_ref→reference, period_month→period).
                # Build parsed_data.entities so the full check engine runs on ingested
                # cases — exact employee field names _build_check_data reads. All salary
                # fields optional; _safe_float defaults bad/missing numbers to 0.
                employees = [
                    {
                        "employeeId":   c.get("consultant_id", ""),
                        "name":         c.get("name", ""),
                        "costCentre":   c.get("cost_centre", ""),
                        # APC (advance-paying) vs CC (credit) client, sent by
                        # HexaFlow per consultant — drives the APC-/CC- expense
                        # accounts and the revenue accrual. Missing or
                        # unrecognised stays '' (unset): Settings → Client
                        # Document Profiles must then say, or the accrual
                        # refuses. Defaulting to CC is what booked every APC
                        # client's COGS as CC (finance, 2026-12-17).
                        "clientType":   (lambda t: t if t in ("APC", "CC") else "")(
                                            str(c.get("client_type") or c.get("margin_type") or "").strip().upper()),
                        "category":     c.get("category", "Local"),
                        "grossSalary":  _safe_float(c.get("gross")),
                        "basicSalary":  _safe_float(c.get("basic")),
                        "claim":        _safe_float(c.get("claims")),
                        "bonus":        _safe_float(c.get("bonus")),
                        "netSalary":    _safe_float(c.get("net_salary")),
                        "ctcHexa":      _safe_float(c.get("ctc_hexa")),
                        "ctcHexaFile":  _safe_float(c.get("ctc_hexa")),
                        "ctcClient":    _safe_float(c.get("ctc_client")),
                        "epfEmployee":  _stat_value(c, "epfEmployee"),
                        "epfEmployer":  _stat_value(c, "epfEmployer"),
                        "epfBasis":     (c.get("epf_basis") or (
                                            "contractor" if c.get("category") == "Contractor"
                                            else "foreign" if (
                                                c.get("category") == "Foreign"
                                                or not is_local_national(c.get("nationality"))
                                            ) else "local_under_60"
                                        )),
                        "socsoEmployee":_stat_value(c, "socsoEmployee"),
                        "socsoEmployer":_stat_value(c, "socsoEmployer"),
                        "eisEmployee":  _safe_float(c.get("eis_employee")),
                        "eisEmployer":  _safe_float(c.get("eis_employer")),
                        # E-SOCSO Lindung 24 Jam — deducted from pay, accrued
                        # and remitted with SOCSO. socsoLindungSent records that
                        # HexaFlow sent the field (0 is then a real 0); without
                        # it the Malaysian accrual refuses to post, since the
                        # COGS would be short by the Lindung (finance, 2026-12-17).
                        "socsoLindung": _safe_float(_first_present(c, _LINDUNG_KEYS)),
                        "socsoLindungSent": _first_present(c, _LINDUNG_KEYS) is not None,
                        "mtd":          _stat_value(c, "mtd"),
                        "hrdf":         _stat_value(c, "hrdf"),
                        # PhilHealth (PH) and SG self-help-group/FWL — zero for MY.
                        "healthEmployee": _stat_value(c, "healthEmployee"),
                        "healthEmployer": _stat_value(c, "healthEmployer"),
                        "shg":          _stat_value(c, "shg"),
                        "totalBilling": _safe_float(c.get("total_billing")),
                        "mgmtFee":      _safe_float(c.get("mgmt_fee")),
                        "bankAccountNumber": c.get("bank_account", ""),
                        "bankName":     c.get("bank_name", ""),
                        "favouriteBeneficiaryCode": c.get("favourite_beneficiary_code", ""),
                    }
                    for c in consultants
                ]
                # statutory[] lines (step 1c) add to the flat figures; a bucket
                # never arrives both ways (refused in step 1c).
                stat_by_id = {id(c): b for c, b in zip(body.get("consultants") or [], feed_stat)}
                for emp, c in zip(employees, consultants):
                    for b, v in (stat_by_id.get(id(c)) or {}).items():
                        emp[b] = round(float(emp.get(b) or 0) + v, 2)
                        if b == "socsoLindung":
                            emp["socsoLindungSent"] = True
                entities = [{"sheetName": entity, "employees": employees}]
                if feed_mapper:
                    # Already validated in step 1b; grouped by client like the template.
                    entities, _errs = feed_mapper[1](consultants)
                consultant_count = len(employees)
                parsed = {
                    "source": "APEX_CSI_GENERATOR", "run_ref": run_ref,
                    "apex_run_ref": apex_run_ref,
                    "hexaflow_csi_run_id": hexaflow_csi_run_id,
                    "cycle_code": cycle_code,
                    "generated_by": generated_by, "generated_at": generated_at,
                    "consultant_count": consultant_count, "document_count": document_count,
                    "totals": totals,
                    "entities": entities,
                    "excluded_duplicate_consultants": duplicate_consultants,
                }
                cur.execute(
                    """
                    INSERT INTO payroll_cases
                        (reference, type, entity, entity_name, period, seq_no, status,
                         parsed_data, uploaded_by_name, uploaded_by_email, uploaded_at)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                    RETURNING id
                    """,
                    [run_ref, "CSI", entity, entity, period_month, seq_no, _CASE_STATUS,
                     Jsonb(parsed), generated_by, generated_by, _now()],
                )
                case_id = cur.fetchone()["id"]

                # Step 8: backfill case_id on the documents just inserted.
                if inserted_doc_ids:
                    cur.execute(
                        "UPDATE consultant_documents SET case_id=%s WHERE id = ANY(%s)",
                        [case_id, inserted_doc_ids],
                    )
            # normal exit ⇒ commit; any exception above ⇒ rollback, nothing stored
    except Exception as e:
        logger.exception("APEX ingest transaction failed for run_ref %s", run_ref)
        return _json(500, {"error_code": "INGEST_FAILED",
                           "message": f"Storage failed and was rolled back: {str(e)[:200]}"})

    # ── Step 9: audit (after commit, best-effort) ────────────────────────────
    await _audit_log(
        db, str(case_id), "CSI_INGESTED", generated_by, None, _get_ip(request),
        {"run_ref": run_ref, "consultant_count": consultant_count,
         "document_count": document_count, "generated_by": generated_by,
         "excluded_duplicate_consultants": duplicate_consultants},
    )
    if duplicate_consultants:
        logger.warning(
            "APEX ingest run_ref=%s excluded %d consultant(s) already covered by an "
            "existing %s %s case: %s",
            run_ref, len(duplicate_consultants), entity, period_month,
            [d["consultant_id"] for d in duplicate_consultants],
        )

    # ── Step 9b: HexaFlow Consultant Finance Profile pull (Pack 5) ───────────
    # Best-effort, decoupled from the case just committed above: a pull failure
    # (bad config, HexaFlow down, timeout) must never undo or fail this ingest.
    # Only triggered for HexaFlow-originated runs (hexaflow_csi_run_id present);
    # older CSI-Generator-only payloads have no run_id to pull against.
    if hexaflow_csi_run_id:
        try:
            await pull_finance_profiles(db, str(case_id), hexaflow_csi_run_id)
        except Exception:
            logger.exception("finance profile pull crashed for case_id=%s", case_id)

    # ── Step 10 ──────────────────────────────────────────────────────────────
    return _json(201, {
        "case_id": str(case_id),
        "run_ref": run_ref,
        "status": _CASE_STATUS,
        "consultant_count": consultant_count,
        "document_count": document_count,
        "excluded_duplicate_consultants": duplicate_consultants,
    })
