import io
import re
from datetime import datetime, date
from openpyxl import load_workbook
import xlrd

from app.services.statutory_rates import (
    socso_contribution, eis_contribution, epf_contribution, epf_basis,
)


def _json_safe(obj):
    """Recursively convert non-JSON-serializable values (datetime, date) to strings."""
    if isinstance(obj, (datetime, date)):
        return obj.isoformat()
    if isinstance(obj, dict):
        return {k: _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_json_safe(v) for v in obj]
    return obj


# ─── CSI parser ───────────────────────────────────────────────────────────────

# New template column names (HSSB_CSI Template_New.xlsx)
# Old template column names kept as fallbacks for backwards compatibility.

_ENTITY_ALIASES: dict[str, str] = {
    "HEDU": "KISB",
}


def _to_num(val) -> float:
    if val is None or val == "":
        return 0.0
    try:
        return float(str(val).replace(",", ""))
    except (ValueError, TypeError):
        return 0.0


def _get(row, col_map, *keys) -> float:
    """Return numeric value for the first key found in col_map."""
    for key in keys:
        idx = col_map.get(key)
        if idx is not None and idx < len(row):
            return _to_num(row[idx])
    return 0.0


def _get_str(row, col_map, *keys) -> str:
    """Return string value for the first key found in col_map."""
    for key in keys:
        idx = col_map.get(key)
        if idx is not None and idx < len(row):
            val = row[idx]
            if val is not None:
                return str(val).strip()
    return ""


def _get_raw(row, col_map, *keys) -> str:
    """A date cell as ISO YYYY-MM-DD (JSON-safe), else its text; "" if absent."""
    import datetime as _dt
    for key in keys:
        idx = col_map.get(key)
        if idx is not None and idx < len(row) and row[idx] not in (None, ""):
            v = row[idx]
            if isinstance(v, (_dt.datetime, _dt.date)):
                return v.strftime("%Y-%m-%d")
            return str(v).strip()
    return ""


def _build_col_map(header_row) -> dict:
    """name → column index. A repeated name keeps mapping to its last column
    (as before), and its columns are also keyed "name#1", "name#2"… in order
    (HNPL's final template has "Forex Translation" on both sides of Gross)."""
    col_map, seen = {}, {}
    for idx, cell in enumerate(header_row):
        if cell is None:
            continue
        name = str(cell).strip()
        col_map[name] = idx
        seen.setdefault(name, []).append(idx)
    for name, idxs in seen.items():
        if len(idxs) > 1:
            col_map.update({f"{name}#{n}": idx for n, idx in enumerate(idxs, 1)})
    return col_map


_LINDUNG_COLUMNS = ("SOCSO Lindung 24 Jam", "SOCSO Lindung", "Lindung 24 Jam", "Lindung L24")


def _client_type(value) -> str:
    """'APC' | 'CC' when the value says so, otherwise '' (unset)."""
    v = str(value or "").strip().upper()
    return v if v in ("APC", "CC") else ""


def _parse_employee_my(row, col_map) -> dict | None:
    """Parse one CSI employee row against the Malaysian template. Returns
    None if row should be skipped."""
    emp_id_idx = col_map.get("Employee ID")
    if emp_id_idx is None or emp_id_idx >= len(row):
        return None
    emp_id_val = row[emp_id_idx]
    if emp_id_val is None or str(emp_id_val).strip() == "":
        return None

    ctc_hexa = _get(row, col_map, "CTC Hexa")
    if ctc_hexa == 0:
        return None

    return {
        "employeeId":    str(emp_id_val).strip(),
        # New template uses "Name"; old uses "Nickname / Name"
        "name":          _get_str(row, col_map, "Nickname / Name", "Name"),
        "nationality":   _get_str(row, col_map, "Nationality"),
        # Age for EPF 60+ / SOCSO Category 2 / EIS (statutory_enrich): the
        # Date of Birth wins over a typed Age. Neither column → under 60.
        "age":           _get_str(row, col_map, "Age"),
        "dateOfBirth":   _get_raw(row, col_map, "Date of Birth", "DOB", "Date Of Birth"),
        # New template uses "Client"; old uses "Cost Centre"
        "costCentre":    _get_str(row, col_map, "Cost Centre", "Client"),
        # Maybank CMS Favourite Beneficiary/Biller Code — written into col 4 of the
        # RCGEN2 bank file. Optional in the CSI; when present it overrides the
        # consultant-DB (Airtable) value during bank-file generation.
        "favouriteBeneficiaryCode": _get_str(
            row, col_map,
            "Favourite Beneficiary Code", "Favorite Beneficiary Code",
            "Favourite Beneficiary/Biller Code", "Favorite Beneficiary/Biller Code"),
        # APC / CC only when the file says so. Anything else (blank, or a
        # Margin Type such as "Percentage") stays unset: the accrual refuses
        # an unset client rather than book it as CC (finance, 2026-12-17).
        "clientType":    _client_type(_get_str(row, col_map, "Client Type", "Margin Type")),
        "grossSalary":   _get(row, col_map, "Gross Salary"),
        "basicSalary":   _get(row, col_map, "Basic Pay", "Basic Salary"),
        # New template uses "Claims Amount"; old uses "Claim"
        "claim":         _get(row, col_map, "Claim", "Claims Amount"),
        "bonus":         sum(_get(row, col_map, c) for c in [
                             "Commission (Daily/Weekly/Monthly)",
                             "Retirement Bonus (Monthly)",
                             "Retirement contribution"]),
        "caDedn":        sum(_get(row, col_map, c) for c in [
                             "Deduction", "Deduction (from Net Salary)"]),
        "epfEmployee":   _get(row, col_map, "EPF Employee"),
        "epfEmployer":   _get(row, col_map, "EPF Employer"),
        "eisEmployee":   _get(row, col_map, "EIS Employee"),
        "eisEmployer":   _get(row, col_map, "EIS Employer"),
        "socsoEmployee": _get(row, col_map, "SOCSO Employee"),
        "socsoEmployer": _get(row, col_map, "SOCSO Employer"),
        # E-SOCSO Lindung 24 Jam: deducted from the consultant's pay and
        # remitted with SOCSO, so it is part of the COGS accrual. The flag
        # records that the file carries the column, so a 0 is a real 0.
        "socsoLindung":  _get(row, col_map, *_LINDUNG_COLUMNS),
        "socsoLindungSent": any(c in col_map for c in _LINDUNG_COLUMNS),
        "hrdf":          _get(row, col_map, "HRDF"),
        "mtd":           _get(row, col_map, "MTD"),
        "ctcHexa":       ctc_hexa,
        # File's own CTC Hexa, preserved verbatim. statutory_enrich overwrites
        # ``ctcHexa`` with a rate-table recompute (for accrual/statutory use),
        # so keep the file value for margin checks that must compare against the
        # file's CTC Client on the SAME costing basis.
        "ctcHexaFile":   ctc_hexa,
        "netSalary":     _get(row, col_map, "Net Salary"),
        "ctcClient":     _get(row, col_map, "CTC Client"),
        "totalBilling":  _get(row, col_map, "Total Billing"),
        "mgmtFee":       _get(row, col_map, "Mgmt Fee (RM)"),
    }


