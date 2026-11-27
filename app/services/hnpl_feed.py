"""HexaFlow CSI run feed → HNPL (Nepal) employee rows.

Same idea as pthit_feed: each consultant's ``statutory[]`` and
``pay_components[]`` are mapped onto exactly the employee dict
``parser._parse_employee_np`` builds from HNPL's payroll template, so the
accrual (np_accounting), the bulk bank file and the statutory schedules treat
a feed case and an uploaded case the same way.

The codes below are APEX's contract for HNPL (2026-11-27; HexaFlow had no
Nepal payload yet). They follow HNPL's template definitions:

* ``gross`` is HNPL's "Gross Income": it INCLUDES the employer's 20% SSF
  contribution (and travel / education allowances, a TDS refund).
* ``net_salary`` is what is paid (GW: "Net Payable After tax adjustment").
* statutory ``SSF``: employee = the 11% deduction, employer = the 20%
  contribution. The template's "SSF Deduction" is the full 31% remitted, so
  APEX books employee + employer there.
* ``SST`` / ``TDS`` / ``CIT`` / ``PF`` are employee deductions only.

Fail loud, never guess: unknown statutory codes, unknown deduction codes,
amounts that aren't numbers, employer-side tax, internal staff (the feed is
CSI only), or anything but NPR refuses the whole run (422). Whether a row
balances (gross − leave deductions = net + deductions) is checked per person
by np_journal_lines, the same CANNOT_ACCRUE flag the template gets.
"""
from app.services.parser import NP_INTERNAL_BRANCH
from app.services.pthit_feed import _amount, _r2

_STATUTORY_CODES = {"SSF", "SST", "TDS", "CIT", "PF"}

# pay_components[] code → employee-dict field the HNPL accrual reads.
# Earnings not listed (allowances, overtime, bonus, …) are already inside
# gross and need no line of their own, so any other *earning* code is
# accepted as information. A deduction must be listed: an unknown one could
# hide money the journal has no account for.
_EARNING_FIELDS: dict = {
    "BASIC": "basicSalary",
    "TRAVEL_ALLOWANCE": "travelAllowance",
    "EDUCATION_ALLOWANCE": "educationAllowance",
    "TDS_REFUND": "tdsRefund",                     # prior fiscal year, paid inside gross
    "FOREX_TRANSLATION": "forexIncome",            # booked as Travel Allowance (finance)
}
_DEDUCTION_FIELDS: dict = {
    "TAX_ADJUSTMENT": "taxAdjustment",             # → TDS Payable- Staff
    "ADVANCE_RECOVERY": "advanceDeduction",        # → Employee Advance
    "UNPAID_LEAVE_DEDUCTION": "unpaidLeave",       # these three reduce the salary cost
    "ABSENCE_DEDUCTION": "absences",
    "SALARY_DEDUCTION": "salaryDeduction",
    "SST_ARREARS": "sstArrears",                   # prior fiscal year → Staff Receivable
    "TDS_ARREARS": "tdsArrears",
    "FOREX_TRANSLATION": "forexDeduction",         # reduces Travel Allowance (finance)
}


def is_hnpl_feed(entity: str, body: dict) -> bool:
    from app.config import get_entity_country
    return get_entity_country(entity) == "NP" or str(body.get("country") or "").upper() == "NP"


