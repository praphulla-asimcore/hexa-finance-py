"""HexaFlow CSI run feed → PTHIT (Indonesia) employee rows.

HexaFlow sends PTHIT runs to POST /api/apex/ingest with ``statutory[]`` and
``pay_components[]`` lists (Lohan's field list, 2026-11-27). This maps each
consultant onto exactly the employee dict ``parser._parse_employee_id`` builds
from the uploaded pay file, so the accrual (id_accounting), the payment, the
statutory schedules and the Mandiri bulk file treat a feed case and an
uploaded case the same way.

Fail loud, never guess: a code APEX doesn't know, an amount that isn't a
number, a USD pay group with no USD details, or a USD net that doesn't match
its IDR figure refuses the whole run (422), because booking it would put
wrong numbers in Zoho. Whether a person's row balances (net = gross − tax −
BPJS − deductions) is checked later, per person, by id_person_lines — the
same CANNOT_ACCRUE flag an uploaded pay file gets.

Amounts arrive in IDR as two-decimal strings. USD-paid consultants also carry
``pay_currency: "USD"``, ``pay_fx_rate`` (the rate their IDR figures were
converted at), the exact USD net to pay (``net_salary_pay_currency``) and
``tax_fx_rate``, the Minister of Finance rate their journals are posted at
(finance, Dec 2026). The USD figures come back from IDR at pay_fx_rate, so
they are exactly the salary advice's.

``end_date`` (YYYY-MM-DD or null: the resignation date if any, else the
contract end) decides Huawei's revenue accrual: only people leaving in the
month are accrued (id_accounting.id_revenue_journals).

EOCs and leave encashment accrued in an earlier month and paid in this run
(Huawei; Amdocs EOC only) come as ``prior_accrual_setoff: {"accrual_month":
"2026-10", "eoc": "…", "leave_encashment": "…"}`` (IDR). Those amounts debit
the accrued liabilities instead of Salary CTC (id_accounting).

A CSI generated before HexaFlow added tax_fx_rate and end_date does not carry
them: a USD person without tax_fx_rate, or a Huawei person without end_date,
refuses the run rather than being guessed.
"""
import re

# statutory[] code → (employee-side field, employer-side field). JKK and JKM
# are employer-only BPJS TK programmes; finance's Zoho account and the pay
# file already combine JHT+JKK+JKM+JP. "BPJS_TK" is HexaFlow's current merged
# figure, accepted until they send the split.
_TK_CODES = ("JHT", "JP", "JKK", "JKM", "BPJS_TK")
_STATUTORY_CODES = set(_TK_CODES) | {"BPJS_KES", "PPH21"}

