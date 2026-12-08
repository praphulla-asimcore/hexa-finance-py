"""PTHIT (PT Hexamatics Info Tech, Indonesia) journals, per finance's FINAL
"APEX Required Accounting Entries_PTHIT_2.xlsx" (2026-12).

Cost accrual: ONE journal per client ("client wise"), except Huawei's
independent contractors, who get one journal each on Salary CTC - Huawei IC.
Each person contributes, in IDR:

    DR Salary CTC - <client>          Gross Income + Non-Taxable Addition
                                      + employer BPJS (TK and Kesehatan)
    CR Income Tax Payable - PPH21     PPh 21
    CR Employee Contribution- BPJS TK BPJS TK JHT 2% + JP 1%
    CR Employee Contribution- BPJS    BPJS Kesehatan 1%
    CR Employer Contribution- BPJS TK BPJS JHT+JKK+JKM + JP 2%
    CR Employer Contribution- BPJS    BPJS Kesehatan 4%
    CR Consultant Salary Advance      Advance Deduction
    CR KITAS(DP) Advance              Non-Taxable Deduction (by type when the
                                      HexaFlow feed sends one: see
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

Prior-month set-off (finance, 8 Dec 2026; journal #2669): Huawei EOCs and
leave encashment accrued in an earlier month (revenue accrued then) and paid
in this payroll are not expensed again. Per person, the set-off amounts
(HexaFlow "prior_accrual_setoff") move that part of the cost off Salary CTC:

    DR Accrued liabilities - Huawei EOC                 EOC set-off
    DR Accrued liabilities - Huawei Leave Compensation  leave set-off
    (Salary CTC - Huawei debit reduced by the same)

The person's tax, BPJS and net lines are unchanged. Set-offs are Huawei
only, and may not exceed the person's cost; anything else is refused.

The client's lines are netted per account, so a person with a negative Gross
Income (a recovery) just lowers the client's Salary CTC debit.
"THR (Already paid)" has no account in finance's entries — a row with one is
refused rather than guessed.

Accrual date (finance, 7 Dec 2026): Link Net and Applications (Amdocs) send
their final payroll late, and Huawei ICs are paid at month end, so on a 25th
payout their journals are dated the month's last day; every other client is
dated the 25th. Any other cycle books everything on the month's last day.

Currency (finance, 7 Dec 2026): people paid in USD (Subex/HSPL today) are
accrued in USD, exactly as the payroll states it, at the payroll's MoF (KMK)
rate, in their own journal per client — so the USD payment at the same rate
clears Accrued Salaries and Wages to zero. Each line is the IDR figure ÷ the
rate, to the cent; Accrued Salaries carries the exact USD net, and the Salary
CTC line takes the sub-cent rounding so the journal balances.

Not automated (no figures for them in the pay file or the feed): Huawei's
"Accrued Salaries and Wages (Accrued in previous month)" and "Accrued
liabilities - Huawei EOC (Accrued in previous month)" lines, and the HSPL
intercompany entries (cash received from HSPL, HSPL invoices settled).

Revenue: invoice-raised clients (xFusion, Subex-BSS, QualityKiosk,
Multiplier, HSPL) get no accrual — the invoice is raised before month end.
Huawei, Applications (Amdocs), Wipro and Ericsson are accrued client-wise:

    DR Accrued Sales | SOFP           client's billing
    CR Revenue - <client>             (under Employer of Record Services (EOR))

from the consultants' billing (HexaFlow feed "total_billing"). The uploaded
pay file has no billing, so a pay-file case accrues no revenue. A client on
neither list is not accrued and is named in the result for finance.

Payment: per client and pay currency — DR Accrued Salaries and Wages,
CR Bank_Mandiri_IDR (IDR payees) or Bank_Mandiri_USD (USD payees, in USD at
the file's MoF rate, which is the rate the accrual used).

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
    # Not pinned yet: looked up by name (ID_ACCOUNT_NAMES) in the live chart.
    "other_receivable":    "",                  # Other Receivables (negative net)
    "huawei_eoc_accrued":  "",                  # Accrued liabilities - Huawei EOC
    "huawei_leave_accrued": "",                 # Accrued liabilities - Huawei Leave Compensation
    "accrued_sales":       "",                  # Accrued Sales | SOFP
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
    "accrued_sales": "Accrued Sales | SOFP",
    "nontax_immigration": "Cost of Immigration",
    "nontax_project": "Project Expenditure",
    "nontax_travel": "Travel Expenses- Consultants",
    "nontax_other": "Consultant Salaries",
}

# Non-Taxable Deduction type (HexaFlow pay_components[].type on
# NONTAX_DEDUCTION) → the account it is credited to, per finance's list
# (Dec 2026). Types are matched case- and punctuation-blind. A deduction with
# no type (the pay file has none) goes to KITAS(DP) Advance, as in finance's
# final accrual sheet; a type not listed here refuses the run.
ID_NONTAX_DEDUCTION_TYPES: dict = {
    "kitas hanwha claim": "kitas_advance",     # KITAS / Hanwha claim → KITAS(DP) Advance
    "kitas advance": "kitas_advance",
    "kitas": "nontax_immigration",             # KITAS as a P&L item → Cost of Immigration
    "bluebird": "nontax_project",              # Bluebird car → Project Expenditure
    "bluebird car": "nontax_project",
    "bpjs family": "ee_bpjs",                  # BPJS for family members → Employee Contribution- BPJS
    "travel": "nontax_travel",                 # Garuda flights / travel → Travel Expenses- Consultants
    "garuda": "nontax_travel",
    "garuda travel": "nontax_travel",
    "other": "nontax_other",                   # anything else → Consultant Salaries
}


def nontax_deduction_key(dtype: str) -> str | None:
    """Account key for a Non-Taxable Deduction type; '' (no type) → KITAS(DP)
    Advance; None for a type finance has not mapped."""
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
    "novartis":     ("Salary CTC - Novartis",     "3002805000009029018"),
    "qualitykiosk": ("Salary CTC - QualityKiosk", "3002805000009029022"),
    "multiplier":   ("Salary CTC - Multiplier",   "3002805000009029026"),
    "amdocs":       ("Salary CTC - Amdocs",       "3002805000009029030"),
    "applications": ("Salary CTC - Amdocs",       "3002805000009029030"),
    "link net":     ("Salary CTC - Link Net",     "3002805000009029034"),
    "subex":        ("Salary CTC - HSPL",         "3002805000009029038"),
    "hspl":         ("Salary CTC - HSPL",         "3002805000009029038"),
}

# Revenue (finance's PTHIT entries, item 1). Client key → names its
# "Revenue - <x>" account may carry. Clients invoiced before month end get no
# accrual; any other client is reported, not guessed.
ID_REVENUE_ACCRUAL_CLIENTS: dict = {
    "huawei":       ("Revenue - Huawei",),
    "applications": ("Revenue - Applications", "Revenue - Amdocs"),
    "amdocs":       ("Revenue - Applications", "Revenue - Amdocs"),
    "wipro":        ("Revenue - Wipro",),
    "ericsson":     ("Revenue - Ericsson",),
}
ID_INVOICED_CLIENTS = frozenset({"xfusion", "subex", "qualitykiosk", "multiplier", "hspl"})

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


def revenue_key(client: str) -> str:
    """Revenue groups by client: Huawei ICs bill under Huawei; Amdocs is
    finance's "Applications"."""
    k = client_key(client)
    return "applications" if k == "amdocs" else k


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
        if key.startswith("expense:"):
            ck = key.split(":", 1)[1]
            if ck in ID_CLIENT_EXPENSE:
                ids[key] = ID_CLIENT_EXPENSE[ck][1]
                continue
            wants = (f"Salary CTC - {ck}",)
        elif key.startswith("revenue:"):
            ck = key.split(":", 1)[1]
            wants = ID_REVENUE_ACCRUAL_CLIENTS.get(ck, (f"Revenue - {ck}",))
        elif ID_ACCOUNT_IDS.get(key):
            ids[key] = ID_ACCOUNT_IDS[key]
            continue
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


