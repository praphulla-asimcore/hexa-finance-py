"""HexaFlow ``statutory[]`` lines → APEX's statutory buckets (MY, PH, SG, MM).

PTHIT and HNPL have their own mappers (pthit_feed, hnpl_feed). For the other
countries APEX read only flat fields (``cpf_employee``, ``ssb_employer``, …).
HexaFlow computes the statutory for SG, MM and PH itself (its export of
2026-12-18) and sends it as ``statutory[]`` = ``[{code, employee, employer}]``,
so every HSPL and HMCL case reached APEX with CPF / SDL / SHG / SSB / PIT at 0
and the accruals booked net pay only.

Each code maps to (employee-side bucket, employer-side bucket). The codes are
HexaFlow's scheme names and its engine's posted-line names (csi_run.py), so
either ``{"code": "CPF", "employee": …, "employer": …}`` or one line per
``CPF_EE`` / ``CPF_ER`` books the same way. Employer-borne shares
(MM ``SSB_EE_ER``, ``PIT_ER``) are employer cost: they are not deducted from
net, and the accrual debits them to the statutory expense all the same.

Fail loud, never guess: a code APEX doesn't know for the entity's country, an
amount that isn't a number, a bucket sent both as a flat field and in
``statutory[]``, or a PH/SG/MM consultant whose cost exceeds gross with no
statutory at all refuses the whole run (422) — booking it would leave CPF,
SSB, PIT … out of the books, which is what happened in Oct/Nov 2026.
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
    "MY": {
        **_split("EPF", "epf"), **_split("SOCSO", "socso"), **_split("EIS", "eis"),
        **_one("HRDF", "hrdf"), **_one("MTD", "mtd"), **_one("PCB", "mtd"),
        **_one("LINDUNG", "socsoLindung"), **_one("SOCSO_LINDUNG", "socsoLindung"),
    },
    "SG": {
        **_split("CPF", "epf"), **_one("SDL", "hrdf"),
        **{k: ("shg", "shg") for k in ("CDAC", "ECF", "MBMF", "SINDA", "SHG", "FWL")},
    },
    "MM": {
        **_split("SSB", "socso"), **_split("SSC", "socso"),
        # Employee share the employer bears (HexaFlow SSB_EE_ER): employer cost.
        "SSB_EE_ER": ("socsoEmployer", "socsoEmployer"),
        **_one("PIT", "mtd"), **_one("PIT_ER", "mtd"),
    },
    "PH": {
        **_split("SSS", "socso"),
        "SSS_EC": ("socsoEmployer", "socsoEmployer"), "EC": ("socsoEmployer", "socsoEmployer"),
        **_split("PHILHEALTH", "health"), **_split("PHIC", "health"),
        **_split("HDMF", "epf"), **_split("PAGIBIG", "epf"),
        **_one("WHT", "mtd"),
    },
}

BUCKETS = ("epfEmployee", "epfEmployer", "socsoEmployee", "socsoEmployer",
           "eisEmployee", "eisEmployer", "healthEmployee", "healthEmployer",
           "hrdf", "shg", "mtd", "socsoLindung")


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