# ─── Indonesia (PTHIT) ────────────────────────────────────────────────────────
# "PTHIT CSI Template.xlsx" (Salary Advise, 2026-11): one sheet per pay
# currency ("Sep 2026 (IDR)", "Sep 2026 (USD)"), a two-row header (group names
# on the first row, e.g. "Employee Contribution", their parts on the second,
# e.g. "BPJS TK (JHT) 2%"), one row per person grouped by the Project column.
# Every figure is a formula, so the file must have been saved by Excel (cached
# values). Sheets without a "Net Transfer" header — TER (tax table), Former
# Employee (back-up for rows already on the IDR sheet) — are not pay sheets.
# The USD sheet shows its people twice: in USD, then converted at the MoF rate,
# each block closed by a "Total Amount" row; only the USD block is read, and
# converted here at that same rate, so every amount in the case is IDR.

def _id_norm(val) -> str:
    return " ".join(str(val or "").replace("\n", " ").split()).lower()


def _id_find_header(rows) -> int | None:
    for i, row in enumerate(rows):
        names = {_id_norm(c) for c in row or ()}
        if "name" in names and "gross income" in names and any(
                n.startswith(("net transfer", "nett transfer")) for n in names):
            return i
    return None


def _id_columns(head, sub) -> tuple[dict, list]:
    """field → column index, from the two header rows. Group parts are found
    by keyword inside their group, so a changed rate in a sub-header
    ("BPJS (JHT+JKK+JKM) 4,24%") doesn't break the mapping."""
    main: dict = {}
    for i, c in enumerate(head):
        n = _id_norm(c)
        if n and n not in main:
            main[n] = i
    subs = {i: _id_norm(c) for i, c in enumerate(sub or ()) if _id_norm(c)}

    def first(*prefixes):
        return next((i for n, i in sorted(main.items(), key=lambda kv: kv[1])
                     if n.startswith(prefixes)), None)

    cols = {
        "project": first("project"), "nationality": first("nationality"),
        "status": first("status"), "name": main.get("name"),
        "joinDate": first("join date"), "endDate": first("end date"), "resignDate": first("resign date"),
        "idNumber": first("ktp"), "npwp": first("npwp"), "maritalStatus": first("marital status"),
        "basicSalary": first("basic salary"), "allowance": first("allowance"),
        "monthlyGross": first("gross salary"), "taxableDeduction": first("(taxable) deduction"),
        "grossIncome": main.get("gross income"), "pph21": first("pph 21", "pph21"),
        "nonTaxableAddition": first("non-taxable addition"),
        "nonTaxableDeduction": next((i for n, i in sorted(main.items(), key=lambda kv: kv[1])
                                     if n.startswith("non-taxable deduction") and "type" not in n), None),
        "advanceDeduction": first("advance deduction"),
        "thrPaid": next((i for n, i in main.items() if n.startswith("thr") and "already paid" in n), None),
        "net": first("net transfer", "nett transfer"),
        "remarks": first("remarks"), "bankTransfer": first("bank transfer"),
        # Finance (25 Dec 2026): billing for the revenue accrual, and the kind
        # of each Non-Taxable Deduction (or it is written in Remarks).
        "totalBilling": first("total billing"),
        "nonTaxableDeductionType": first("non-taxable deduction type", "non taxable deduction type",
                                         "deduction type"),
    }
    missing = [f for f in ("project", "name", "grossIncome", "pph21", "net") if cols[f] is None]

    def span(start_key, end_key):
        a, b = main.get(start_key), main.get(end_key)
        return [] if a is None or b is None else [i for i in range(a, b) if i in subs]

    # Taxable additions: every part between "(Taxable) Addition" and "(Taxable) Deduction".
    add = span("(taxable) addition", "(taxable) deduction")
    if not add and main.get("(taxable) addition") is not None:
        add = [main["(taxable) addition"]]
    additions = {}
    for key, words in (("incentive", ("incentive", "galloping")), ("overtime", ("overtime",)),
                       ("bta", ("bta", "perdiem")), ("leaveEncashment", ("leave encashment",)),
                       ("bonus", ("bonus",)), ("grossUp", ("borne by com", "gross up"))):
        additions[key] = next((i for i in add if any(w in subs[i] for w in words)), None)
    additions["thr"] = next((i for i in add if subs[i] == "thr"), None)
    cols.update(additions)
    cols["otherAdditions"] = [i for i in add if i not in additions.values()]

    for side, (a, b) in (("Employee", ("employee contribution", "company contribution")),
                         ("Employer", ("company contribution", "non-taxable addition"))):
        part = span(a, b)
        cols[f"jht{side}"] = next((i for i in part if "jht" in subs[i]), None)
        cols[f"jp{side}"] = next((i for i in part if "(jp)" in subs[i]), None)
        cols[f"kes{side}"] = next((i for i in part if "kesehatan" in subs[i]), None)
        if not part:
            missing.append(f"{a.title()} (BPJS parts)")
    return cols, missing