def _nontax_credits(emp: dict, total: float) -> list:
    """The Non-Taxable Deduction, split by type when the feed sent types
    (emp["nonTaxableDeductions"] = {account key: amount}); else all to
    KITAS(DP) Advance."""
    split = {k: _r2(v) for k, v in (emp.get("nonTaxableDeductions") or {}).items() if _r2(v)}
    if not split or abs(_r2(sum(split.values())) - total) > 0.005:
        return [("kitas_advance", total, "Non-Taxable Deduction")]
    return [(k, a, f"Non-Taxable Deduction ({ID_ACCOUNT_NAMES.get(k, k)})") for k, a in sorted(split.items())]


def id_person_lines(emp: dict) -> tuple[list, float, str | None]:
    """Signed lines for one person: [(account key, amount, label)], debit > 0,
    credit < 0. Returns (lines, negative net refundable from the person, problem)."""
    name = emp.get("name") or emp.get("employeeId") or "?"
    g = lambda k: _r2(emp.get(k))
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
    if any(a < 0 for _k, a, _l in credits) or g("nonTaxableAddition") < 0:
        return [], 0.0, f"{name}: negative tax, BPJS or deduction in the pay row — check the file"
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
    if abs(diff) > tolerance:
        return [], 0.0, f"{name}: Net Transfer differs from the row's own figures by {diff:,.2f}"
    cost = _r2(cost - diff)            # sub-rupiah rounding between the file's figures
    ek = expense_key(emp)
    carried = _r2(carried)
    so = emp.get("priorAccrualSetoff") or {}
    eoc_so, leave_so = _r2(so.get("eoc")), _r2(so.get("leaveEncashment"))
    if eoc_so or leave_so:
        if eoc_so < 0 or leave_so < 0:
            return [], 0.0, f"{name}: negative prior-month set-off — check the set-off amounts"
        if ek not in ("expense:huawei", "expense:huawei ic"):
            return [], 0.0, (f"{name}: prior-month EOC / leave set-off sent for {emp.get('costCentre') or '?'} — "
                             "finance's set-off accounts are Huawei's only")
        if _r2(eoc_so + leave_so) > cost:
            return [], 0.0, (f"{name}: set-off {eoc_so + leave_so:,.2f} is more than the cost {cost:,.2f} "
                             "in this payroll — check the set-off amounts")
    lines = [(ek, _r2(cost + carried - eoc_so - leave_so), "Salary CTC")]
    if eoc_so:
        lines.append(("huawei_eoc_accrued", eoc_so, "EOC accrued in a prior month, set off"))
    if leave_so:
        lines.append(("huawei_leave_accrued", leave_so, "Leave encashment accrued in a prior month, set off"))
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


