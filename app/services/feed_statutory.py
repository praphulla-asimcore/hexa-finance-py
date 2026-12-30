"""HexaFlow ``statutory[]`` lines → APEX's statutory buckets (SG, MM, PH).

PTHIT and HNPL have their own mappers (pthit_feed, hnpl_feed). Malaysia sends
its statutory in flat fields (``epf_employee``, ``socso_employer``, …), which
APEX reads already, so a Malaysian ``statutory[]`` is not read here.

For SG and MM, HexaFlow sends the statutory ONLY in ``statutory[]`` =
``[{code, employee, employer}]`` and leaves the Malaysian flat fields at 0.00
(Lohan, 2026-12-18; HexaFlow csi_run.py:55-75). Until 2026-12-18 APEX read
only the flat fields, so every HSPL and HMCL case booked net pay only.

What HexaFlow sends (Lohan, 2026-12-18):
  * SG: ``CPF``, ``SHG``, ``SDL``, ``AWS`` — AWS is the 13th-month provision
    (AWS_ACCRUAL) on the employer side, sent for every consultant (0.00 when
    none). It is not statutory: it is kept as ``awsAccrual`` and, from
    January 2027, booked to CC – Consultant 13th Month Salary (see
    payroll_cases._csi_components; Finance, 2026-12-21).
  * MM: ``SSB``, ``INCOME_TAX``, ``SSB_EE_ER`` (the employee SSB share the
    employer bears — employer cost). Income tax also comes in the flat
    ``mtd``; a bucket from statutory[] replaces its flat field (ingest).
  * Running totals (CPF_OW_SUBJECT, SG_TOTAL_WAGES, MM_TAXABLE_INCOME, …) are
    never sent.
HexaFlow's line names (``CPF_EE``, ``PIT_ER``, …) are accepted as well.
  * PH (HCI, first run 2026-12-30): ``SSS``, ``PHILHEALTH``, ``PAGIBIG``,
    ``WITHHOLDING_TAX`` (= WHT), and three employer-cost lines that are not
    statutory: ``THIRTEENTH_MONTH`` (13th month accrual → ``awsAccrual``,
    Dr 13th Month Salary), ``LEAVE_ACCRUAL`` (→ ``leaveAccrual``, Dr APC/CC –
    Leave Encashment), both Cr Accrued Consultant Salary; and ``HMO``
    (→ ``hmoEmployee`` / ``hmoEmployer``, Dr Insurance Expense – Consultant
    – APC/CC / Cr HMO Payable). Accounts chosen by Praphulla, 2026-12-30.

Fail loud, never guess: a code APEX doesn't know for the country or an amount
that isn't a number refuses the whole run (422), and so does a consultant
whose cost exceeds gross with no statutory at all (ingest).
"""
from app.services.pthit_feed import _amount

_EE, _ER = "Employee", "Employer"


def _pair(prefix: str) -> tuple:
    return (prefix + _EE, prefix + _ER)


def _split(code: str, prefix: str) -> dict:
    """CODE (both sides), CODE_EE (employee), CODE_ER (employer)."""
    ee, er = _pair(prefix)
    return {code: (ee, er), f"{code}_EE": (ee, ee), f"{code}_ER": (er, er)}


def _one(code: str, bucket: str) -> dict:
    return {code: (bucket, bucket)}


CODES: dict = {
    "SG": {
        **_split("CPF", "epf"), **_one("SDL", "hrdf"),
        **{k: ("shg", "shg") for k in ("CDAC", "ECF", "MBMF", "SINDA", "SHG", "FWL")},
        # 13th-month provision (not statutory): its own accrual line.
        **_one("AWS", "awsAccrual"), **_one("AWS_ACCRUAL", "awsAccrual"),
    },
    "MM": {
        **_split("SSB", "socso"), **_split("SSC", "socso"),
        # Employee share the employer bears (HexaFlow SSB_EE_ER): employer cost.
        "SSB_EE_ER": ("socsoEmployer", "socsoEmployer"),
        **_one("PIT", "mtd"), **_one("PIT_ER", "mtd"), **_one("INCOME_TAX", "mtd"),
    },
    "PH": {
        **_split("SSS", "socso"),
        "SSS_EC": ("socsoEmployer", "socsoEmployer"), "EC": ("socsoEmployer", "socsoEmployer"),
        **_split("PHILHEALTH", "health"), **_split("PHIC", "health"),
        **_split("HDMF", "epf"), **_split("PAGIBIG", "epf"),
        **_one("WHT", "mtd"), **_one("WITHHOLDING_TAX", "mtd"),
        # Not statutory — employer-cost accruals (see the module docstring).
        **_one("THIRTEENTH_MONTH", "awsAccrual"), **_one("THIRTEENTH_MONTH_ACCRUAL", "awsAccrual"),
        **_one("LEAVE_ACCRUAL", "leaveAccrual"),
        **_split("HMO", "hmo"),
    },
}