_ID_BANK_RE = re.compile(
    r"^\s*(?P<bank>.*?)[\s.:]*(?P<acct>\d[\d\- ]*\d[A-Za-z]*)\s*(?:\((?P<ccy>[A-Za-z]{3})\))?\s*"
    r"(?:a/n|an)\s+(?P<holder>.+?)\s*$", re.I)


def parse_id_bank_transfer(text: str) -> dict:
    """'Bank Mandiri : 124-00-0992973-9 (USD) a/n Bikash Kumar Agarwal' →
    bank / account (digits only) / currency / holder. ``problem`` is set when
    the cell can't be read safely — nothing is guessed on a payment field."""
    raw = " ".join(str(text or "").split())
    m = _ID_BANK_RE.match(raw)
    if not m:
        return {"bankName": "", "bankAccountNumber": "", "bankAccountName": "", "bankCurrency": "",
                "bankProblem": (f"Bank Transfer '{raw}' has no bank account number" if raw
                                else "Bank Transfer is blank")}
    acct_raw = m["acct"]
    holder = re.sub(r"\s*\(.*?\)\s*$", "", m["holder"]).strip()   # "(change per feb 24)"
    bank = re.sub(r"\s+", " ", m["bank"]).strip(" .:")
    out = {"bankName": bank, "bankAccountNumber": re.sub(r"\D", "", acct_raw),
           "bankAccountName": holder, "bankCurrency": (m["ccy"] or "").upper(), "bankProblem": ""}
    if re.search(r"[A-Za-z]", acct_raw):
        out["bankProblem"] = f"Account number '{acct_raw}' contains letters — confirm the account"
    elif not bank:
        out["bankProblem"] = "Bank name missing in Bank Transfer"
    return out


_ID_KIND_RE = re.compile(r"([A-Za-z][A-Za-z0-9 /&()'-]*?)\s*[:=]\s*(?:Rp\.?\s*)?(\d[\d.,]*)")


def _id_amount(text: str) -> float:
    """'650,000' / '650.000' / '650000.50' → number (dots as thousands when
    they group by three, the Indonesian way)."""
    t = text.strip().rstrip(".,")
    if re.fullmatch(r"\d{1,3}(\.\d{3})+(,\d+)?", t):
        t = t.replace(".", "").replace(",", ".")
    else:
        t = t.replace(",", "")
    try:
        return float(t)
    except ValueError:
        return 0.0


# Kinds a note cell may name (finance, 28 Dec 2026: the reason is often only in
# an unheaded note column, e.g. BI "Under deducted PPh21 in Jan & Feb26,
# deducted in Dec26 payroll"). The catch-all "other" is never read from a note.
_NOTE_SKIP_KINDS = {"other"}


def _kind_from_notes(notes) -> str | None:
    """The one kind the row's note cells name (a cell that starts with a kind,
    longest kind first); None if none, or if the notes name different kinds."""
    from app.services.id_accounting import ID_NONTAX_DEDUCTION_TYPES
    names = sorted((k for k in ID_NONTAX_DEDUCTION_TYPES if k not in _NOTE_SKIP_KINDS), key=len, reverse=True)
    found = set()
    for note in notes or ():
        n = " ".join(re.sub(r"[^a-z0-9]+", " ", str(note or "").lower()).split())
        hit = next((k for k in names if n == k or n.startswith(k + " ")), None)
        if hit:
            found.add(ID_NONTAX_DEDUCTION_TYPES[hit])
    return found.pop() if len(found) == 1 else None


def parse_id_deduction_kinds(type_cell: str, remarks: str, total: float, notes=()) -> tuple[dict, str]:
    """The kind of a Non-Taxable Deduction → ({account kind: amount}, problem).
    Read from the 'Non-Taxable Deduction Type' column ('Travel', or
    'Travel: 400,000; Laptop rental: 250,000'), else from 'Kind: amount' in
    Remarks. Kinds are finance's list (id_accounting.ID_NONTAX_DEDUCTION_TYPES).
    Finance (25 Dec 2026): a deduction whose kind can't be read stops the
    accrual — it no longer goes to KITAS(DP) Advance by default."""
    from app.services.id_accounting import ID_NONTAX_DEDUCTION_TYPES, nontax_deduction_key
    if not total:
        return {}, ""
    type_cell = " ".join(str(type_cell or "").split())
    pairs = _ID_KIND_RE.findall(type_cell) or _ID_KIND_RE.findall(str(remarks or ""))
    if type_cell and not pairs:
        pairs = [(type_cell, None)]
    split, unknown = {}, []
    for kind, amount in pairs:
        key = nontax_deduction_key(kind) if kind.strip() else None
        if key is None:
            unknown.append(kind.strip())
            continue
        a = total if amount is None else _id_amount(amount)
        split[key] = round(split.get(key, 0.0) + a, 2)
    if split and abs(sum(split.values()) - total) <= 0.005:
        return split, ""
    if not pairs:   # nothing in Type or Remarks: a note cell naming one kind covers it all
        key = _kind_from_notes(notes)
        if key:
            return {key: round(total, 2)}, ""
    kinds = ", ".join(sorted({k.title() for k in ID_NONTAX_DEDUCTION_TYPES}))
    if unknown and not split:
        why = f"kind {', '.join(repr(u) for u in unknown)} is not on finance's list"
    elif split:
        why = f"the kinds given add up to {sum(split.values()):,.2f}"
    else:
        why = "no kind given"
    return {}, (f"Non-Taxable Deduction {total:,.2f}: {why}. Write its kind in the 'Non-Taxable Deduction "
                f"Type' column or in Remarks as 'Kind: amount' — kinds: {kinds}")


