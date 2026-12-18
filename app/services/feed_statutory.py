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
    none). It is not statutory: it is kept as ``awsAccrual`` and not booked,
    because finance has no account for it yet.
  * MM: ``SSB``, ``INCOME_TAX``, ``SSB_EE_ER`` (the employee SSB share the
    employer bears — employer cost). Income tax also comes in the flat
    ``mtd``; a bucket from statutory[] replaces its flat field (ingest).
  * Running totals (CPF_OW_SUBJECT, SG_TOTAL_WAGES, MM_TAXABLE_INCOME, …) are
    never sent.
HexaFlow's line names (``CPF_EE``, ``PIT_ER``, …) are accepted as well.
PH has no HexaFlow run yet; its codes are APEX's guess until one arrives.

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
        # 13th-month provision: kept on the row, not booked (no account yet).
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
        **_one("WHT", "mtd"),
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