def employee_from_feed(c: dict, ci: int, run_currency: str = "") -> tuple[dict | None, list]:
    """One feed consultant → (HNPL employee dict, problems)."""
    problems: list = []
    name = " ".join(str(c.get("name") or "").split())
    who = f"consultants[{ci}] {name or c.get('consultant_id') or '?'}"
    amt = lambda v, field: _amount(v, f"{who}.{field}", problems)

    ccy = str(c.get("pay_currency") or run_currency or "NPR").strip().upper()
    if ccy != "NPR":
        problems.append(f"{who}: pay_currency {ccy!r} — HNPL pays in NPR only")

    # ── statutory[] ──────────────────────────────────────────────────────────
    stat = {k: 0.0 for k in ("ssfEe", "ssfEr", "sst", "tds", "cit", "pf")}
    statutory = c.get("statutory") or []
    if not isinstance(statutory, list):
        problems.append(f"{who}.statutory must be a list")
        statutory = []
    seen = set()
    for si, s in enumerate(statutory):
        code = str((s or {}).get("code") or "").strip().upper()
        if code not in _STATUTORY_CODES:
            problems.append(f"{who}.statutory[{si}]: unknown code {code or '(blank)'!r}")
            continue
        if code in seen:
            problems.append(f"{who}: statutory code {code} sent twice")
        seen.add(code)
        ee = amt(s.get("employee"), f"statutory[{si}].employee")
        er = amt(s.get("employer"), f"statutory[{si}].employer")
        if code == "SSF":
            stat["ssfEe"] += ee
            stat["ssfEr"] += er
        else:
            if er:
                # HNPL's entries have no employer-borne SST/TDS/CIT/PF.
                problems.append(f"{who}: {code} has an employer share ({er:,.2f}) — "
                                "HNPL books it as an employee deduction only")
            stat[code.lower()] += ee
    for k, v in stat.items():
        if v < 0:
            problems.append(f"{who}: negative {k.upper()} ({v:,.2f})")

    # ── pay_components[] ─────────────────────────────────────────────────────
    comp = {f: 0.0 for f in set(_EARNING_FIELDS.values()) | set(_DEDUCTION_FIELDS.values())}
    components = c.get("pay_components") or []
    if not isinstance(components, list):
        problems.append(f"{who}.pay_components must be a list")
        components = []
    for pi, p in enumerate(components):
        p = p or {}
        code = str(p.get("code") or "").strip().upper()
        kind = str(p.get("kind") or "").strip().lower()
        value = amt(p.get("amount"), f"pay_components[{pi}].amount")
        if kind not in ("earning", "deduction"):
            problems.append(f"{who}.pay_components[{pi}] {code or '?'}: kind must be 'earning' or 'deduction'")
            continue
        table = _EARNING_FIELDS if kind == "earning" else _DEDUCTION_FIELDS
        field = table.get(code)
        if field:
            comp[field] += value
        elif kind == "deduction":
            problems.append(f"{who}.pay_components[{pi}]: unknown deduction code {code or '(blank)'!r}")
        # any other earning: already inside gross, nothing to book separately

    client = " ".join(str(c.get("cost_centre") or "").split())
    if not client:
        problems.append(f"{who}: no cost_centre (client)")
    elif client.lower() == NP_INTERNAL_BRANCH:
        problems.append(f"{who}: internal staff ({client}) — the CSI feed carries client consultants only")

    gross = _r2(amt(c.get("gross"), "gross"))
    ssf_er = _r2(stat["ssfEr"])
    if c.get("claims") not in (None, "") and amt(c.get("claims"), "claims"):
        problems.append(f"{who}: claims — no HNPL account for claims")
    emp = {
        "employeeId":  str(c.get("consultant_id") or "").strip(),
        "eid":         "",
        "name":        name,
        "costCentre":  client,
        "designation": str(c.get("designation") or ""),
        "nationality": "Nepali",
        "basicSalary": _r2(amt(c.get("basic"), "basic") if c.get("basic") not in (None, "") else comp["basicSalary"]),
        "grossSalary": gross,
        "netSalary":   _r2(amt(c.get("net_salary"), "net_salary")),
        "ssfContribution": ssf_er,
        "ssfDeduction":    _r2(stat["ssfEe"] + stat["ssfEr"]),   # the template's 31% line
        "cit":             _r2(stat["cit"]),
        "sst":             _r2(stat["sst"]),
        "tds":             _r2(stat["tds"]),
        "deductionPF":     _r2(stat["pf"]),
        "incomePF":        0,
        "travelAllowance":    _r2(comp["travelAllowance"]),
        "educationAllowance": _r2(comp["educationAllowance"]),
        "taxAdjustment":      _r2(comp["taxAdjustment"]),
        "advanceDeduction":   _r2(comp["advanceDeduction"]),
        "unpaidLeave":        _r2(comp["unpaidLeave"]),
        "absences":           _r2(comp["absences"]),
        "salaryDeduction":    _r2(comp["salaryDeduction"]),
        "forexIncome":        _r2(comp["forexIncome"]),
        "forexDeduction":     _r2(comp["forexDeduction"]),
        "tdsRefund":          _r2(comp["tdsRefund"]),
        "sstArrears":         _r2(comp["sstArrears"]),
        "tdsArrears":         _r2(comp["tdsArrears"]),
        # Bank details normally come from APEX's Nepal employee master; a run
        # (or the finance profile) that carries them is the fallback.
        "bankName":          " ".join(str(c.get("bank_name") or "").split()),
        "bankAccountNumber": "".join(str(c.get("bank_account_number") or c.get("bank_account") or "").split()),
        "bankCode":          str(c.get("bank_code") or "").strip(),
        # Cost = gross, which already includes the employer SSF (as the
        # template parser; equals HexaFlow's own CTC).
        "ctcHexa":     gross, "ctcHexaFile": gross,
        "ctcClient": 0, "totalBilling": 0, "mgmtFee": 0,
        "favouriteBeneficiaryCode": "", "clientType": "",
        "claim": 0, "bonus": 0, "caDedn": 0,
        "epfEmployee": 0, "epfEmployer": 0, "eisEmployee": 0, "eisEmployer": 0,
        "socsoEmployee": 0, "socsoEmployer": 0, "hrdf": 0, "mtd": 0,
    }
    emp["totalDeduction"] = _r2(
        emp["ssfDeduction"] + emp["cit"] + emp["sst"] + emp["tds"] + emp["deductionPF"]
        + emp["taxAdjustment"] + emp["advanceDeduction"] + emp["sstArrears"] + emp["tdsArrears"])
    return (None if problems else emp), problems


def entities_from_feed(consultants: list, run_currency: str = "") -> tuple[list, list]:
    """Feed consultants → (entities grouped by client like the template, problems)."""
    groups: dict = {}
    problems: list = []
    for ci, c in enumerate(consultants):
        emp, errs = employee_from_feed(c, ci, run_currency)
        problems += errs
        if emp is None:
            continue
        g = groups.setdefault(emp["costCentre"].lower(),
                              {"sheetName": emp["costCentre"], "employees": [], "missingColumns": []})
        g["employees"].append(emp)
    out = []
    for g in groups.values():
        g["totalCTC"] = round(sum(e["ctcHexa"] for e in g["employees"]), 2)
        out.append(g)
    return out, problems