def _id_fx_rate(rows) -> float | None:
    """The MoF exchange rate, written in the cell below its 'MoF Ex. Rate' label."""
    for r, row in enumerate(rows):
        for c, val in enumerate(row or ()):
            if _id_norm(val).startswith("mof ex"):
                below = rows[r + 1] if r + 1 < len(rows) else ()
                rate = _to_num(below[c]) if c < len(below) else 0
                return rate or None
    return None


def _parse_employee_id(row, cols: dict, fx: float = 1.0, pay_currency: str = "IDR") -> dict | None:
    """One PTHIT pay row → employee dict, every amount in IDR. None for a row
    with no name or no figures at all (e.g. a resigned person left at zero)."""
    def cell(key):
        i = cols.get(key)
        return row[i] if i is not None and i < len(row) else None

    def num(key):
        return _to_num(cell(key))

    def txt(key):
        v = cell(key)
        return "" if v is None else " ".join(str(v).split())

    name = txt("name")
    if not name or name.lower().startswith("total"):
        return None
    raw = {k: num(k) for k in (
        "basicSalary", "allowance", "monthlyGross", "incentive", "overtime", "bta", "leaveEncashment",
        "thr", "bonus", "grossUp", "taxableDeduction", "grossIncome", "pph21",
        "jhtEmployee", "jpEmployee", "kesEmployee", "jhtEmployer", "jpEmployer", "kesEmployer",
        "nonTaxableAddition", "nonTaxableDeduction", "advanceDeduction", "thrPaid", "net", "totalBilling")}
    raw["otherAdditions"] = sum(_to_num(row[i]) for i in cols.get("otherAdditions", []) if i < len(row))
    if not any(raw.values()):
        return None
    idr = {k: round(v * fx, 2) for k, v in raw.items()}
    # USD: the bank pays the net to the cent, so book exactly that, converted —
    # the payment journal (same USD amount, same rate) then clears it to zero.
    idr["net"] = round(round(raw["net"], 2) * fx, 2)

    bpjs_tk_ee = round(idr["jhtEmployee"] + idr["jpEmployee"], 2)
    bpjs_tk_er = round(idr["jhtEmployer"] + idr["jpEmployer"], 2)
    employer = round(bpjs_tk_er + idr["kesEmployer"], 2)
    status = txt("status")
    nationality = txt("nationality")
    id_number = txt("idNumber")
    npwp = txt("npwp")
    bank = parse_id_bank_transfer(txt("bankTransfer"))
    mapped = set()
    for v in cols.values():
        mapped.update(v if isinstance(v, list) else [v])
    notes = [c for i, c in enumerate(row) if i not in mapped and isinstance(c, str) and c.strip()]
    kinds, kind_problem = parse_id_deduction_kinds(txt("nonTaxableDeductionType"), txt("remarks"),
                                                   idr["nonTaxableDeduction"], notes)
    if fx != 1.0 and kinds:   # amounts written in the cell are the sheet's currency
        kinds = {k: round(v * fx, 2) for k, v in kinds.items()}
        top = max(kinds, key=kinds.get)
        kinds[top] = round(kinds[top] + idr["nonTaxableDeduction"] - sum(kinds.values()), 2)
    return {
        "employeeId":    id_number or (npwp if any(ch.isdigit() for ch in npwp) else "") or name,
        "name":          name,
        "costCentre":    txt("project"),
        "nationality":   nationality,
        "category":      "Foreign" if nationality.lower().startswith("foreign") else "Local",
        "status":        status,
        # Huawei's independent contractors are booked one by one (finance's
        # PTHIT entries). The file has no marker for them yet, so "IC" in the
        # Status column is what identifies one.
        "isIC":          bool(re.search(r"\bIC\b|independent (?:contractor|consultant)", status, re.I)),
        "idNumber":      id_number, "npwp": npwp, "maritalStatus": txt("maritalStatus"),
        "joinDate": cell("joinDate"), "endDate": cell("endDate"), "resignDate": cell("resignDate"),
        "remarks":       txt("remarks"),
        "basicSalary":   idr["basicSalary"], "allowance": idr["allowance"],
        "monthlyGross":  idr["monthlyGross"],
        "incentive": idr["incentive"], "overtime": idr["overtime"], "bta": idr["bta"],
        "leaveEncashment": idr["leaveEncashment"], "thr": idr["thr"], "bonus": idr["bonus"],
        "grossUp": idr["grossUp"], "otherAdditions": idr["otherAdditions"],
        "taxableDeduction": idr["taxableDeduction"],
        "grossSalary":   idr["grossIncome"],          # Gross Income (taxable)
        "pph21":         idr["pph21"],
        "bpjsTkEmployee":  bpjs_tk_ee, "bpjsKesEmployee": idr["kesEmployee"],
        "bpjsTkEmployer":  bpjs_tk_er, "bpjsKesEmployer": idr["kesEmployer"],
        "nonTaxableAddition": idr["nonTaxableAddition"], "nonTaxableDeduction": idr["nonTaxableDeduction"],
        "advanceDeduction":   idr["advanceDeduction"], "thrPaid": idr["thrPaid"],
        "nonTaxableDeductions": kinds or None, "nonTaxableDeductionProblem": kind_problem,
        "netSalary":     idr["net"],
        "payCurrency":   pay_currency, "payNet": round(raw["net"], 2), "fxRate": fx,
        **bank,
        # Cost to PTHIT: gross income + non-taxable additions + employer BPJS.
        "ctcHexa":       round(idr["grossIncome"] + idr["nonTaxableAddition"] + employer, 2),
        "ctcHexaFile":   round(idr["grossIncome"] + idr["nonTaxableAddition"] + employer, 2),
        # Shared statutory buckets, so the statutory schedules and the check
        # summary read PTHIT like the other countries: BPJS TK in socso*,
        # BPJS Kesehatan in health*, PPh21 in mtd.
        "socsoEmployee": bpjs_tk_ee, "socsoEmployer": bpjs_tk_er,
        "healthEmployee": idr["kesEmployee"], "healthEmployer": idr["kesEmployer"],
        "mtd":           idr["pph21"],
        # Total Billing (from Dec 2026) feeds the revenue accrual; no CTC Client / Mgmt Fee.
        "ctcClient": 0, "totalBilling": idr["totalBilling"], "hasBillingColumn": cols.get("totalBilling") is not None,
        "mgmtFee": 0,
        "favouriteBeneficiaryCode": "", "clientType": "",
        "claim": 0, "caDedn": 0,
        "epfEmployee": 0, "epfEmployer": 0, "eisEmployee": 0, "eisEmployer": 0, "hrdf": 0,
    }


