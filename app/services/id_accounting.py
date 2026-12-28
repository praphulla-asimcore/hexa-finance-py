"""PTHIT (PT Hexamatics Info Tech, Indonesia) journals, per finance's FINAL
"APEX Required Accounting Entries_PTHIT_2.xlsx" (2026-12).

Cost accrual: ONE journal per consultant, the consultant as the Zoho contact
and the client as the Customer tag, as HSSB books (25 Dec 2026; finance's
sheet first asked for client-wise journals). Huawei's independent
contractors book to Salary CTC - Huawei IC. Each journal, in IDR:

    DR Salary CTC - <client>          Gross Income + Non-Taxable Addition
                                      + employer BPJS (TK and Kesehatan)
    CR Income Tax Payable - PPH21     PPh 21
    CR Employee Contribution- BPJS TK BPJS TK JHT 2% + JP 1%
    CR Employee Contribution- BPJS    BPJS Kesehatan 1%
    CR Employer Contribution- BPJS TK BPJS JHT+JKK+JKM + JP 2%
    CR Employer Contribution- BPJS    BPJS Kesehatan 4%
    CR Consultant Salary Advance      Advance Deduction
    CR KITAS(DP) Advance              Non-Taxable Deduction (by type when the
                                      HexaFlow feed sends one, mostly to the
                                      client's own cost account: see
                                      ID_NONTAX_DEDUCTION_TYPES)
    CR Accrued Salaries and Wages     Net Transfer

A negative Net Transfer (deductions larger than pay — "adjustable unpaid
leave"; the file shows it, or leaves it at 0) is refundable from the
resource. As in finance's posted journal #2669 (Huawei, Oct 2026):

    DR Other Receivables              the negative net
    CR Salary CTC - <client>          the negative net (its own line)

on top of the lines above. The Salary CTC debit carries the negative net as
well, so the P&L cost is unchanged (debit − the separate credit = the row's
cost). The sheet names the credit "Consultant Salaries", the parent of the
Salary CTC accounts; #2669 books it to the client's own Salary CTC account.

Prior-month set-off (finance, 8 and 11 Dec 2026; journal #2669): EOCs and
leave encashment accrued in an earlier month and paid in this payroll are not
expensed again. Per person, the set-off amounts (HexaFlow
"prior_accrual_setoff") move that part of the cost off Salary CTC
(ID_SETOFF_ACCOUNTS):

    Huawei, Huawei IC   DR Accrued liabilities - Huawei EOC                 EOC set-off
                        DR Accrued liabilities - Huawei Leave Compensation  leave set-off
    Amdocs              DR Accrued liabilities - EOC 2025                   EOC set-off (no leave set-off)
    (the client's Salary CTC debit reduced by the same)

The person's tax, BPJS and net lines are unchanged. A set-off above the
person's cost is allowed: their Salary CTC line goes negative by the
difference. Any other client, or a leave set-off for Amdocs, is refused.

The client's lines are netted per account, so a person with a negative Gross
Income (a recovery) just lowers the client's Salary CTC debit.
"THR (Already paid)" has no account in finance's entries — a row with one is
refused rather than guessed.

Accrual date (finance, 7 Dec 2026): Link Net and Applications (Amdocs) send
their final payroll late, and Huawei ICs are paid at month end, so on a 25th
payout their journals are dated the month's last day; every other client is
dated the 25th. Any other cycle books everything on the month's last day.

Currency (finance, 7 and 11 Dec 2026): people paid in USD (Subex/HSPL today)
are accrued in USD, exactly as the salary advice states it, in their own
journal per client. Each line is the IDR figure ÷ the salary's own rate
(fxRate, feed pay_fx_rate), to the cent; Accrued Salaries carries the exact
USD net, and the Salary CTC line takes the sub-cent rounding so the journal
balances. The journal is posted at the Minister of Finance rate (journal_fx:
feed tax_fx_rate; the pay file's USD sheet is already at it), and so is the
USD payment, which therefore clears Accrued Salaries and Wages to zero.

Not automated (no figures for them in the pay file or the feed): Huawei's
"Accrued Salaries and Wages (Accrued in previous month)" and "Accrued
liabilities - Huawei EOC (Accrued in previous month)" lines, and the HSPL
intercompany entries (cash received from HSPL, HSPL invoices settled).

Revenue (finance's Revenue Accrual Tracker, Dec 2026): only what is not
invoiced in the month is accrued, client-wise:

    DR Accrued Sales | SOFP           the accrued amount
    CR Revenue - <client>             (under Employer of Record Services (EOR))

Huawei: only people leaving in the month (their total_billing; regular
consultants are invoiced in advance through the BRD), on Revenue - Huawei -
Resigned. Huawei IC: ctc_hexa, on Revenue - Huawei IC. Ericsson, and Wipro /
Novartis (Wipro is the client, Novartis its project; Salary CTC and Revenue -
Sky Systems): everyone's total_billing. A person whose revenue is accrued from
billing but who carries none stops the revenue accrual (finance, 25 Dec 2026).
Amdocs, Link Net, Mercans, Subex/HSPL, xFusion, QualityKiosk
and Multiplier are invoiced: no accrual. The uploaded pay file carries billing in
its Total Billing column (from Dec 2026; older files have none). A client on neither list is not
accrued and is named in the result for finance.

Payment: per consultant (contact and Customer tag as the accrual) — DR Accrued Salaries and Wages,
CR Bank_Mandiri_IDR (IDR payees) or Bank_Mandiri_USD (USD payees, in USD at
the MoF rate, which is the rate the accrual was posted at).

Statutory remittance: DR the employee and employer liability accounts of the
scheme, CR Bank_Mandiri_IDR.
"""
import re