# The statutory buckets (the accrual books these). awsAccrual is not one.
BUCKETS = ("epfEmployee", "epfEmployer", "socsoEmployee", "socsoEmployer",
           "healthEmployee", "healthEmployer", "hrdf", "shg", "mtd")


def statutory_buckets(c: dict, country: str, who: str) -> tuple[dict, list]:
    """One consultant's statutory[] → ({bucket: amount}, problems). An absent
    or empty list gives ({}, [])."""
    problems: list = []
    lines = c.get("statutory")
    if lines in (None, ""):
        return {}, problems
    if not isinstance(lines, list):
        return {}, [f"{who}.statutory must be a list"]
    codes = CODES.get(country)
    if codes is None:
        return {}, [f"{who}: APEX has no statutory mapping for country {country!r}"] if lines else []
    out: dict = {}
    for si, s in enumerate(lines):
        s = s or {}
        code = str(s.get("code") or "").strip().upper()
        if code not in codes:
            problems.append(f"{who}.statutory[{si}]: unknown {country} code {code or '(blank)'!r}")
            continue
        ee = _amount(s.get("employee"), f"{who}.statutory[{si}].employee", problems)
        er = _amount(s.get("employer"), f"{who}.statutory[{si}].employer", problems)
        if ee < 0 or er < 0:
            problems.append(f"{who}: negative {code} ({ee:,.2f} / {er:,.2f})")
        ee_b, er_b = codes[code]
        out[ee_b] = out.get(ee_b, 0.0) + ee
        out[er_b] = out.get(er_b, 0.0) + er
    return {k: round(v, 2) for k, v in out.items()}, problems


# The 13th month when it is PAID (end of contract). Until 2026-12-21 HexaFlow
# put the paid amount inside gross and net with nothing marking it, so APEX
# costed it a second time. HexaFlow now sends it apart, only in the payout
# month (Lohan, 2026-12-21):
#   "aws_payout": {"wage", "employer_cpf", "sdl", "provision_balance"}
# wage is what was actually paid, before employee CPF; employer_cpf and sdl are
# the extra the payout adds that month (CPF AW ceiling and SDL cap applied, so
# sdl is often 0.00), and both are already inside the CPF / SDL statutory[]
# lines. provision_balance is the AWS accrued to date, this month included,
# before the payout is taken off. Net stays the full amount paid to the bank.
_AWS_PAYOUT_FIELDS = (("wage", "wage"), ("employerCpf", "employer_cpf"),
                      ("sdl", "sdl"), ("provisionBalance", "provision_balance"))


def aws_payout(c: dict, country: str, who: str) -> tuple[dict | None, list]:
    """One consultant's aws_payout → ({wage, employerCpf, sdl,
    provisionBalance} or None, problems). Absent → (None, [])."""
    raw = c.get("aws_payout")
    if raw in (None, "", {}):
        return None, []
    if country != "SG":
        return None, [f"{who}.aws_payout is only for Singapore (the AWS / 13th month)"]
    if not isinstance(raw, dict):
        return None, [f"{who}.aws_payout must be an object"]
    problems: list = []
    missing = [src for _k, src in _AWS_PAYOUT_FIELDS if raw.get(src) in (None, "")]
    if missing:
        problems.append(f"{who}.aws_payout: missing {', '.join(missing)}")
    out = {k: round(_amount(raw.get(src), f"{who}.aws_payout.{src}", problems), 2)
           for k, src in _AWS_PAYOUT_FIELDS}
    negative = [src for k, src in _AWS_PAYOUT_FIELDS if out[k] < 0]
    if negative:
        problems.append(f"{who}.aws_payout: negative {', '.join(negative)}")
    gross = _amount(c.get("gross"), f"{who}.gross", [])
    if out["wage"] > gross + 0.005:
        problems.append(f"{who}.aws_payout.wage ({out['wage']:,.2f}) is more than gross ({gross:,.2f})")
    return out, problems