def _process_sheets_id(sheets: list[tuple[str, list]]) -> list[dict]:
    """PTHIT pay sheets → one entity per Project (a project on both the IDR
    and USD sheets becomes one entity; its people keep their pay currency)."""
    groups: dict = {}
    order: list = []
    for sheet_name, rows in sheets:
        h = _id_find_header(rows or [])
        if h is None:
            continue
        cols, missing = _id_columns(rows[h], rows[h + 1] if h + 1 < len(rows) else ())
        usd = "(usd)" in sheet_name.lower()
        fx = 1.0
        if usd:
            fx = _id_fx_rate(rows[:h + 2]) or 0
            if not fx:
                raise ValueError(f"Sheet '{sheet_name}': no MoF exchange rate found (the 'MoF Ex. Rate' cell)")
        for row in rows[h + 2:]:
            if not row:
                continue
            if any(_id_norm(c).startswith("total amount") for c in row):
                break   # USD sheet: the IDR-converted copy of the same people follows
            emp = _parse_employee_id(row, cols, fx, "USD" if usd else "IDR")
            if emp is None:
                continue
            key = (emp["costCentre"] or sheet_name.strip())
            if key.lower() not in groups:
                groups[key.lower()] = {"sheetName": key, "employees": [], "missingColumns": []}
                order.append(key.lower())
            g = groups[key.lower()]
            g["employees"].append(emp)
            g["missingColumns"] = sorted(set(g["missingColumns"]) | set(missing))
    out = []
    for k in order:
        g = groups[k]
        g["totalCTC"] = round(sum(e["ctcHexa"] for e in g["employees"]), 2)
        out.append(g)
    return out


def _np_sides(row, col_map, name) -> tuple[float, float]:
    """(earnings, deductions) for a column HNPL can carry on either side of
    Gross Income — columns left of Gross Income are earnings."""
    gross_idx = col_map.get("Gross Income", -1)
    idxs = {i for k, i in col_map.items()
            if k == name or (k.startswith(name + "#") and k[len(name) + 1:].isdigit())}
    earn = sum(_to_num(row[i]) for i in idxs if i < gross_idx and i < len(row))
    dedn = sum(_to_num(row[i]) for i in idxs if i > gross_idx and i < len(row))
    return earn, dedn


# HNPL advance recovered from pay → CR Employee Advance. The template says
# "Advance Pay deduction", but files carry other wordings and cases ("Advance
# Pay Deduction", "Advance Deduction", "Salary Advance", …); an unread advance
# left the journal short by exactly the advance (CANNOT_ACCRUE, 2026-12-30).
_NP_ADVANCE_NAMES = ("advance pay deduction", "advance deduction", "advance salary deduction",
                     "salary advance deduction", "advance recovery", "advance recovered")
# Bare names could equally be an advance PAID (an earning), so they count only
# on the deductions side of the sheet: to the right of Gross Income.
_NP_ADVANCE_BARE = ("salary advance", "advance salary", "employee advance", "staff advance",
                    "advance pay", "advance")


def _np_norm(name) -> str:
    return re.sub(r"[^a-z]+", " ", str(name).lower()).strip()


def _np_named(col_map, *wanted) -> list:
    """The header for the first of ``wanted`` present, case and spacing ignored."""
    by_norm = {}
    for name in col_map:
        if "#" not in str(name):
            by_norm.setdefault(_np_norm(name), name)
    return [by_norm[w] for w in wanted if w in by_norm][:1]