ID_ORG_ID = "768662733"
ID_USD_CURRENCY_ID = "3002805000000000097"   # USD in PTHIT's Zoho

# key → Zoho account_id (PTHIT org 768662733), read from the live chart 2026-11-03.
ID_ACCOUNT_IDS: dict = {
    "pph21":            "3002805000000256343",  # Income Tax Payable - PPH21
    "ee_bpjs_tk":       "3002805000002222025",  # Employee Contribution- BPJS TK
    "ee_bpjs":          "3002805000002222019",  # Employee Contribution- BPJS
    "er_bpjs_tk":       "3002805000002222013",  # Employer Contribution- BPJS TK
    "er_bpjs":          "3002805000002222007",  # Employer Contribution- BPJS
    "salary_advance":   "3002805000002290873",  # Consultant Salary Advance
    "kitas_advance":    "3002805000006451331",  # KITAS(DP) Advance (under Consultant Salary Advance)
    "accrued_salaries": "3002805000002222001",  # Accrued Salaries and Wages
    "bank_idr":         "3002805000000196003",  # ACC-1000A Bank_Mandiri_IDR
    "bank_usd":         "3002805000000196009",  # ACC-1000B Bank_Mandiri_USD (USD)
    # Pinned 2026-12-15 from the live chart (search; the list hides sub-accounts).
    "eoc_2025_accrued":    "3002805000008792272",  # Accrued liabilities - EOC 2025 (Amdocs set-off)
    # Pinned 2026-12-18 (search): looking these up by name failed whenever the
    # list endpoint hid them, so nothing posted (finance's PTHIT issue, 17 Dec).
    "other_receivable":    "3002805000000221353",  # ACC-1003 Other Receivables (negative net)
    "huawei_eoc_accrued":  "3002805000008705119",  # Accrued liabilities - Huawei EOC
    "huawei_leave_accrued": "3002805000009134532", # Accrued liabilities - Huawei Leave Compensation
    "accrued_sales":       "3002805000003651287",  # Accrued Sales | SOFP
}

ID_ACCOUNT_NAMES: dict = {
    "pph21": "Income Tax Payable - PPH21",
    "ee_bpjs_tk": "Employee Contribution- BPJS TK", "ee_bpjs": "Employee Contribution- BPJS",
    "er_bpjs_tk": "Employer Contribution- BPJS TK", "er_bpjs": "Employer Contribution- BPJS",
    "salary_advance": "Consultant Salary Advance", "kitas_advance": "KITAS(DP) Advance",
    "accrued_salaries": "Accrued Salaries and Wages",
    "bank_idr": "Bank_Mandiri_IDR", "bank_usd": "Bank_Mandiri_USD",
    "other_receivable": "Other Receivables",
    "huawei_eoc_accrued": "Accrued liabilities - Huawei EOC",
    "huawei_leave_accrued": "Accrued liabilities - Huawei Leave Compensation",
    "eoc_2025_accrued": "Accrued liabilities - EOC 2025",
    "accrued_sales": "Accrued Sales | SOFP",
}

# Per-client cost accounts a Non-Taxable Deduction is credited to, as
# "<kind>:<client key>". Name pattern, then the IDs pinned from the live chart
# (2026-12-15). A client with no pinned ID is looked up by name and refused if
# Zoho has no such account.
ID_CLIENT_ACCOUNT_NAMES: dict = {
    "immigration": "Cost of Immigration - {}",
    "travel":      "Travel & Accommodation Expenses - {}",
    "laptop":      "Laptop Rental - {}",
    "transport":   "Transportation Expenses (Taxi/Grab) - {}",
}
ID_CLIENT_ACCOUNTS: dict = {
    "immigration": {
        "huawei":       ("Cost of Immigration - Huawei",       "3002805000009029074"),
        "xfusion":      ("Cost of Immigration - xFusion",      "3002805000009029078"),
        "qualitykiosk": ("Cost of Immigration - QualityKiosk", "3002805000009029082"),
        "subex":        ("Cost of Immigration - Subex",        "3002805000009029086"),
        "hspl":         ("Cost of Immigration - Subex",        "3002805000009029086"),
        "multiplier":   ("Cost of Immigration - Multiplier",   "3002805000009029090"),
        "amdocs":       ("Cost of Immigration - Amdocs",       "3002805000009029094"),
        "applications": ("Cost of Immigration - Amdocs",       "3002805000009029094"),
        "mercans":      ("Cost of Immigration - Mercans",      "3002805000009038120"),
    },
    "travel": {
        "huawei":       ("Travel & Accommodation Expenses - Huawei", "3002805000002692031"),
        "amdocs":       ("Travel & Accommodation Expenses - Amdocs", "3002805000009556469"),
        "applications": ("Travel & Accommodation Expenses - Amdocs", "3002805000009556469"),
    },
    "laptop": {
        "huawei":       ("Laptop Rental - Huawei",   "3002805000002700442"),
        "link net":     ("Laptop Rental - Link Net", "3002805000009060068"),
    },
    "transport": {
        # Zoho's name has an en dash: "… (Taxi/Grab) – Huawei".
        "huawei":       ("Transportation Expenses (Taxi/Grab) - Huawei", "3002805000010047339"),
    },
}