def _usd_lines(signed: list, emp: dict) -> list:
    """One person's IDR lines → USD at the row's rate, to the cent. The net
    (Accrued Salaries) is the exact USD the bank pays."""
    fx = float(emp.get("fxRate") or 0)
    out = []
    for k, a, label in signed:
        if k == "accrued_salaries":
            out.append((k, -_r2(emp.get("payNet")), label))
        else:
            out.append((k, _r2(a / fx), label))
    diff = _r2(sum(a for _k, a, _l in out))
    if diff:   # cent rounding: the Salary CTC line absorbs it
        i = next(i for i, (k, _a, _l) in enumerate(out) if k.startswith("expense:"))
        k, a, label = out[i]
        out[i] = (k, _r2(a - diff), label)
    return out


def id_accrual_journals(people: list) -> tuple[list, list]:
    """people → ([{"client", "person" (IC only), "currency", "fx", "monthEnd",
    "lines": [(key, dc, amt)], "carried"}], problems). One journal per client
    and pay currency; Huawei ICs one each. USD journals carry USD amounts."""
    groups: dict = {}
    problems = []
    for emp in people:
        lines, carried, problem = id_person_lines(emp)
        if problem:
            problems.append(problem)
            continue
        client = (emp.get("costCentre") or "").strip()
        if not client:
            problems.append(f"{emp.get('name') or '?'}: no Project (client) on the row")
            continue
        ccy = (emp.get("payCurrency") or "IDR").upper()
        fx = 1.0
        if ccy == "USD":
            fx = float(emp.get("fxRate") or 0)
            if fx <= 0:
                problems.append(f"{emp.get('name') or '?'}: paid in USD but no MoF rate on the row")
                continue
            lines, carried = _usd_lines(lines, emp), _r2(carried / fx)
        elif ccy != "IDR":
            problems.append(f"{emp.get('name') or '?'}: pay currency {ccy} — PTHIT pays in IDR or USD only")
            continue
        ic = expense_key(emp) == "expense:huawei ic"
        who = ("ic", emp.get("employeeId") or emp.get("name")) if ic else ("client", client_key(client))
        gk = (*who, ccy, fx)
        g = groups.setdefault(gk, {"client": client, "person": emp if ic else None, "currency": ccy, "fx": fx,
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
            problems.append(f"{g['client']} ({g['currency']}): {e}")
    return journals, problems


def id_revenue_journals(people: list) -> tuple[list, dict, float]:
    """people → ([{"client", "key", "amount", "count"}] for the revenue-accrual
    clients, {client: billing} for clients on neither list, total billing seen).
    Billing is the feed's totalBilling (IDR, before VAT); rows without it add
    nothing. Invoice-raised clients are left out on purpose."""
    groups: dict = {}
    other: dict = {}
    seen = 0.0
    for emp in people:
        amount = _r2(emp.get("totalBilling"))
        if amount <= 0:
            continue
        seen = _r2(seen + amount)
        client = (emp.get("costCentre") or "").strip()
        rk = revenue_key(client)
        if rk in ID_INVOICED_CLIENTS:
            continue
        if rk not in ID_REVENUE_ACCRUAL_CLIENTS:
            other[client or "?"] = _r2(other.get(client or "?", 0) + amount)
            continue
        g = groups.setdefault(rk, {"client": client, "key": f"revenue:{rk}", "amount": 0.0, "count": 0})
        g["amount"] = _r2(g["amount"] + amount)
        g["count"] += 1
    return [g for _k, g in sorted(groups.items())], other, seen