def _np_advance_columns(col_map) -> list:
    """Every header that holds an advance deduction: the known deduction
    wordings and any header naming an advance with a deduction or recovery
    (all of them — a file may have several). Only when there is none, a bare
    advance name placed after Gross Income."""
    by_norm = {}
    for name in col_map:
        if "#" not in str(name):
            by_norm.setdefault(_np_norm(name), name)
    found = [name for norm, name in by_norm.items()
             if norm in _NP_ADVANCE_NAMES
             or ("advance" in norm and ("deduct" in norm or "recover" in norm))]
    if found:
        return found
    gross_idx = col_map.get(by_norm.get("gross income", ""), None)
    if gross_idx is not None:
        for wanted in _NP_ADVANCE_BARE:
            name = by_norm.get(wanted)
            if name is not None and col_map[name] > gross_idx:
                return [name]
    return []


def _parse_employee_np(row, col_map) -> dict | None:
    """Parse one CSI employee row against Nepal's payroll register format
    (mapped from Nepal_CSI_Sample.xlsx, 2026-08-03 — SBC/Time Energy/GW
    client sheets, one row per employee, no "Entity" column so each sheet is
    one client, same as Malaysia's older single-sheet-per-entity format).
    Also reads the internal "HNPL_Final Template Pay Calculation" (finance,
    2026-10-30): Employee/EID/EIN/Branch/Department/Designation, earnings up
    to Gross Income, deductions up to Total Deduction, then Net Salary.

    EIN (Employee Identification Number) is the canonical identifier,
    confirmed over EID (a per-file internal row number) — only EIN is stable
    enough to eventually match nepal_employee_master.employee_ledger_code.
    The older internal pay calculation export (HNPL "<Month> Pay Calculation")
    has no EIN column at all, and the final template leaves it blank for some
    people, so the employee name is the identifier for them.
    """
    name = _get_str(row, col_map, "Employee")
    if not name or name.lower().startswith("total"):
        return None
    ein_val = _get_str(row, col_map, "EIN") or name

    gross = _get(row, col_map, "Gross Income")
    if gross == 0:
        return None

    # Some sheets (e.g. GW) carry a post-adjustment final payable figure
    # distinct from "Net Salary" -- prefer it only when that column actually
    # exists on this sheet, not just when its value happens to be non-zero.
    if "Net Payable After tax adjustment" in col_map:
        net_salary = _get(row, col_map, "Net Payable After tax adjustment")
    else:
        net_salary = _get(row, col_map, "Net Salary")

    ssf_contribution = _get(row, col_map, "SSF Contribution")  # employer-side, per file
    ssf_deduction    = _get(row, col_map, "SSF Deduction")     # employee-side, deducted from gross
    forex_income, forex_deduction = _np_sides(row, col_map, "Forex Translation")

    return {
        "employeeId":  ein_val,
        "eid":         _get_str(row, col_map, "EID"),
        "name":        name,
        "costCentre":  _get_str(row, col_map, "Branch"),
        "designation": _get_str(row, col_map, "Designation"),
        "nationality": "Nepali",
        "basicSalary": _get(row, col_map, "Basic Salary"),
        "grossSalary": gross,
        "netSalary":   net_salary,
        # Nepal-specific statutory figures, extracted as-is from the file --
        # not recomputed (see app.services.statutory.np, which currently
        # passes these through unchanged pending confirmation of Nepal's
        # SSF-vs-PF scheme and TDS slabs).
        "ssfContribution": ssf_contribution,
        "ssfDeduction":    ssf_deduction,
        "cit":             _get(row, col_map, "CIT"),
        "sst":             _get(row, col_map, "SST"),
        "tds":             _get(row, col_map, "TDS"),
        "deductionPF":     _get(row, col_map, "Deduction PF"),
        "incomePF":        _get(row, col_map, "Income PF"),
        "totalDeduction":  _get(row, col_map, "Total Deduction"),
        # Split out for the HNPL accrual (APEX Required Accounting Entries
        # HNPL): GW books travel/education allowance on their own lines, the
        # tax adjustment goes to Staff Receivable, the advance to Employee Advance;
        # unpaid leave / absences / salary deduction reduce the salary cost.
        "travelAllowance":    _get(row, col_map, "Travel Allowance"),
        "educationAllowance": _get(row, col_map, "Education Allowance"),
        "taxAdjustment":      _get(row, col_map, *_np_named(col_map, "tax adjustment deduction")),
        # Every advance-deduction column, added up: the Dec 2026 file has both
        # "Advance Pay deduction" and "Salary Advance Deduction".
        "advanceDeduction":   sum(_get(row, col_map, c) for c in _np_advance_columns(col_map)),
        "unpaidLeave":        _get(row, col_map, "Unpaid Leave"),
        "absences":           _get(row, col_map, "Absences"),
        "salaryDeduction":    _get(row, col_map, "Salary Deduction"),
        "forexIncome":        forex_income,
        "forexDeduction":     forex_deduction,
        # Prior-fiscal-year tax settled through this month's pay (final
        # template): a refund is paid out inside Gross Income, arrears are
        # deducted alongside this month's SST/TDS.
        "tdsRefund":          _get(row, col_map, *_np_named(col_map, "tds refund prior fiscal year", "tds refund")),
        "sstArrears":         _get(row, col_map, "SST Arrears Prior Fiscal Year"),
        "tdsArrears":         _get(row, col_map, "TDS Arrears Prior Fiscal Year"),
        # Cost to HNPL = Gross Income: HNPL's Gross Income already includes
        # the employer's SSF contribution (it is an earning column left of
        # Gross Income), so adding it again double-counted it. Matches
        # HexaFlow's CTC for the same run (2026-11-27).
        "ctcHexa":     round(gross, 2),
        "ctcHexaFile": round(gross, 2),
        # Malaysia-specific concepts with no Nepal equivalent yet -- zeroed/
        # blank rather than guessed, since this file carries no billing data.
        "ctcClient":     0,
        "totalBilling":  0,
        "mgmtFee":       0,
        "favouriteBeneficiaryCode": "",
        "clientType":    "",
        "claim": 0, "bonus": 0, "caDedn": 0,
        "epfEmployee": 0, "epfEmployer": 0,
        "eisEmployee": 0, "eisEmployer": 0,
        "socsoEmployee": 0, "socsoEmployer": 0,
        "hrdf": 0, "mtd": 0,
    }