# Non-Taxable Deduction type (HexaFlow pay_components[].type on
# NONTAX_DEDUCTION) → where it is credited, per finance's answers of 10–12 Dec
# 2026. Types are matched case- and punctuation-blind. The value is a fixed
# account key, a per-client kind (ID_CLIENT_ACCOUNTS: "<kind>:<client>"), or
# "salary_ctc": the person's own Salary CTC debit is lowered by it ("adjust
# the existing Salary cost directly"). A deduction with no type (the pay file
# has none) goes to KITAS(DP) Advance; a type not listed here refuses the run.
ID_NONTAX_DEDUCTION_TYPES: dict = {
    "kitas hanwha claim": "kitas_advance",     # KITAS / Hanwha claim → KITAS(DP) Advance
    "kitas advance": "kitas_advance",
    "kitas": "immigration",                    # → Cost of Immigration - <client>
    "family wp": "immigration",                # family work permit → Cost of Immigration - <client>
    "family work permit": "immigration",
    "bluebird": "transport",                   # → Transportation Expenses (Taxi/Grab) - <client>
    "bluebird car": "transport",
    "bpjs family": "ee_bpjs",                  # BPJS for family members → Employee Contribution- BPJS
    "travel": "travel",                        # → Travel & Accommodation Expenses - <client>
    "garuda": "travel",
    "garuda travel": "travel",
    "laptop rental": "laptop",                 # → Laptop Rental - <client>
    "other receivable": "other_receivable",    # e.g. laptop repair → Other Receivables
    "others receivable": "other_receivable",
    "laptop repair": "other_receivable",
    "salary overpayment": "accrued_salaries",  # last month's overpayment → Accrued Salaries and Wages
    "other": "salary_ctc",                     # e.g. lost card → Salary CTC - <client>
    # 28 Dec 2026: PPh 21 under-deducted in earlier months and recovered from
    # the consultant in this payroll is tax owed to DJP → Income Tax Payable - PPH21.
    "pph21": "pph21",
    "under deducted pph21": "pph21",
    "pph21 under deduction": "pph21",
}


def nontax_deduction_key(dtype: str) -> str | None:
    """Where a Non-Taxable Deduction type is credited (see
    ID_NONTAX_DEDUCTION_TYPES); '' (no type) → KITAS(DP) Advance; None for a
    type finance has not mapped."""
    k = " ".join(re.sub(r"[^a-z0-9]+", " ", (dtype or "").lower()).split())
    if not k:
        return "kitas_advance"
    return ID_NONTAX_DEDUCTION_TYPES.get(k)

# Other names a by-name account may carry in Zoho (singular/plural etc.).
ID_ACCOUNT_ALIASES: dict = {
    "other_receivable": ("Other Receivables", "Other Receivable"),
    "accrued_sales": ("Accrued Sales | SOFP", "Accrued Sales"),
}

# Project (as written in the file) → its "Salary CTC - <x>" expense account
# (all under Consultant Salaries). Subex consultants are HSPL's: Zoho's
# "Salary CTC - HSPL" was renamed from "Salary CTC - Subex" on 2026-10-06.
# "Applications" is finance's name for the Amdocs client.
ID_CLIENT_EXPENSE: dict = {
    "huawei":       ("Salary CTC - Huawei",       "3002805000009029002"),
    "huawei ic":    ("Salary CTC - Huawei IC",    "3002805000009029006"),
    "xfusion":      ("Salary CTC - xFusion",      "3002805000009029010"),
    "ericsson":     ("Salary CTC - Ericsson",     "3002805000009029014"),
    # Wipro is the client, Novartis its project: both are Sky Systems'
    # (finance, 11 and 15 Dec 2026).
    "novartis":     ("Salary CTC - Sky Systems",  "3002805000010053022"),
    "wipro":        ("Salary CTC - Sky Systems",  "3002805000010053022"),
    "sky systems":  ("Salary CTC - Sky Systems",  "3002805000010053022"),
    "qualitykiosk": ("Salary CTC - QualityKiosk", "3002805000009029022"),
    "multiplier":   ("Salary CTC - Multiplier",   "3002805000009029026"),
    "amdocs":       ("Salary CTC - Amdocs",       "3002805000009029030"),
    "applications": ("Salary CTC - Amdocs",       "3002805000009029030"),
    "link net":     ("Salary CTC - Link Net",     "3002805000009029034"),
    "subex":        ("Salary CTC - HSPL",         "3002805000009029038"),
    "hspl":         ("Salary CTC - HSPL",         "3002805000009029038"),
    "mercans":      ("Salary CTC - Mercans",      "3002805000010234002"),   # created 2026-12-08
}