# pay_components[] code → field of the employee dict. Earnings that the pay
# file sums into "other additions" (EOC, severance, back pay) go there too.
_COMPONENT_FIELDS: dict = {
    "BASIC": "basicSalary", "ALLOWANCE": "allowance", "INCENTIVE": "incentive",
    "OVERTIME": "overtime", "BTA_PERDIEM": "bta", "LEAVE_ENCASHMENT": "leaveEncashment",
    "THR": "thr", "BONUS": "bonus", "EOC_COMPENSATION": "otherAdditions",
    "SEVERANCE": "otherAdditions", "BACK_PAY": "otherAdditions",
    "TAX_BORNE": "grossUp", "NONTAX_ADDITION": "nonTaxableAddition",
    "UNPAID_LEAVE_DEDUCTION": "taxableDeduction", "NONTAX_DEDUCTION": "nonTaxableDeduction",
    "ADVANCE_RECOVERY": "advanceDeduction",
    # "Already paid" has no account in finance's PTHIT entries, so the accrual
    # refuses the row (as it does the pay file's "THR (Already paid)").
    "ALREADY_PAID": "thrPaid",
}
_PAY_CURRENCIES = ("IDR", "USD")
_IC_ENGAGEMENTS = {"independent_consultant", "independent_contractor", "ic"}
_NUM_RE = re.compile(r"^-?\d+(\.\d+)?$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def is_pthit_feed(entity: str, body: dict) -> bool:
    from app.config import get_entity_country
    return get_entity_country(entity) == "ID" or str(body.get("country") or "").upper() == "ID"


def _amount(v, where: str, problems: list) -> float:
    """Strict: None/"" → 0; '1,000.00' or 1000 → 1000.0; anything else is a problem."""
    if v in (None, ""):
        return 0.0
    if isinstance(v, bool):
        problems.append(f"{where}: {v!r} is not an amount")
        return 0.0
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip().replace(",", "")
    if not _NUM_RE.match(s):
        problems.append(f"{where}: {v!r} is not an amount")
        return 0.0
    return float(s)


def _r2(x) -> float:
    return round(float(x or 0) + 0.0, 2)


def employee_from_feed(c: dict, ci: int) -> tuple[dict | None, list]:
    """One feed consultant → (PTHIT employee dict, problems)."""
    problems: list = []
    name = " ".join(str(c.get("name") or "").split())
    who = f"consultants[{ci}] {name or c.get('consultant_id') or '?'}"
    amt = lambda v, field: _amount(v, f"{who}.{field}", problems)

    # ── statutory[] ──────────────────────────────────────────────────────────
    stat = {"pph21": 0.0, "tkEe": 0.0, "tkEr": 0.0, "kesEe": 0.0, "kesEr": 0.0}
    statutory = c.get("statutory") or []
    if not isinstance(statutory, list):
        problems.append(f"{who}.statutory must be a list")
        statutory = []
    for si, s in enumerate(statutory):
        code = str((s or {}).get("code") or "").strip().upper()
        if code not in _STATUTORY_CODES:
            problems.append(f"{who}.statutory[{si}]: unknown code {code or '(blank)'!r}")
            continue
        ee = amt(s.get("employee"), f"statutory[{si}].employee")
        er = amt(s.get("employer"), f"statutory[{si}].employer")
        if code == "PPH21":
            # Company-borne tax arrives on the employer side; either way it is
            # PPh 21 PTHIT owes and remits. Whether it was also grossed up into
            # gross is settled by the row's own net check (id_person_lines).
            stat["pph21"] += ee + er
        elif code == "BPJS_KES":
            stat["kesEe"] += ee
            stat["kesEr"] += er
        else:
            stat["tkEe"] += ee
            stat["tkEr"] += er
    codes = {str((s or {}).get("code") or "").strip().upper() for s in statutory}
    if "BPJS_TK" in codes and codes & {"JHT", "JP", "JKK", "JKM"}:
        problems.append(f"{who}: both the merged BPJS_TK figure and its JHT/JP/JKK/JKM parts were sent")

    # ── pay_components[] ─────────────────────────────────────────────────────
    from app.services.id_accounting import nontax_deduction_key
    comp = {f: 0.0 for f in set(_COMPONENT_FIELDS.values())}
    nontax_split: dict = {}
    components = c.get("pay_components") or []
    if not isinstance(components, list):
        problems.append(f"{who}.pay_components must be a list")
        components = []
    for pi, p in enumerate(components):
        code = str((p or {}).get("code") or "").strip().upper()
        field = _COMPONENT_FIELDS.get(code)
        if not field:
            problems.append(f"{who}.pay_components[{pi}]: unknown code {code or '(blank)'!r}")
            continue
        value = amt(p.get("amount"), f"pay_components[{pi}].amount")
        comp[field] += value
        if code == "NONTAX_DEDUCTION":
            dtype = str(p.get("type") or p.get("deduction_type") or "").strip()
            key = nontax_deduction_key(dtype)
            if key is None:
                problems.append(f"{who}.pay_components[{pi}]: Non-Taxable Deduction type {dtype!r} has no "
                                "account in finance's list — add it (id_accounting.ID_NONTAX_DEDUCTION_TYPES)")
            else:
                nontax_split[key] = nontax_split.get(key, 0.0) + value
    # Deductions are sent as positive amounts; a negative one would flip a
    # credit into a debit, so it is refused rather than guessed.
    for code, field in _COMPONENT_FIELDS.items():
        if field in ("taxableDeduction", "nonTaxableDeduction", "advanceDeduction", "thrPaid") and comp[field] < 0:
            problems.append(f"{who}: {code} is negative ({comp[field]:,.2f})")

    gross = amt(c.get("gross"), "gross")
    basic = amt(c.get("basic"), "basic") if c.get("basic") not in (None, "") else comp["basicSalary"]
    net_idr = amt(c.get("net_salary"), "net_salary")

    # ── pay currency ─────────────────────────────────────────────────────────
    pay_group = str(c.get("pay_group") or "").strip().upper()
    ccy = str(c.get("pay_currency") or "").strip().upper()
    if not ccy:
        if pay_group == "USD":
            problems.append(f"{who}: pay_group USD but no pay_currency — APEX would pay them in IDR")
        ccy = "IDR"
    if ccy not in _PAY_CURRENCIES:
        problems.append(f"{who}: pay_currency {ccy!r} — PTHIT pays in IDR or USD only")
    fx, journal_fx, pay_net, net = 1.0, None, net_idr, net_idr
    if ccy == "USD":
        fx = amt(c.get("pay_fx_rate"), "pay_fx_rate")
        usd = c.get("net_salary_pay_currency")
        if fx <= 0:
            problems.append(f"{who}: USD-paid but no pay_fx_rate")
        # The journals are posted at the Minister of Finance rate (finance, Dec 2026).
        journal_fx = amt(c.get("tax_fx_rate"), "tax_fx_rate")
        if journal_fx <= 0:
            problems.append(f"{who}: USD-paid but no tax_fx_rate (the Minister of Finance rate the journals "
                            "are posted at) — regenerate the CSI in HexaFlow")
        if usd in (None, ""):
            problems.append(f"{who}: USD-paid but no net_salary_pay_currency (the exact USD net to pay)")
        if fx > 0 and usd not in (None, ""):
            pay_net = _r2(amt(usd, "net_salary_pay_currency"))
            net = _r2(pay_net * fx)
            # Half a US cent at the rate is the most rounding can explain.
            if abs(net - net_idr) > max(0.05, 0.006 * fx):
                problems.append(f"{who}: net_salary {net_idr:,.2f} IDR ≠ USD {pay_net:,.2f} × {fx:,.4f}"
                                f" = {net:,.2f} — the IDR figures and the USD net disagree")

    setoff = c.get("prior_accrual_setoff") or {}
    if not isinstance(setoff, dict):
        problems.append(f"{who}.prior_accrual_setoff must be an object")
        setoff = {}
    setoff_eoc = _r2(amt(setoff.get("eoc"), "prior_accrual_setoff.eoc"))
    setoff_leave = _r2(amt(setoff.get("leave_encashment"), "prior_accrual_setoff.leave_encashment"))
    if setoff_eoc < 0 or setoff_leave < 0:
        problems.append(f"{who}: prior_accrual_setoff is negative")
    if (setoff_eoc or setoff_leave) and not str(setoff.get("accrual_month") or "").strip():
        problems.append(f"{who}: prior_accrual_setoff has no accrual_month")

    client = " ".join(str(c.get("cost_centre") or "").split())
    if not client:
        problems.append(f"{who}: no cost_centre (client) — PTHIT accrues client by client")

    # end_date: resignation date if any, else the contract end; null = none.
    from app.services.id_accounting import client_key
    end_date = c.get("contract_end")
    if "end_date" in c:
        end_date = c.get("end_date")
        if end_date not in (None, "") and not _DATE_RE.match(str(end_date).strip()):
            problems.append(f"{who}: end_date {end_date!r} is not YYYY-MM-DD")
    elif client_key(client) == "huawei":
        problems.append(f"{who}: no end_date — Huawei's revenue accrual needs it (people leaving in the "
                        "month) — regenerate the CSI in HexaFlow")

    engagement = str(c.get("engagement_type") or "").strip().lower()
    is_ic = engagement in _IC_ENGAGEMENTS or (not engagement and pay_group == "IC")
    bpjs_tk_ee, bpjs_tk_er = _r2(stat["tkEe"]), _r2(stat["tkEr"])
    kes_ee, kes_er = _r2(stat["kesEe"]), _r2(stat["kesEr"])
    pph21 = _r2(stat["pph21"])
    nontax_add = _r2(comp["nonTaxableAddition"])
    account = re.sub(r"[\s-]", "", str(c.get("bank_account_number") or c.get("bank_account") or ""))
    ctc = _r2(gross + nontax_add + bpjs_tk_er + kes_er)
    emp = {
        "employeeId":    str(c.get("consultant_id") or "").strip(),
        "name":          name,
        "costCentre":    client,
        "nationality":   str(c.get("nationality") or ""),
        "category":      "Foreign" if str(c.get("nationality") or "").lower().startswith("foreign") else "Local",
        "status":        str(c.get("contract_type") or ""),
        "engagementType": engagement, "payGroup": pay_group,
        "isIC":          is_ic,
        "idNumber":      str(c.get("id_number") or ""), "npwp": "", "maritalStatus": str(c.get("ptkp_status") or ""),
        "joinDate": c.get("contract_start"),
        "endDate": str(end_date).strip() if end_date not in (None, "") else None, "resignDate": None,
        "remarks":       "",
        "basicSalary":   _r2(basic), "allowance": _r2(comp["allowance"]),
        "monthlyGross":  _r2(basic + comp["allowance"]),
        "incentive": _r2(comp["incentive"]), "overtime": _r2(comp["overtime"]), "bta": _r2(comp["bta"]),
        "leaveEncashment": _r2(comp["leaveEncashment"]), "thr": _r2(comp["thr"]), "bonus": _r2(comp["bonus"]),
        "grossUp": _r2(comp["grossUp"]), "otherAdditions": _r2(comp["otherAdditions"]),
        "taxableDeduction": _r2(comp["taxableDeduction"]),
        "grossSalary":   _r2(gross),
        "pph21":         pph21,
        "bpjsTkEmployee": bpjs_tk_ee, "bpjsKesEmployee": kes_ee,
        "bpjsTkEmployer": bpjs_tk_er, "bpjsKesEmployer": kes_er,
        "nonTaxableAddition": nontax_add, "nonTaxableDeduction": _r2(comp["nonTaxableDeduction"]),
        "nonTaxableDeductions": {k: _r2(v) for k, v in nontax_split.items() if _r2(v)} or None,
        "advanceDeduction": _r2(comp["advanceDeduction"]), "thrPaid": _r2(comp["thrPaid"]),
        "netSalary":     net,
        "priorAccrualSetoff": ({"accrualMonth": str(setoff.get("accrual_month") or "").strip(),
                                "eoc": setoff_eoc, "leaveEncashment": setoff_leave}
                               if (setoff_eoc or setoff_leave) else None),
        "payCurrency":   ccy, "payNet": pay_net, "fxRate": fx, "journalFxRate": journal_fx,
        # Bank details normally come from the finance profile (filled in when
        # the bank file is built); a run that carries them is used as sent.
        "bankName":      " ".join(str(c.get("bank_name") or "").split()),
        "bankAccountNumber": account,
        "bankAccountName": " ".join(str(c.get("bank_account_holder") or "").split()),
        "bankCode":      str(c.get("bank_code") or "").strip().upper(),
        "bankCurrency":  "", "bankProblem": "",
        # Same cost formula as the pay file: gross income + non-taxable
        # additions + employer BPJS (TK and Kesehatan).
        "ctcHexa":       ctc, "ctcHexaFile": ctc,
        "socsoEmployee": bpjs_tk_ee, "socsoEmployer": bpjs_tk_er,
        "healthEmployee": kes_ee, "healthEmployer": kes_er,
        "mtd":           pph21,
        # Billing drives the revenue accrual (id_accounting.id_revenue_journals).
        "ctcClient":     _r2(amt(c.get("ctc_client"), "ctc_client")),
        "totalBilling":  _r2(amt(c.get("total_billing"), "total_billing")),
        "mgmtFee": 0, "favouriteBeneficiaryCode": "", "clientType": "",
        "claim": _r2(amt(c.get("claims"), "claims")), "caDedn": 0,
        "epfEmployee": 0, "epfEmployer": 0, "eisEmployee": 0, "eisEmployer": 0, "hrdf": 0,
    }
    if emp["claim"]:
        # The pay file has no claims column and finance's entries no account.
        problems.append(f"{who}: claims {emp['claim']:,.2f} — no PTHIT account for claims")
    return (None if problems else emp), problems


def entities_from_feed(consultants: list) -> tuple[list, list]:
    """Feed consultants → (entities grouped by client like the pay file, problems)."""
    groups: dict = {}
    problems: list = []
    for ci, c in enumerate(consultants):
        emp, errs = employee_from_feed(c, ci)
        problems += errs
        if emp is None:
            continue
        key = emp["costCentre"].lower()
        g = groups.setdefault(key, {"sheetName": emp["costCentre"], "employees": [], "missingColumns": []})
        g["employees"].append(emp)
    out = []
    for g in groups.values():
        g["totalCTC"] = round(sum(e["ctcHexa"] for e in g["employees"]), 2)
        out.append(g)
    return out, problems