# Per-country CSI row parser, selected by the case's entity → country (see
# app.config.get_entity_country). Fail loud on an unrecognised/unconfigured
# country rather than silently parsing a foreign file against the Malaysian
# schema — a country-CSI mismatch could otherwise produce plausible-looking
# but wrong numbers instead of an obvious error.
CSI_PARSERS: dict = {
    "MY": _parse_employee_my,
    "ID": _parse_employee_id,
    "NP": _parse_employee_np,
}


def _get_csi_parser(country: str):
    parser = CSI_PARSERS.get((country or "MY").upper())
    if parser is None:
        raise NotImplementedError(
            f"No CSI parser configured for country {country!r}. "
            f"Supported: {sorted(CSI_PARSERS)}."
        )
    return parser


# Columns whose absence gets surfaced to the user as "missingColumns" on the
# entity — country-specific since Nepal's file never has Malaysia's literal
# "Employee ID"/"CTC Hexa" column names (and vice versa).
REQUIRED_COLUMNS: dict = {
    "MY": ["Employee ID", "CTC Hexa", "Gross Salary", "Net Salary"],
    "NP": ["Employee", "Gross Income", "Net Salary"],   # EIN: CSI files only
    # ID: checked by _id_columns (two-row header), not by literal name.
}


def _process_sheets(sheets: list[tuple[str, list]], country: str = "MY") -> list[dict]:
    """Build entities list from (sheet_name, rows) pairs."""
    if (country or "").upper() == "ID":
        return _process_sheets_id(sheets)   # two-row header, per-currency sheets
    parse_employee = _get_csi_parser(country)
    entities = []
    for sheet_name, rows in sheets:
        if not rows or len(rows) < 2:
            continue

        # Find header row — first row that contains "Employee ID"
        header_idx = 0
        for i, row in enumerate(rows):
            if row and any(str(c or "").strip() == "Employee ID" for c in row):
                header_idx = i
                break

        col_map = _build_col_map(rows[header_idx])

        # New template format: has an "Entity" column → group rows by entity value.
        # Nepal groups by "Branch": HNPL's final template puts every client and
        # the internal staff on one sheet.
        group_col = "Entity" if "Entity" in col_map else (
            "Branch" if (country or "").upper() == "NP" and "Branch" in col_map else None)
        has_entity_col = group_col is not None
        entity_col_idx = col_map.get(group_col)

        # Old format required cols; new format has different names
        required = REQUIRED_COLUMNS.get((country or "MY").upper(), REQUIRED_COLUMNS["MY"])
        missing_cols = [c for c in required if c not in col_map]

        if has_entity_col:
            # Group employees by the Entity column value
            from collections import defaultdict
            groups: dict[str, list] = defaultdict(list)
            for row in rows[header_idx + 1:]:
                if not row:
                    continue
                emp = parse_employee(row, col_map)
                if emp is None:
                    continue
                entity_val = str(row[entity_col_idx] or "").strip() if entity_col_idx < len(row) else ""
                group_key = _ENTITY_ALIASES.get(entity_val, entity_val) or sheet_name.strip()
                groups[group_key].append(emp)

            for ent_name, emps in groups.items():
                if emps:
                    entities.append({
                        "sheetName":      ent_name,
                        "employees":      emps,
                        "totalCTC":       round(sum(e["ctcHexa"] for e in emps), 2),
                        "missingColumns": missing_cols,
                    })
        else:
            # Old format: one entity per sheet
            employees = []
            for row in rows[header_idx + 1:]:
                if not row:
                    continue
                emp = parse_employee(row, col_map)
                if emp:
                    employees.append(emp)

            if employees:
                entities.append({
                    "sheetName":      sheet_name.strip(),
                    "employees":      employees,
                    "totalCTC":       round(sum(e["ctcHexa"] for e in employees), 2),
                    "missingColumns": missing_cols,
                })

    return entities


NP_INTERNAL_BRANCH = "internal employee"


def np_entities_for_case(entities: list[dict], case_type: str) -> list[dict]:
    """HNPL's final template holds the client consultants and the internal
    staff (Branch "Internal Employee") together, and the same file is uploaded
    twice: as a CSI case (client rows) and a PAYROLL case (internal rows).
    A file with no internal rows is an older single-purpose file — kept whole."""
    def internal(ent):
        return (ent.get("sheetName") or "").strip().lower() == NP_INTERNAL_BRANCH
    if not any(internal(e) for e in entities):
        return entities
    payroll = (case_type or "").upper() == "PAYROLL"
    return [e for e in entities if internal(e) == payroll]


def parse_excel_buffer(data: bytes, country: str = "MY") -> list[dict]:
    # Try openpyxl first (handles .xlsx / .xlsm)
    try:
        wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        sheets = []
        for name in wb.sheetnames:
            ws = wb[name]
            # Read the real extent: some exports (HNPL's final template) store
            # a stale <dimension> that would cut the sheet to its first row.
            ws.reset_dimensions()
            sheets.append((name, list(ws.iter_rows(values_only=True))))
        wb.close()
        return _json_safe(_process_sheets(sheets, country))
    except Exception as e:
        if "zip" not in str(e).lower() and "openpyxl" not in str(e).lower():
            raise  # unexpected error — re-raise

    # Fall back to xlrd for legacy .xls (Excel 97-2003 binary format)
    try:
        wb = xlrd.open_workbook(file_contents=data)
        sheets = [
            (ws.name, [ws.row_values(r) for r in range(ws.nrows)])
            for ws in wb.sheets()
        ]
        return _json_safe(_process_sheets(sheets, country))
    except Exception as e:
        raise ValueError(
            f"Could not read file as .xlsx or .xls: {e}. "
            "Please save as Excel Workbook (.xlsx) and re-upload."
        )