# Revenue (finance's "Revenue Accrual Tracker", 2026 COGS Accrual Working
# Vr.4): only what is not invoiced in the month is accrued. Revenue key →
# (what is accrued, names its "Revenue - <x>" account may carry):
#   leavers  total_billing of people whose end date falls in the month
#            (regular Huawei consultants are invoiced in advance via the BRD)
#   ctc      ctc_hexa, the PO value, no fee (Huawei ICs)
#   billing  everyone's total_billing
# Clients invoiced in the month get no accrual; any other client is reported,
# not guessed.
ID_REVENUE_ACCRUAL_CLIENTS: dict = {
    "huawei":      ("Revenue - Huawei - Resigned",),   # leavers only (finance, 15 Dec 2026)
    "huawei ic":   ("Revenue - Huawei IC",),
    "ericsson":    ("Revenue - Ericsson",),
    # Wipro (client) / Novartis (project): Revenue - Sky Systems from the
    # Sep 2026 payroll on (finance, 15 Dec 2026).
    "novartis":    ("Revenue - Sky Systems",),
    "wipro":       ("Revenue - Sky Systems",),
    "sky systems": ("Revenue - Sky Systems",),
}
ID_REVENUE_BASIS: dict = {"huawei": "leavers", "huawei ic": "ctc"}   # others: "billing"
ID_REVENUE_ACCOUNT_IDS: dict = {                 # pinned from the live chart, 2026-12-15
    "huawei":      "3002805000009592024",      # Revenue - Huawei - Resigned
    "huawei ic":   "3002805000009114312",
    "ericsson":    "3002805000009114318",
    "novartis":    "3002805000009902002",
    "wipro":       "3002805000009902002",
    "sky systems": "3002805000009902002",
}
ID_INVOICED_CLIENTS = frozenset({"xfusion", "subex", "qualitykiosk", "multiplier", "hspl",
                                 "applications", "amdocs", "link net", "mercans"})

# Prior-month set-off (HexaFlow prior_accrual_setoff): the client's expense
# key → (account the EOC set-off debits, account the leave set-off debits, or
# None when finance has no leave set-off for the client).
ID_SETOFF_ACCOUNTS: dict = {
    "expense:huawei":       ("huawei_eoc_accrued", "huawei_leave_accrued"),
    "expense:huawei ic":    ("huawei_eoc_accrued", "huawei_leave_accrued"),
    "expense:amdocs":       ("eoc_2025_accrued", None),
    "expense:applications": ("eoc_2025_accrued", None),
}

# Booked on the month's last day even on a 25th payout (finance, 7 Dec 2026).
ID_MONTH_END_CLIENTS = frozenset({"link net", "amdocs", "applications"})

# Statutory schedule → (employee-side key, employer-side key)
ID_REMITTANCE: dict = {
    "PPH21":    ("pph21", None),
    "BPJS_TK":  ("ee_bpjs_tk", "er_bpjs_tk"),
    "BPJS_KES": ("ee_bpjs", "er_bpjs"),
}


def _r2(x) -> float:
    return round(float(x or 0) + 0.0, 2)


def _norm(name: str) -> str:
    s = (name or "").lower().replace("&", " and ")
    return " ".join(re.sub(r"[^a-z0-9]+", " ", s).split())


def client_key(client: str) -> str:
    k = _norm(client)
    return {"quality kiosk": "qualitykiosk", "linknet": "link net", "x fusion": "xfusion",
            "subex bss": "subex", "sky system": "sky systems", "skysystems": "sky systems"}.get(k, k)


def revenue_key(client: str, is_ic: bool = False) -> str:
    """Revenue groups by client: Huawei ICs on their own (Revenue - Huawei
    IC); Amdocs is finance's "Applications"."""
    k = client_key(client)
    if is_ic and k == "huawei":
        return "huawei ic"
    return "applications" if k == "amdocs" else k


def _pinned_id(key: str) -> str:
    """The pinned Zoho account ID for a key, or '' when it is looked up by name."""
    kind, _, ck = key.partition(":")
    if kind in ("expense", "recovery"):
        return ID_CLIENT_EXPENSE.get(ck, ("", ""))[1]
    if kind == "revenue":
        return ID_REVENUE_ACCOUNT_IDS.get(ck, "")
    if kind in ID_CLIENT_ACCOUNTS:
        return ID_CLIENT_ACCOUNTS[kind].get(ck, ("", ""))[1]
    return ID_ACCOUNT_IDS.get(key, "")


def is_pinned(key: str) -> bool:
    return bool(_pinned_id(key))