# ─── Payroll parser ───────────────────────────────────────────────────────────
# Handles the HSSB 37-column payroll report format.
# Header row: Employee ID | Employee Name | ... | Net Pay | rEPF | ... | Bank Account Number
# Rows 0–2 are metadata; header is the first row where col 0 == "Employee ID".

_PAYROLL_REQUIRED = ["Employee ID", "Employee Name", "Net Pay"]

_SKIP_PREFIXES = ("total", "recap", "employee statutory", "employer statutory")


def _is_payroll_summary_row(emp_id_str: str) -> bool:
    low = emp_id_str.lower()
    return any(low.startswith(p) for p in _SKIP_PREFIXES)


def parse_payroll_excel_buffer(data: bytes) -> list[dict]:
    """Parse the HSSB payroll report (37-column, multi-row header format)."""
    try:
        wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        all_rows = list(wb.active.iter_rows(values_only=True))
        company_name = ""
        if all_rows and all_rows[0] and all_rows[0][1]:
            company_name = str(all_rows[0][1]).strip()
        wb.close()
    except Exception as e:
        raise ValueError(f"Could not read payroll file: {e}")

    # Locate header row: first row where col 0 == "Employee ID"
    header_idx = None
    for i, row in enumerate(all_rows):
        if row and str(row[0] or "").strip().lower() == "employee id":
            header_idx = i
            break

    if header_idx is None:
        raise ValueError(
            "No 'Employee ID' header found. "
            "Check that row 4 of the payroll file contains the column headers."
        )

    header = all_rows[header_idx]
    col_map: dict[str, int] = {str(c or "").strip(): idx for idx, c in enumerate(header) if c}
    missing_cols = [c for c in _PAYROLL_REQUIRED if c not in col_map]

    def _pv(row: tuple, key: str) -> float:
        idx = col_map.get(key)
        return _to_num(row[idx]) if idx is not None and idx < len(row) else 0.0

    def _sv(row: tuple, key: str) -> str:
        idx = col_map.get(key)
        if idx is None or idx >= len(row):
            return ""
        return str(row[idx] or "").strip()

    employees = []
    for row in all_rows[header_idx + 1:]:
        if not row:
            continue
        raw_id = row[col_map["Employee ID"]] if "Employee ID" in col_map and col_map["Employee ID"] < len(row) else None
        if raw_id is None:
            continue
        emp_id_str = str(raw_id).strip()
        if not emp_id_str or _is_payroll_summary_row(emp_id_str):
            continue

        net_pay = _pv(row, "Net Pay")
        if net_pay == 0:
            continue

        bank_account = _sv(row, "Bank Account Number") or _sv(row, "Bank Account No")
        bank_name    = _sv(row, "Bank Name")
        id_number    = _sv(row, "IC Number") or _sv(row, "Passport Number") or _sv(row, "ID Number")

        gross  = _pv(row, "Gross earnings") or _pv(row, "Gross Salary") or _pv(row, "Gross Pay")
        hrdf   = _pv(row, "HRDF")
        mtd    = _pv(row, "PCB") or _pv(row, "MTD")
        claim  = _pv(row, "Claims Amount") or _pv(row, "Claim")

        # EPF, SOCSO & EIS are computed from the official statutory tables using
        # gross earnings as the contribution wage, rather than trusting whatever
        # the payroll export reports. Category (under/over 60), EPF foreigner
        # status and EIS eligibility are derived from Age and Nationality.
        age         = _pv(row, "Age") or None
        nationality = _sv(row, "Nationality")
        epf_ee,   epf_er   = epf_contribution(gross, age, nationality)
        socso_ee, socso_er = socso_contribution(gross, age)
        eis_ee,   eis_er   = eis_contribution(gross, age, nationality)

        # CTC Hexa = Gross + employer statutory (EPF/EIS/SOCSO) + HRDF + Claims.
        ctc = gross + epf_er + eis_er + socso_er + hrdf + claim

        employees.append({
            "employeeId":    emp_id_str,
            "name":          _sv(row, "Employee Name"),
            "costCentre":    _sv(row, "Department") or _sv(row, "Cost Centre"),
            "grossSalary":   round(gross, 2),
            "netSalary":     round(net_pay, 2),
            "claim":         round(claim, 2),
            "age":           age,
            "nationality":   nationality,
            "epfEmployee":   round(epf_ee, 2),
            "epfEmployer":   round(epf_er, 2),
            "epfBasis":      epf_basis(age, nationality),
            "eisEmployee":   round(eis_ee, 2),
            "eisEmployer":   round(eis_er, 2),
            "socsoEmployee": round(socso_ee, 2),
            "socsoEmployer": round(socso_er, 2),
            "hrdf":          round(hrdf, 2),
            "mtd":           round(mtd, 2),
            "ctcHexa":       round(ctc, 2),
            "bankName":      bank_name,
            "bankAccount":   bank_account,
            "idNumber":      id_number,
        })

    entity_name = company_name or "HSSB Payroll"
    return _json_safe([{
        "sheetName":      entity_name,
        "employees":      employees,
        "totalCTC":       round(sum(e["ctcHexa"] for e in employees), 2),
        "totalNetPay":    round(sum(e["netSalary"] for e in employees), 2),
        "missingColumns": missing_cols,
    }])