def account_label(key: str) -> str:
    """The account's name, for journal line descriptions and messages."""
    kind, _, ck = key.partition(":")
    if kind in ("expense", "recovery"):
        return ID_CLIENT_EXPENSE.get(ck, (f"Salary CTC - {ck}",))[0]
    if kind == "revenue":
        return ID_REVENUE_ACCRUAL_CLIENTS.get(ck, (f"Revenue - {ck}",))[0]
    if kind in ID_CLIENT_ACCOUNTS:
        return ID_CLIENT_ACCOUNTS[kind].get(ck, (ID_CLIENT_ACCOUNT_NAMES[kind].format(ck),))[0]
    return ID_ACCOUNT_NAMES.get(key, key)


def expense_key(emp: dict) -> str:
    """'expense:<client>' — Huawei ICs book to Salary CTC - Huawei IC."""
    ck = client_key(emp.get("costCentre") or "")
    if emp.get("isIC") and ck == "huawei":
        ck = "huawei ic"
    return f"expense:{ck}"


def resolve_id_accounts(accounts: list, keys) -> tuple[dict, list]:
    """{key: account_id} for fixed keys, 'expense:<client>' and
    'revenue:<client>' keys. Unpinned keys are looked up by name in the live
    chart (accounts = zoho.fetch_accounts rows): a client not in
    ID_CLIENT_EXPENSE as 'Salary CTC - <Client>', revenue as 'Revenue -
    <Client>'. Every key with no unique match is a problem, so nothing is
    posted on a guess."""
    ids, problems = {}, []
    keys = set(keys)
    # "recovery:<client>" is the client's Salary CTC account, on its own line.
    recover = {k for k in keys if k.startswith("recovery:")}
    keys = (keys - recover) | {"expense:" + k.split(":", 1)[1] for k in recover}
    for key in sorted(keys):
        if _pinned_id(key):
            ids[key] = _pinned_id(key)
            continue
        kind, _, ck = key.partition(":")
        if kind == "expense":
            wants = (f"Salary CTC - {ck}",)
        elif kind == "revenue":
            wants = ID_REVENUE_ACCRUAL_CLIENTS.get(ck, (f"Revenue - {ck}",))
        elif kind in ID_CLIENT_ACCOUNT_NAMES:
            wants = (ID_CLIENT_ACCOUNT_NAMES[kind].format(ck),)
        else:
            wants = ID_ACCOUNT_ALIASES.get(key, (ID_ACCOUNT_NAMES[key],))
        # Names are tried in order: the first that matches decides, so an
        # alternative spelling is used only when the preferred one is absent.
        hits = []
        for w in wants:
            hits = [a for a in accounts if _norm(a.get("name", "")) == _norm(w)]
            if hits:
                break
        if len(hits) == 1:
            ids[key] = hits[0]["id"]
        else:
            problems.append(f"{'more than one' if hits else 'no'} Zoho account named "
                            + " or ".join(f"'{w}'" for w in wants))
    for k in recover:
        ek = "expense:" + k.split(":", 1)[1]
        if ek in ids:
            ids[k] = ids[ek]
    return ids, problems


def _nontax_account(kind: str, emp: dict) -> str:
    """A deduction's ID_NONTAX_DEDUCTION_TYPES value → the account key for this
    person: per-client kinds take the client (Huawei ICs: Huawei's account);
    "salary_ctc" is the person's own Salary CTC."""
    if kind == "salary_ctc":
        return expense_key(emp)
    if kind in ID_CLIENT_ACCOUNTS:
        return f"{kind}:{client_key(emp.get('costCentre') or '')}"
    return kind


def _nontax_credits(emp: dict, total: float) -> list:
    """The Non-Taxable Deduction, split by type when the feed sent types
    (emp["nonTaxableDeductions"] = {ID_NONTAX_DEDUCTION_TYPES value: amount});
    else all to KITAS(DP) Advance."""
    split = {k: _r2(v) for k, v in (emp.get("nonTaxableDeductions") or {}).items() if _r2(v)}
    if not split or abs(_r2(sum(split.values())) - total) > 0.005:
        return [("kitas_advance", total, "Non-Taxable Deduction")]
    out = []
    for kind, a in sorted(split.items()):
        key = _nontax_account(kind, emp)
        out.append((key, a, f"Non-Taxable Deduction ({account_label(key)})"))
    return out


# "Monthly Tax & BPJS will be borne by company" — not "Tax … by employee but BPJS borne by company".
_TAX_BORNE_BY_COMPANY = re.compile(r"\btax\b(?:\s*(?:&|and)\s*bpjs)?\s+(?:will\s+)?(?:be\s+)?borne\s+by\s+(?:the\s+)?company", re.I)


def id_person_lines(emp: dict) -> tuple[list, float, str | None]:
    """Signed lines for one person: [(account key, amount, label)], debit > 0,
    credit < 0. Returns (lines, negative net refundable from the person, problem)."""
    name = emp.get("name") or emp.get("employeeId") or "?"
    g = lambda k: _r2(emp.get(k))
    if emp.get("nonTaxableDeductionProblem"):
        return [], 0.0, f"{name}: {emp['nonTaxableDeductionProblem']}"
    if g("thrPaid"):
        return [], 0.0, (f"{name}: THR (Already paid) {g('thrPaid'):,.2f} — no account for it "
                         "in the PTHIT accounting entries")
    credits = [("pph21", g("pph21"), "PPh 21"),
               ("ee_bpjs_tk", g("bpjsTkEmployee"), "Employee BPJS TK"),
               ("ee_bpjs", g("bpjsKesEmployee"), "Employee BPJS Kesehatan"),
               ("er_bpjs_tk", g("bpjsTkEmployer"), "Employer BPJS TK"),
               ("er_bpjs", g("bpjsKesEmployer"), "Employer BPJS Kesehatan"),
               ("salary_advance", g("advanceDeduction"), "Advance Deduction"),
               *_nontax_credits(emp, g("nonTaxableDeduction"))]
    # A negative PPh 21 is allowed: the December (or leaving-month) annual
    # calculation refunds tax withheld at TER rates Jan-Nov above the year's
    # Article 17 tax (PMK 168/2023). It is booked as a debit to PPh 21 payable,
    # which lowers the month's PPh 21 remittance, and paid in the Net Transfer.
    if any(a < 0 for k, a, _l in credits if k != "pph21") or g("nonTaxableAddition") < 0:
        return [], 0.0, f"{name}: negative BPJS or deduction in the pay row — check the file"
    cost = _r2(g("grossSalary") + g("nonTaxableAddition") + g("bpjsTkEmployer") + g("bpjsKesEmployer"))
    net = g("netSalary")
    worked = _r2(g("grossSalary") - g("pph21") - g("bpjsTkEmployee") - g("bpjsKesEmployee")
                 + g("nonTaxableAddition") - g("nonTaxableDeduction") - g("advanceDeduction") - g("thrPaid"))
    carried = 0.0
    if net < 0:                        # negative net left in the file
        carried, net = -net, 0.0
    elif net == 0 and worked < 0:      # negative net set to 0 in the file
        carried = -worked
    diff = _r2(worked + carried - net)
    # USD rows: net is the cent-rounded USD amount converted, so up to half a
    # US cent at the MoF rate of rounding sits between it and the parts.
    tolerance = max(0.05, 0.006 * float(emp.get("fxRate") or 1))
    # Praphulla, 28 Dec 2026: PPh 21 under-deducted earlier, for a consultant
    # whose tax is borne by the company, is not taken from their pay (the Net
    # Transfer leaves it in): PTHIT bears it — DR Salary CTC / CR Income Tax
    # Payable - PPH21. Only when the row says so and the net shows exactly that.
    borne = _r2((emp.get("nonTaxableDeductions") or {}).get("pph21"))
    if (abs(diff) > tolerance and borne > 0 and abs(diff + borne) <= tolerance
            and _TAX_BORNE_BY_COMPANY.search(str(emp.get("remarks") or ""))):
        diff = _r2(diff + borne)
        cost = _r2(cost + borne)
    if abs(diff) > tolerance:
        return [], 0.0, f"{name}: Net Transfer differs from the row's own figures by {diff:,.2f}"
    cost = _r2(cost - diff)            # sub-rupiah rounding between the file's figures
    ek = expense_key(emp)
    carried = _r2(carried)
    so = emp.get("priorAccrualSetoff") or {}
    eoc_so, leave_so = _r2(so.get("eoc")), _r2(so.get("leaveEncashment"))
    eoc_acct = leave_acct = None
    if eoc_so or leave_so:
        if eoc_so < 0 or leave_so < 0:
            return [], 0.0, f"{name}: negative prior-month set-off — check the set-off amounts"
        if ek not in ID_SETOFF_ACCOUNTS:
            return [], 0.0, (f"{name}: prior-month EOC / leave set-off sent for {emp.get('costCentre') or '?'} — "
                             "finance's set-off accounts are Huawei's and Amdocs' only")
        eoc_acct, leave_acct = ID_SETOFF_ACCOUNTS[ek]
        if leave_so and not leave_acct:
            return [], 0.0, (f"{name}: prior-month leave set-off sent for {emp.get('costCentre') or '?'} — "
                             "finance sets off only the EOC for this client")
    # A set-off above the cost is allowed (finance, 11 Dec 2026): the Salary
    # CTC line goes negative by the difference; tax, BPJS and net are unchanged.
    lines = [(ek, _r2(cost + carried - eoc_so - leave_so), "Salary CTC")]
    if eoc_so:
        lines.append((eoc_acct, eoc_so, "EOC accrued in a prior month, set off"))
    if leave_so:
        lines.append((leave_acct, leave_so, "Leave encashment accrued in a prior month, set off"))
    lines += [(k, -a, l) for k, a, l in credits if a]
    if carried:
        # Journal #2669: DR Other Receivables / CR Salary CTC - <client> — the
        # negative net (adjustable unpaid leave) is refundable from the resource.
        lines += [("other_receivable", carried, "Negative net, refundable from the resource"),
                  ("recovery:" + ek.split(":", 1)[1], -carried, "Negative net, refundable from the resource")]
    if net:
        lines.append(("accrued_salaries", -net, "Net Transfer"))
    return lines, carried, None


def net_lines(signed: list) -> list:
    """Sum signed lines per account → [(key, 'debit'|'credit', amount)], with
    the expense line absorbing any rounding so the journal balances."""
    tot: dict = {}
    for k, a, _l in signed:
        tot[k] = tot.get(k, 0.0) + a
    tot = {k: _r2(v) for k, v in tot.items() if _r2(v)}
    diff = _r2(sum(tot.values()))
    if diff:
        ek = next((k for k in tot if k.startswith("expense:")), None)
        if ek is None or abs(diff) > 1:
            raise ValueError(f"journal does not balance ({diff:,.2f})")
        tot[ek] = _r2(tot[ek] - diff)
    order = sorted(tot, key=lambda k: (not k.startswith("expense:"), tot[k] < 0, k))
    return [(k, "debit" if tot[k] > 0 else "credit", abs(tot[k])) for k in order if tot[k]]


def month_end_accrual(client: str, is_ic: bool = False) -> bool:
    """True when the client's accrual is dated the month's last day even on a
    25th payout: Link Net, Applications (Amdocs) and the Huawei ICs."""
    return is_ic or client_key(client) in ID_MONTH_END_CLIENTS


def journal_fx(emp: dict) -> float:
    """The exchange rate a USD person's journals are posted at: the Minister
    of Finance rate (feed tax_fx_rate; finance, Dec 2026). The pay file's USD
    sheet is already at the MoF rate, so its fxRate serves for both."""
    return float(emp.get("journalFxRate") or emp.get("fxRate") or 0)


def _usd_lines(signed: list, emp: dict) -> list:
    """One person's IDR lines → USD at the salary's own rate (fxRate), to the
    cent, so the USD figures are exactly the salary advice's. The net
    (Accrued Salaries) is the exact USD the bank pays."""
    fx = float(emp.get("fxRate") or 0)
    out = []
    for k, a, label in signed:
        if k == "accrued_salaries" and label == "Net Transfer":
            out.append((k, -_r2(emp.get("payNet")), label))
        else:
            out.append((k, _r2(a / fx), label))
    diff = _r2(sum(a for _k, a, _l in out))
    if diff:   # cent rounding: the Salary CTC line absorbs it
        i = next(i for i, (k, _a, _l) in enumerate(out) if k.startswith("expense:"))
        k, a, label = out[i]
        out[i] = (k, _r2(a - diff), label)
    return out


def id_accrual_journals(people: list, held: list | None = None) -> tuple[list, list]:
    """people → ([{"client", "person", "currency", "fx", "monthEnd",
    "lines": [(key, dc, amt)], "carried"}], problems). One journal per
    consultant (and pay currency). USD journals carry USD amounts.

    held: when a list is given, a consultant with a problem is added to it
    as {"person", "reason"} instead of to problems, so the others' journals
    can post while they wait (partial posting, 26 Dec 2026)."""
    groups: dict = {}
    problems = []

    def hold(emp, reason):
        if held is None:
            problems.append(reason)
        else:
            held.append({"person": emp, "reason": reason})

    for emp in people:
        lines, carried, problem = id_person_lines(emp)
        if problem:
            hold(emp, problem)
            continue
        client = (emp.get("costCentre") or "").strip()
        if not client:
            hold(emp, f"{emp.get('name') or '?'}: no Project (client) on the row")
            continue
        ccy = (emp.get("payCurrency") or "IDR").upper()
        fx = 1.0
        if ccy == "USD":
            fx = journal_fx(emp)
            if fx <= 0 or float(emp.get("fxRate") or 0) <= 0:
                hold(emp, f"{emp.get('name') or '?'}: paid in USD but no MoF rate on the row")
                continue
            lines, carried = _usd_lines(lines, emp), _r2(carried / float(emp["fxRate"]))
        elif ccy != "IDR":
            hold(emp, f"{emp.get('name') or '?'}: pay currency {ccy} — PTHIT pays in IDR or USD only")
            continue
        ic = expense_key(emp) == "expense:huawei ic"
        # One journal per consultant, tagged with them as the contact, like
        # HSSB (25 Dec 2026; replaces finance's earlier client-wise journals).
        gk = (emp.get("employeeId") or "", emp.get("name") or "", client_key(client), ccy, fx)
        g = groups.setdefault(gk, {"client": client, "person": emp, "currency": ccy, "fx": fx,
                                   "monthEnd": month_end_accrual(client, ic),
                                   "signed": [], "carried": 0.0, "count": 0})
        g["signed"] += lines
        g["carried"] = _r2(g["carried"] + carried)
        g["count"] += 1
    journals = []
    for g in groups.values():
        try:
            journals.append({"client": g["client"], "person": g["person"], "count": g["count"],
                             "currency": g["currency"], "fx": g["fx"], "monthEnd": g["monthEnd"],
                             "carried": g["carried"], "lines": net_lines(g["signed"])})
        except ValueError as e:
            hold(g["person"], f"{g['person'].get('name') or g['client']} ({g['currency']}): {e}")
    return journals, problems


def _year_month(v) -> str | None:
    """'YYYY-MM' of a date, datetime or 'YYYY-MM-DD…' string; None when blank.
    Anything else raises, so a date that cannot be read is never guessed."""
    if v in (None, ""):
        return None
    if str(v).strip().upper() in ("PKWTT", "PERMANENT", "-"):
        return None                    # permanent contract (PKWTT): no end date
    if hasattr(v, "year") and hasattr(v, "month"):
        return f"{v.year:04d}-{v.month:02d}"
    m = re.match(r"^(\d{4})-(\d{2})-\d{2}", str(v).strip())
    if not m:
        raise ValueError(f"date {v!r} is not YYYY-MM-DD")
    return f"{m.group(1)}-{m.group(2)}"


def leaving_month(emp: dict) -> str | None:
    """'YYYY-MM' the person leaves: the resignation date if any, else the
    contract end date (HexaFlow end_date arrives as endDate)."""
    return _year_month(emp.get("resignDate")) or _year_month(emp.get("endDate"))


def id_revenue_journals(people: list, period_month: str,
                        missing_out: list | None = None) -> tuple[list, dict, float]:
    """people → ([{"client", "label", "key", "amount", "count", "monthEnd"}]
    for the revenue-accrual clients, {client: billing} for clients on neither
    list, total billing seen). period_month is the case's 'YYYY-MM'.

    Per finance's Revenue Accrual Tracker (ID_REVENUE_ACCRUAL_CLIENTS):
    Huawei accrues only the people leaving in the month, at their
    totalBilling; Huawei ICs their ctcHexa (PO value); Ericsson and Novartis
    (Sky Systems) everyone's totalBilling. Billing is the feed's totalBilling
    (IDR, before VAT); a run with none (a pay file) accrues nothing.
    Invoiced clients are left out on purpose.

    Someone who must carry billing and has none (or an end date that can't
    be read) raises — unless missing_out is a list: then they are added to
    it as {"person", "reason"} and left out, so the others can post (partial
    posting, 26 Dec 2026). Each journal lists its people as
    "items": [(person, amount)]."""
    groups: dict = {}
    other: dict = {}
    seen = 0.0
    missing = []
    for emp in people:
        billing = _r2(emp.get("totalBilling"))
        seen = _r2(seen + max(billing, 0.0))
        client = (emp.get("costCentre") or "").strip()
        is_ic = bool(emp.get("isIC"))
        rk = revenue_key(client, is_ic)
        if rk in ID_INVOICED_CLIENTS:
            continue
        basis = ID_REVENUE_BASIS.get(rk, "billing")
        if basis == "ctc":
            amount = _r2(emp.get("ctcHexa"))
        elif basis == "leavers":
            try:
                leaving = leaving_month(emp)
            except ValueError as e:
                if missing_out is None:
                    raise ValueError(f"{emp.get('name') or '?'}: end date — {e}") from None
                missing_out.append({"person": emp, "reason": f"end date — {e}"})
                continue
            amount = billing if leaving == period_month else 0.0
        else:
            amount = billing
        # Finance (25 Dec 2026): a person whose revenue is accrued from their
        # billing must carry it — revenue is never skipped for want of it.
        if amount <= 0 and billing <= 0 and rk in ID_REVENUE_ACCRUAL_CLIENTS and basis != "ctc" \
                and (basis != "leavers" or leaving == period_month):
            missing.append(f"{emp.get('name') or '?'} ({client})")
            if missing_out is not None:
                missing_out.append({"person": emp, "reason": "no Total Billing"})
            continue
        if amount <= 0:
            continue
        if rk not in ID_REVENUE_ACCRUAL_CLIENTS:
            other[client or "?"] = _r2(other.get(client or "?", 0) + amount)
            continue
        label = f"{client} IC" if rk == "huawei ic" else client
        g = groups.setdefault(rk, {"client": client, "label": label, "key": f"revenue:{rk}",
                                   "amount": 0.0, "count": 0, "monthEnd": month_end_accrual(client, is_ic),
                                   "items": []})
        g["amount"] = _r2(g["amount"] + amount)
        g["count"] += 1
        g["items"].append((emp, amount))
    if missing and missing_out is None:
        raise ValueError("no Total Billing for " + ", ".join(missing) + " — their revenue is accrued from "
                         "billing (finance's Revenue Accrual Tracker); add it to the pay file and upload again")
    return [g for _k, g in sorted(groups.items())], other, seen


def billing_required(emp: dict) -> bool:
    """True when the person's revenue is accrued from their billing whatever
    the month (Ericsson, Wipro / Novartis / Sky Systems). Huawei needs it
    only from people leaving in the month, which Step 2 can't tell."""
    rk = revenue_key((emp.get("costCentre") or "").strip(), bool(emp.get("isIC")))
    return rk in ID_REVENUE_ACCRUAL_CLIENTS and ID_REVENUE_BASIS.get(rk, "billing") == "billing"
