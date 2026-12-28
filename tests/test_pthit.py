"""PTHIT (Indonesia): pay-file parsing (two-row header, IDR + USD sheets), the
client-wise accrual per "APEX Required Accounting Entries_PTHIT", the payment
list, the payment journals and the statutory schedules. Synthetic people and
numbers only — no DB or Zoho."""
import asyncio
import base64
import io

import openpyxl
import pytest

from app.routers import payroll_cases as pc
from app.routers import statutory as st
from app.services import bank_files as bf
from app.services import id_accounting as ida
from app.services import statutory_files as sf
from app.services.parser import parse_excel_buffer, parse_id_bank_transfer

# ── A file laid out like "PTHIT CSI Template.xlsx" ────────────────────────────
HEAD = (["Project", "Nationality", "Status", "Name", "Join Date", "End Date", "Resign Date",
         "KTP/\nPassport Number", "NPWP", "Marital Status", "Basic Salary", "Allowance", "Gross Salary",
         "(Taxable)\nAddition", None, None, None, None, None, None, "(Taxable) Deduction", "Gross Income",
         "PPH 21", "Employee Contribution", None, None, "Company Contribution", None, None,
         "Non-Taxable\nAddition", "Non-Taxable\nDeduction", "Advance Deduction", "THR (Already paid)",
         "Net Transfer \n(IDR)", "Remarks", "Bank Transfer", None, "Taxable ER BPJS TK", "Category",
         "Gross Taxable Income", "Efective Tariff Rate %", "PPH 21"])
SUB = ([None] * 13 + ["Galloping / Incentive", "Overtime", "BTA / Perdiem", "Leave Encashment / Accomodation",
                      "THR", "Bonus", "EE BPJS Contr. & PPh21 borne by Com.(Gross up)",
                      "Unpaid Leave / Absent / Owe Hour", None, None,
                      "BPJS TK                        (JHT) 2%", "BPJS TK                       (JP) 1%",
                      "BPJS Kesehatan 1%", "BPJS (JHT+JKK+JKM)  4,24%", "BPJS (JP) 2%", "BPJS Kesehatan 4%"])


def _row(project, name, ktp, *, basic, allow=0, add=None, unpaid=0, pph=0, ee=(0, 0, 0), er=(0, 0, 0),
         nta=0, ntd=0, adv=0, thr_paid=0, net=None, status=None, nat="Local", bank="Bank Mandiri 1230004567890 a/n X",
         remarks="Monthly Tax will be borne by employee"):
    add = add or {}
    gross_m = basic + allow
    adds = [add.get(k, 0) for k in ("incentive", "overtime", "bta", "leave", "thr", "bonus", "grossup")]
    gi = gross_m + sum(adds) - unpaid
    if net is None:
        net = gi - pph - sum(ee) + nta - ntd - adv - thr_paid
    return ([project, nat, status, name, None, None, None, ktp, ktp, "TK/0", basic, allow, gross_m]
            + adds + [unpaid, gi, pph, *ee, *er, nta, ntd, adv, thr_paid, net, remarks,
                      bank, None, 0, "A", gi, 0.05, pph])


IDR_ROWS = [
    _row("HUAWEI", "Budi Santoso", "3171000000000001", basic=10_000_000, allow=1_000_000,
         add={"overtime": 500_000}, pph=300_000, ee=(220_000, 110_000, 110_000), er=(466_400, 220_000, 440_000),
         ntd=120_000, bank="Bank Mandiri : 131-00-0222963-3 a/n Budi Santoso",
         remarks="Monthly Tax will be borne by employee. KITAS advance: 120.000"),
    _row("HUAWEI", "Wang Wei", "EA0000001", nat="Foreign", basic=50_000_000, allow=1_000_000, pph=6_000_000,
         ee=(1_020_000, 0, 120_000), er=(2_162_400, 0, 480_000), adv=4_500_000,
         bank="Bank BCA 4670286512 a/n Wang Wei"),
    # Unpaid leave larger than pay: the file leaves Net at 0, recovered next month.
    _row("HUAWEI", "Govind Example", "Z0000002", nat="Foreign", basic=20_000_000, allow=1_000_000,
         unpaid=20_800_000, ee=(420_000, 0, 120_000), er=(890_400, 0, 480_000), net=0,
         bank="Bank Mandiri 070-00-1190960-8 a/n Govind Example"),
    _row("HUAWEI", "Ika Contractor", "3171000000000003", basic=15_000_000, pph=750_000, ee=(0, 0, 150_000),
         er=(0, 0, 600_000), status="IC", bank="BANK BNI 1234567890 a/n Ika Contractor"),
    _row("xFusion", "Riza Example", "3328000000000004", basic=48_000_000, allow=1_000_000, pph=8_456_582,
         ee=(980_000, 110_863, 120_000), er=(2_077_600, 221_726, 480_000),
         bank="Bank Mandiri. 1240010206010 a/n Riza Example (change per feb 24)"),
    _row("Multiplier", "No Bank Person", "P0000005", nat="Foreign", basic=60_000_000, pph=12_160_800,
         ee=(1_200_000, 0, 120_000), er=(2_544_000, 0, 480_000), bank="No Bank Person"),
    _row("Novartis", "Zero Row", "3174000000000006", basic=0, status="Resigned – Date not previously informed."),
]
FX = 17863
USD_PEOPLE = [("SUBEX", "Bikash Example", "Z4210843", 3000, 578, (60, 0, 120000 / FX), (127.2, 0, 480000 / FX), 0),
              ("SUBEX", "Reshma Example", "R2897430", 4241.17, 944, (84.8234, 0, 120000 / FX),
               (179.825608, 0, 480000 / FX), 666.67)]


def _usd_rows():
    rows = [["All Project"], ["Salary Advise September"] + [None] * 36 + ["BPJS Limit EE", 120000 / FX],
            [None] * 37 + ["BPJS Limit ER", 480000 / FX, None, None, None, "MoF Ex. Rate"]]
    head = list(HEAD[:36]) + [None] * 6 + [FX]
    sub = list(SUB) + [None] * (37 - len(SUB)) + ["Taxable ER BPJS TK", "Category", "Gross Taxable Income",
                                                     "Efective Tariff Rate %", "PPH 21", "PPH21 \nIn USD"]
    rows += [head, sub]
    for proj, name, pp, basic, pph, ee, er, adv in USD_PEOPLE:
        rows.append(_row(proj, name, pp, nat="Foreign", basic=basic, pph=pph, ee=ee, er=er, adv=adv,
                         bank=f"Bank Mandiri : 124-00-099297{len(name)}-9 (USD) a/n {name}"))
    rows.append([None] * 8 + ["Total Amount", None, 7241.17])
    rows.append([])
    for proj, name, pp, basic, pph, ee, er, adv in USD_PEOPLE:   # the same people again, in IDR
        rows.append(_row(proj, name, pp, nat="Foreign", basic=basic * FX, pph=pph * FX))
    rows.append([None] * 8 + ["Total Amount"])
    return rows


def _xlsx():
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    ws = wb.create_sheet("Sep 2026 (IDR)")
    for r in [["All Project", *[None] * 40, "Credit", -1], ["Salary Advise September 2026"], [None] * 10 + [1, 2, 3],
              HEAD, SUB, *IDR_ROWS]:
        ws.append(r)
    ws = wb.create_sheet("Sep 2026 (USD)")
    for r in _usd_rows():
        ws.append(r)
    ws = wb.create_sheet("TER")
    ws.append([None, None, "MINA", "MAXA", "TERA"])
    ws = wb.create_sheet("Former Employee")   # back-up for rows already on the IDR sheet
    ws.append(["Article 17  Rate(progressive)"])
    ws.append(["Project", "Nationality", "Status", "Name", "Join Date", "End Date", "Resign Date", "KTP",
               "NPWP", "Marital Status", "Gross Income", "Rate", "PPH 21", "THP", "Remarks"])
    ws.append(["HUAWEI", "Local", "Former Employee", "Budi Santoso", None, None, None, "x", "x", "TK/0", 100, 0.05, 5, 95])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


@pytest.fixture(autouse=True)
def _revenue_logic_on(monkeypatch):
    """PTHIT revenue accrual is off in production (26 Dec 2026); its logic
    is kept, so these tests run it switched on. test_revenue_accrual_is_off
    checks the production default."""
    monkeypatch.setattr(pc, "ID_REVENUE_ACCRUAL_ON", True)


@pytest.fixture(scope="module")
def entities():
    return parse_excel_buffer(_xlsx(), "ID")


def _people(entities):
    return {e["name"]: e for ent in entities for e in ent["employees"]}


# ── Parsing ───────────────────────────────────────────────────────────────────
def test_groups_by_project_and_skips_backup_sheets_and_zero_rows(entities):
    assert [e["sheetName"] for e in entities] == ["HUAWEI", "xFusion", "Multiplier", "SUBEX"]
    people = _people(entities)
    assert "Zero Row" not in people
    assert len(people) == 8   # 6 IDR + 2 USD — the IDR copy of the USD block is not read
    assert all(not e["missingColumns"] for e in entities)


def test_two_row_header_maps_bpjs_parts(entities):
    b = _people(entities)["Budi Santoso"]
    assert b["grossSalary"] == 11_500_000 and b["overtime"] == 500_000
    assert (b["bpjsTkEmployee"], b["bpjsKesEmployee"]) == (330_000, 110_000)
    assert (b["bpjsTkEmployer"], b["bpjsKesEmployer"]) == (686_400, 440_000)
    assert b["pph21"] == 300_000 and b["nonTaxableDeduction"] == 120_000
    assert b["employeeId"] == "3171000000000001" and b["category"] == "Local"
    assert b["ctcHexa"] == 11_500_000 + 686_400 + 440_000
    # shared statutory buckets for schedules / check summary
    assert (b["socsoEmployee"], b["healthEmployer"], b["mtd"]) == (330_000, 440_000, 300_000)


def test_usd_sheet_converted_at_mof_rate(entities):
    p = _people(entities)["Bikash Example"]
    assert p["payCurrency"] == "USD" and p["fxRate"] == FX
    assert p["grossSalary"] == 3000 * FX and p["pph21"] == 578 * FX
    assert p["bpjsKesEmployee"] == 120_000 and p["bpjsKesEmployer"] == 480_000
    assert p["payNet"] == round(3000 - 578 - 60 - 120000 / FX, 2)
    assert p["netSalary"] == round(p["payNet"] * FX, 2)   # what the USD payment clears


def test_usd_sheet_without_rate_is_refused():
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Oct 2026 (USD)"
    for r in [["All Project"], [], [], HEAD, SUB, _row("SUBEX", "A", "Z1", basic=1000, net=1000)]:
        ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    with pytest.raises(ValueError, match="MoF exchange rate"):
        parse_excel_buffer(buf.getvalue(), "ID")


@pytest.mark.parametrize("text,bank,acct,holder,ccy", [
    ("Bank Mandiri : 131-00-0222963-3 a/n Riza Kurnia Rakhman", "Bank Mandiri", "1310002229633", "Riza Kurnia Rakhman", ""),
    ("Bank Mandiri. 700011115727 a/n Wu Dan (change per feb 24)", "Bank Mandiri", "700011115727", "Wu Dan", ""),
    ("Bank Mandiri : 124-00-0992973-9 (USD) a/n Bikash Kumar Agarwal", "Bank Mandiri", "1240009929739", "Bikash Kumar Agarwal", "USD"),
    ("Bank HSBC : 050-254820-736 an Tala Marie Arungayan Taningco", "Bank HSBC", "050254820736", "Tala Marie Arungayan Taningco", ""),
    ("Mandiri Bank: 1290013395559 a/n Eka", "Mandiri Bank", "1290013395559", "Eka", ""),
    ("Bank Mandiri999-99-9999999-9 a/n A B", "Bank Mandiri", "9999999999999", "A B", ""),
    ("BANK SYARIAH INDONESIA 7123456789 a/n C", "BANK SYARIAH INDONESIA", "7123456789", "C", ""),
])
def test_bank_transfer_cell(text, bank, acct, holder, ccy):
    b = parse_id_bank_transfer(text)
    assert (b["bankName"], b["bankAccountNumber"], b["bankAccountName"], b["bankCurrency"], b["bankProblem"]) == \
        (bank, acct, holder, ccy, "")


def test_bank_transfer_cell_problems_are_reported_not_guessed():
    assert parse_id_bank_transfer("Yuanlin Deng")["bankProblem"].endswith("no bank account number")
    odd = parse_id_bank_transfer("BANK BNI 1341875376S  a/n Salsabila")
    assert "contains letters" in odd["bankProblem"]


# ── Accrual (finance's PTHIT entries) ─────────────────────────────────────────
def _by_name(lines):
    out = {}
    for k, dc, a in lines:
        if k.startswith("recovery:"):
            name = ida.ID_CLIENT_EXPENSE[k.split(":")[1]][0] + " (recovery)"
        else:
            name = ida.account_label(k)
        out[name] = (dc, a)
    return out


def test_person_lines_follow_finance_entries(entities):
    lines, carried, problem = ida.id_person_lines(_people(entities)["Budi Santoso"])
    assert problem is None and carried == 0
    assert sum(a for _k, a, _l in lines) == 0
    got = {k: a for k, a, _l in lines}
    assert got == {"expense:huawei": 12_626_400, "pph21": -300_000, "ee_bpjs_tk": -330_000, "ee_bpjs": -110_000,
                   "er_bpjs_tk": -686_400, "er_bpjs": -440_000, "kitas_advance": -120_000,
                   "accrued_salaries": -10_640_000}


def test_negative_net_goes_to_other_receivables_and_back_to_salary_ctc(entities):
    # Journal #2669: DR Other Receivables / CR Salary CTC - Huawei (own line)
    # for a negative net "refundable from resources"; the Salary CTC debit
    # carries it too, so the cost is the row's own CTC.
    lines, carried, problem = ida.id_person_lines(_people(entities)["Govind Example"])
    assert problem is None and carried == 340_000
    got = {k: a for k, a, _l in lines}
    assert got["other_receivable"] == 340_000 and got["recovery:huawei"] == -340_000
    assert got["expense:huawei"] - 340_000 == 200_000 + 890_400 + 480_000
    assert "salary_advance" not in got and "accrued_salaries" not in got
    assert round(sum(got.values()), 2) == 0


def test_december_pph21_refund_is_a_debit_to_pph21_payable():
    """December annual calculation (PMK 168/2023): TER withheld Jan-Nov above
    the year's tax is refunded in the pay, as a negative PPh 21."""
    emp = {"name": "Refund", "costCentre": "HUAWEI", "grossSalary": 15_000_000, "pph21": -1_500_000,
           "bpjsTkEmployee": 450_000, "bpjsKesEmployee": 120_000, "netSalary": 15_930_000}
    lines, carried, problem = ida.id_person_lines(emp)
    assert problem is None and carried == 0
    got = {k: a for k, a, _l in lines}
    assert got["pph21"] == 1_500_000                      # debit: lowers the PPh 21 payable
    assert got["accrued_salaries"] == -15_930_000         # the refund is paid in the net
    assert round(sum(got.values()), 2) == 0
    emp = {"name": "B", "costCentre": "HUAWEI", "grossSalary": 100, "bpjsTkEmployee": -5, "netSalary": 105}
    assert "negative BPJS or deduction" in ida.id_person_lines(emp)[2]


def test_pkwtt_end_date_means_no_end_date():
    assert ida.leaving_month({"endDate": "PKWTT"}) is None
    assert ida.leaving_month({"endDate": "PKWTT", "resignDate": "2026-12-05"}) == "2026-12"


def test_thr_already_paid_and_unbalanced_rows_are_refused():
    emp = {"name": "T", "costCentre": "HUAWEI", "grossSalary": 100, "netSalary": 100, "thrPaid": 50}
    assert "THR (Already paid)" in ida.id_person_lines(emp)[2]
    emp = {"name": "U", "costCentre": "HUAWEI", "grossSalary": 100, "netSalary": 90}
    assert "differs" in ida.id_person_lines(emp)[2]


def test_one_journal_per_consultant(entities):
    """One journal per consultant, like HSSB (25 Dec 2026)."""
    people = list(_people(entities).values())
    journals, problems = ida.id_accrual_journals(people)
    assert problems == []
    assert sorted((j["client"], j["person"]["name"]) for j in journals) == [
        ("HUAWEI", "Budi Santoso"), ("HUAWEI", "Govind Example"), ("HUAWEI", "Ika Contractor"),
        ("HUAWEI", "Wang Wei"), ("Multiplier", "No Bank Person"), ("SUBEX", "Bikash Example"),
        ("SUBEX", "Reshma Example"), ("xFusion", "Riza Example")]
    for j in journals:
        assert j["count"] == 1
        assert round(sum(a for _k, dc, a in j["lines"] if dc == "debit"), 2) == \
               round(sum(a for _k, dc, a in j["lines"] if dc == "credit"), 2)
    by = {j["person"]["name"]: j for j in journals}
    assert _by_name(by["Wang Wei"]["lines"])["Consultant Salary Advance"] == ("credit", 4_500_000)
    govind = by["Govind Example"]
    assert govind["carried"] == 340_000
    lines = _by_name(govind["lines"])
    assert lines["Other Receivables"] == ("debit", 340_000)
    assert lines["Salary CTC - Huawei (recovery)"] == ("credit", 340_000)
    assert "Accrued Salaries and Wages" not in lines                     # nothing to pay
    assert _by_name(by["Ika Contractor"]["lines"])["Salary CTC - Huawei IC"] == ("debit", 15_600_000)
    assert "Salary CTC - HSPL" in _by_name(by["Bikash Example"]["lines"])


def test_unknown_client_is_resolved_by_name_or_refused():
    ids, problems = ida.resolve_id_accounts([{"id": "Z1", "name": "Salary CTC - Zeta"}],
                                            ["expense:zeta", "expense:acme", "pph21"])
    assert ids == {"expense:zeta": "Z1", "pph21": ida.ID_ACCOUNT_IDS["pph21"]}
    assert problems == ["no Zoho account named 'Salary CTC - acme'"]


# ── Router: checks, accrual, revenue, payment ─────────────────────────────────
class _DB:
    """Stand-in for the database: records updates, keeps audit rows (so a
    retry sees which journals were already posted)."""
    def __init__(self):
        self.updates = []
        self.audit = []
        self._table = None
        self._single = False
    def from_(self, t):
        self._table, self._single = t, False
        return self
    def select(self, *_a, **_k):
        return self
    def update(self, payload):
        self.updates.append(payload)
        return self
    def insert(self, p):
        if self._table == "payroll_audit_log":
            self.audit.append(p)
        return self
    def eq(self, *_a):
        return self
    def limit(self, *_a):
        return self
    def single(self):
        self._single = True
        return self
    def execute(self):
        if self._table == "payroll_audit_log":
            data = list(self.audit)
        elif self._single:
            ids = next((u["zoho_journal_ids"] for u in reversed(self.updates) if "zoho_journal_ids" in u), [])
            data = {"zoho_journal_ids": ids}
        else:
            data = []
        return type("R", (), {"data": data})()


CHART = [{"id": "A-OR", "name": "Other Receivables"}, {"id": "A-CS", "name": "Consultant Salaries"},
         {"id": "A-HE", "name": "Accrued liabilities - Huawei EOC"},
         {"id": "A-HL", "name": "Accrued liabilities - Huawei Leave Compensation"},
         {"id": "A-AS", "name": "Accrued Sales | SOFP"}, {"id": "A-RH", "name": "Revenue - Huawei"},
         {"id": "A-RA", "name": "Revenue - Applications"}, {"id": "A-RE", "name": "Revenue - Ericsson"}]


def _zoho(monkeypatch, posted):
    async def no_chart(_org):
        return CHART
    async def contacts(_org):
        return {}
    async def create_contact(_org, name, _kind):
        return "C-" + name
    async def tags(_org):
        return [{"tag_name": "Customer", "tag_id": "T1"}]
    async def options(_org, _tag):
        return {"huawei": "O-H"}
    async def create_option(_org, _tag, label):
        return "O-" + label
    async def post(_org, payload):
        posted.append(payload)
        return {"journal_id": f"J{len(posted)}"}
    async def webhook(*_a):
        return None
    for name, fn in dict(fetch_accounts=no_chart, fetch_contacts=contacts, create_contact=create_contact,
                         fetch_reporting_tags=tags, fetch_tag_options=options, create_tag_option=create_option,
                         post_journal_entry=post, fire_aria_webhook=webhook).items():
        monkeypatch.setattr(pc, name, fn)


def _case(entities, **extra):
    return {"id": "case-0000abcd", "type": "CSI", "entity": "PTHIT", "period": "202609-EOM",
            "reference": "CSI-PTHIT-202609-EOM-001", "parsed_data": {"entities": entities}, **extra}


def test_check_flags_real_pthit_issues(entities):
    chk = pc._build_check_data(entities, None, currency="IDR", country="ID")
    codes = sorted((f["code"], f.get("employee")) for f in chk["flags"])
    assert codes == [("MISSING_BANK_ACCOUNT", "No Bank Person"), ("NET_CARRIED_FORWARD", "Govind Example"),
                     ("ZERO_NET", "Govind Example")]
    assert set(chk["statutory"]) == {"pph21", "bpjs_tk_employee", "bpjs_tk_employer",
                                     "bpjs_kes_employee", "bpjs_kes_employer"}


def test_accrual_posts_one_journal_per_consultant_with_contact_and_client_tag(monkeypatch, entities):
    posted = []
    _zoho(monkeypatch, posted)
    db = _DB()
    res = asyncio.run(pc._auto_book_accruals(_case(entities), db))
    assert res["success"] and res["posted"] == 8, res
    assert res["carriedToNextMonth"] == 340_000
    for p in posted:
        assert p["journal_date"] == "2026-09-30"
        dr = sum(l["amount"] for l in p["line_items"] if l["debit_or_credit"] == "debit")
        cr = sum(l["amount"] for l in p["line_items"] if l["debit_or_credit"] == "credit")
        assert round(dr, 2) == round(cr, 2)
        name = p["notes"].split(" – ")[3]
        assert {l["customer_id"] for l in p["line_items"]} == {"C-" + name}     # the consultant, on every line
    budi = next(p for p in posted if "Budi Santoso" in p["notes"])
    assert budi["reference_number"] == "ACCR-202609-EOM-PTHIT-3171000000000001-0000abcd"
    assert budi["line_items"][0]["description"].startswith("PTHIT_CSI_HUAWEI_Budi Santoso_Sep'26")
    assert budi["line_items"][0]["tags"] == [{"tag_id": "T1", "tag_option_id": "O-H"}]
    ic = next(p for p in posted if "_IC_" in p["line_items"][0]["description"])
    assert ic["line_items"][0]["customer_id"] == "C-Ika Contractor"
    assert ic["line_items"][0]["account_id"] == "3002805000009029006"
    assert db.updates[-1]["zoho_journal_ids"] == [f"J{i}" for i in range(1, 9)]


def test_posting_stops_at_the_time_limit_and_a_retry_posts_only_the_rest(monkeypatch, entities):
    """A big run can't post every consultant in one request: what is posted
    is recorded, and a retry never posts a journal twice."""
    posted = []
    _zoho(monkeypatch, posted)
    class _All(dict):                                   # every contact already in Zoho
        def __contains__(self, _k):
            return True
        def get(self, k, _d=None):
            return "C-" + k
    async def existing(_org):
        return _All()
    monkeypatch.setattr(pc, "fetch_contacts", existing)
    clock = iter(range(0, 10_000, 100))                 # each post takes "100 s"
    monkeypatch.setattr(pc.time, "monotonic", lambda: next(clock))
    db = _DB()
    kase = _case(entities)
    first = asyncio.run(pc._auto_book_accruals(kase, db))
    assert not first["success"] and first["posted"] == 2 and first["left"] == 6
    assert "press Retry" in first["error"] and "never posted again" in first["error"]
    clock = iter(range(0, 10_000, 1))
    monkeypatch.setattr(pc.time, "monotonic", lambda: next(clock))
    second = asyncio.run(pc._auto_book_accruals(kase, db))
    assert second["success"] and second["posted"] == 8 and second["posted_now"] == 6
    refs = [p["reference_number"] for p in posted]
    assert len(refs) == len(set(refs)) == 8                                 # nobody posted twice
    assert db.updates[-1]["zoho_journal_ids"] == [f"J{i}" for i in range(1, 9)]


def test_zoho_rate_limit_is_waited_out(monkeypatch, entities):
    posted, calls = [], {"n": 0}
    _zoho(monkeypatch, posted)
    real = pc.post_journal_entry
    async def busy_then_ok(org, payload):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("Zoho JE error [44]: You have made too many requests")
        return await real(org, payload)
    async def no_sleep(_s):
        return None
    monkeypatch.setattr(pc, "post_journal_entry", busy_then_ok)
    monkeypatch.setattr(pc.asyncio, "sleep", no_sleep)
    res = asyncio.run(pc._auto_book_accruals(_case(entities), _DB()))
    assert res["success"] and res["posted"] == 8 and len(posted) == 8


def test_no_revenue_accrual_without_billing(entities):
    res = asyncio.run(pc._auto_book_revenue_accrual(_case(entities), None))
    assert res["not_applicable"] and "billing" in res["note"]


def _billed(client, billing, **kw):
    return {"name": f"{client} person", "costCentre": client, "totalBilling": billing, **kw}


REV = ida.ID_REVENUE_ACCOUNT_IDS


def test_revenue_journals_follow_finance_tracker():
    # Finance's Revenue Accrual Tracker (Dec 2026): accrue only what is not
    # invoiced in the month.
    people = [_billed("HUAWEI", 1_000_000, endDate="2026-11-30"),                  # contract ends: accrued
              _billed("HUAWEI", 400_000, endDate="2027-03-31", resignDate="2026-11-14"),   # resigned: accrued
              _billed("HUAWEI", 2_000_000, endDate="2027-03-31"),                  # regular: invoiced via the BRD
              _billed("HUAWEI", 3_000_000),                                        # no end date: regular
              _billed("HUAWEI", 500_000, isIC=True, ctcHexa=450_000),              # IC: PO value, no fee
              _billed("Ericsson", 200_000), _billed("Novartis", 25_800_000),
              _billed("Amdocs", 9), _billed("Applications", 9), _billed("Link Net", 9), _billed("Mercans", 9),
              _billed("xFusion", 9), _billed("SUBEX-BSS", 9), _billed("Multiplier", 9),
              _billed("QualityKiosk", 9), _billed("HSPL", 9),
              _billed("Acme", 70), _billed("HUAWEI", 0, endDate="2027-01-31")]   # not leaving: no billing needed
    journals, other, seen = ida.id_revenue_journals(people, "2026-11")
    assert [(j["key"], j["label"], j["amount"], j["count"]) for j in journals] == [
        ("revenue:ericsson", "Ericsson", 200_000, 1), ("revenue:huawei", "HUAWEI", 1_400_000, 2),
        ("revenue:huawei ic", "HUAWEI IC", 450_000, 1), ("revenue:novartis", "Novartis", 25_800_000, 1)]
    assert other == {"Acme": 70}                # on neither list: reported, not accrued
    assert seen == 32_900_000 + 9 * 9 + 70
    assert ida.account_label("revenue:novartis") == "Revenue - Sky Systems"


def test_revenue_accrual_stops_when_billing_is_missing():
    """Finance, 25 Dec 2026: revenue is never skipped for want of billing —
    a Huawei leaver, or anyone at Ericsson / Novartis, with none stops it."""
    for person in (_billed("HUAWEI", 0, endDate="2026-11-30"), _billed("Ericsson", 0), _billed("Novartis", 0)):
        with pytest.raises(ValueError, match="no Total Billing"):
            ida.id_revenue_journals([_billed("HUAWEI", 1_000_000, endDate="2026-11-30"), person], "2026-11")
    assert ida.billing_required({"costCentre": "Ericsson"}) and not ida.billing_required({"costCentre": "HUAWEI"})


def test_independent_consultant_status_is_an_ic():
    """The Dec 2026 file writes the Huawei ICs' Status as 'Independent Consultant'."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Dec 2026 (IDR)"
    rows = [_row("Huawei IC", n, f"E00000{i}", nat="Foreign", basic=100_000_000, status=st)
            for i, (n, st) in enumerate((("A", "Independent Consultant"), ("B", "IC"),
                                         ("C", "independent contractor"), ("D", None),
                                         ("E", "Former Employee")))]
    for r in [["All Project"], ["Salary Advise December 2026"], [None] * 10 + [1], HEAD, SUB, *rows]:
        ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    got = {p["name"]: p["isIC"] for p in _people(parse_excel_buffer(buf.getvalue(), "ID")).values()}
    assert got == {"A": True, "B": True, "C": True, "D": False, "E": False}


def test_pay_file_total_billing_and_deduction_kinds():
    """The pay file's Total Billing column feeds the revenue accrual; each
    Non-Taxable Deduction's kind comes from its Type column or Remarks, and
    one whose kind can't be read stops the accrual (finance, 25 Dec 2026)."""
    head = list(HEAD) + ["Total Billing", "Non-Taxable Deduction Type"]
    def row(name, ntd, kind=None, remarks="Monthly Tax will be borne by employee", billing=0, project="Ericsson"):
        r = _row(project, name, name, basic=10_000_000, ntd=ntd, remarks=remarks, bank=f"Bank BCA 4670286512 a/n {name}")
        return r + [billing, kind]
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Dec 2026 (IDR)"
    for r in [["Ericsson"], ["Salary Advise December 2026"], [], head, SUB,
              row("Typed", 650_000, kind="Travel", billing=12_000_000),
              row("Split", 650_000, kind="Travel: 400,000; Laptop rental: 250.000", billing=12_000_000),
              row("In Remarks", 650_000, remarks="Tax borne by employee; Bluebird: 650,000", billing=12_000_000),
              row("No Kind", 650_000, billing=12_000_000),
              row("Unknown Kind", 650_000, kind="Penalty", billing=12_000_000),
              row("No Billing", 0)]:
        ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    ppl = _people(parse_excel_buffer(buf.getvalue(), "ID"))
    assert ppl["Typed"]["totalBilling"] == 12_000_000
    assert ppl["Typed"]["nonTaxableDeductions"] == {"travel": 650_000}
    assert ppl["Split"]["nonTaxableDeductions"] == {"travel": 400_000, "laptop": 250_000}
    assert ppl["In Remarks"]["nonTaxableDeductions"] == {"transport": 650_000}
    lines, _c, problem = ida.id_person_lines(ppl["Split"])
    assert problem is None
    assert {(k, a) for k, a, l in lines if "Non-Taxable" in l} == {("travel:ericsson", -400_000),
                                                                    ("laptop:ericsson", -250_000)}
    for name, why in (("No Kind", "no kind given"), ("Unknown Kind", "'Penalty' is not on finance's list")):
        _l, _c, problem = ida.id_person_lines(ppl[name])
        assert problem and why in problem and "KITAS" not in problem.split("—")[0]
    chk = pc._build_check_data(parse_excel_buffer(buf.getvalue(), "ID"), None, currency="IDR", country="ID")
    codes = {(f["code"], f["employee"]) for f in chk["flags"]}
    assert ("MISSING_BILLING", "No Billing") in codes
    assert ("CANNOT_ACCRUE", "No Kind") in codes and ("CANNOT_ACCRUE", "Unknown Kind") in codes
    assert not any(f["code"] == "MISSING_BILLING" and f["employee"] == "Typed" for f in chk["flags"])


def test_unreadable_huawei_end_date_is_refused_not_guessed():
    with pytest.raises(ValueError, match="not YYYY-MM-DD"):
        ida.id_revenue_journals([_billed("HUAWEI", 1, endDate="30/11/2026")], "2026-11")


def test_revenue_accrual_posts_accrued_sales_against_client_revenue(monkeypatch):
    posted = []
    _zoho(monkeypatch, posted)
    kase = _case([{"sheetName": "x", "employees": [
        _billed("HUAWEI", 1_000_000, endDate="2026-09-30"), _billed("HUAWEI", 7_000_000),
        _billed("Ericsson", 300_000), _billed("xFusion", 5_000_000), _billed("Acme", 70)]}])
    res = asyncio.run(pc._auto_book_revenue_accrual(kase, None))
    assert res["success"] and res["posted"] == 2 and res["total"] == 1_300_000, res
    assert "Acme" in res["note"]
    by_rev = {p["line_items"][1]["account_id"]: p for p in posted}
    assert set(by_rev) == {REV["huawei"], REV["ericsson"]}
    h = by_rev[REV["huawei"]]["line_items"]
    assert h[0]["account_id"] == ida.ID_ACCOUNT_IDS["accrued_sales"] and h[0]["debit_or_credit"] == "debit"
    assert h[0]["amount"] == h[1]["amount"] == 1_000_000 and h[1]["debit_or_credit"] == "credit"
    assert by_rev[REV["huawei"]]["journal_date"] == "2026-09-30"


def test_revenue_accrual_skips_clients_already_posted(monkeypatch):
    posted = []
    _zoho(monkeypatch, posted)
    kase = _case([{"sheetName": "x", "employees": [_billed("HUAWEI", 1_000_000, endDate="2026-09-30")]}])
    res = asyncio.run(pc._auto_book_revenue_accrual(kase, None, {"HUAWEI"}))
    assert res["success"] and res["posted"] == 0 and posted == []


def test_revenue_account_missing_from_chart_is_refused():
    ids, problems = ida.resolve_id_accounts([], ["revenue:acme"])
    assert ids == {} and problems == ["no Zoho account named 'Revenue - acme'"]


def test_wipro_is_novartis_and_books_to_sky_systems():
    """Wipro is the client, Novartis its project (finance, 15 Dec 2026)."""
    emp = _billed("Wipro", 1_000_000)
    assert ida.expense_key(emp) == "expense:wipro"
    assert ida._pinned_id("expense:wipro") == ida.ID_CLIENT_EXPENSE["novartis"][1]
    groups, other, _ = ida.id_revenue_journals([emp], "2026-11")
    assert other == {} and [(g["key"], g["amount"]) for g in groups] == [("revenue:wipro", 1_000_000)]
    assert ida._pinned_id("revenue:wipro") == ida._pinned_id("revenue:novartis") == "3002805000009902002"


def test_huawei_leavers_revenue_goes_to_revenue_huawei_resigned():
    assert ida._pinned_id("revenue:huawei") == "3002805000009592024"
    assert ida.account_label("revenue:huawei") == "Revenue - Huawei - Resigned"


def _mandiri_records(xlsx_bytes):
    ws = openpyxl.load_workbook(io.BytesIO(xlsx_bytes))[bf.MANDIRI_SHEET]
    head = (ws["B14"].value, ws["C14"].value)
    recs = [[c.value for c in r][1:11] for r in ws.iter_rows(min_row=19, max_row=60) if r[1].value]
    return head, recs


def test_mandiri_bulk_file_and_payment_journals(monkeypatch, entities):
    db = _DB()
    kase = _case(entities, payment_date="2026-10-01")
    asyncio.run(bf.get_bank_file_generator("ID")(kase, db, "tester"))
    cd = db.updates[-1]["check_data"]
    assert cd["bankFormat"] == "MANDIRI_ID" and cd["crosscheck"]["ok"], cd["crosscheck"]
    assert [e["name"] for e in cd["excludedNoBank"]] == ["No Bank Person"]
    assert cd["paymentApproval"]["payableCount"] == 6   # Govind's net is 0

    # The upload file: Mandiri's template, IDR payees only.
    assert cd["bankTxt"]["name"] == "PTHIT_Mandiri_Bulk_IDR_01102026.xlsx"
    head, recs = _mandiri_records(base64.b64decode(cd["bankTxt"]["data"]))
    assert head == (20261001, bf.MANDIRI_IDR_DEBIT_ACCOUNT)
    by_name = {r[4]: r for r in recs}
    assert set(by_name) == {"Budi Santoso", "Wang Wei", "Ika Contractor", "Riza Example"}
    assert by_name["Budi Santoso"][:3] == ["In-House", "1310002229633", "IDR"]
    assert by_name["Budi Santoso"][6] is None                       # bank code is ignored for In-House
    assert by_name["Wang Wei"][0] == "Online" and by_name["Wang Wei"][6] == "CENAIDJA"
    assert by_name["Ika Contractor"][6] == "BNINIDJA"
    assert {r[7] for r in recs} == {"OUR"}
    # '<Client> MMMYY Salary' (26 Dec 2026), the client from the row's Project.
    assert by_name["Budi Santoso"][9] == "Huawei Sep26 Salary"
    assert all(r[9].endswith(" Sep26 Salary") and not r[9].startswith("Hexa") for r in recs)
    people = _people(entities)
    assert by_name["Riza Example"][3] == round(people["Riza Example"]["netSalary"], 2)

    # USD payees: manual until the USD debit account is set up.
    assert sorted(m["name"] for m in cd["manualPayments"]) == ["Bikash Example", "Reshma Example"]
    wb = openpyxl.load_workbook(io.BytesIO(base64.b64decode(db.updates[-1]["bank_file_data"])))
    assert wb.sheetnames == ["Mandiri Upload (IDR)", "Manual Payments"]
    man = [[c.value for c in r] for r in wb["Manual Payments"].iter_rows(min_row=3) if r[0].value]
    bikash = next(r for r in man if r[1] == "Bikash Example")
    assert bikash[6] == round(3000 - 578 - 60 - 120000 / FX, 2) and bikash[7] == "USD"

    posted = []
    _zoho(monkeypatch, posted)
    res = asyncio.run(pc._auto_book_payment({**kase, "check_data": cd}, db))
    assert res["success"], res
    # One payment journal per paid consultant: no bank (No Bank Person) and net 0 (Govind) get none.
    by_name = {p["notes"].split(" – ")[3]: p for p in posted}
    assert set(by_name) == {"Budi Santoso", "Wang Wei", "Ika Contractor", "Riza Example",
                            "Bikash Example", "Reshma Example"}
    budi = by_name["Budi Santoso"]
    assert budi["reference_number"] == "PMT-202609-EOM-PTHIT-3171000000000001-0000abcd"
    assert budi["line_items"][0]["account_id"] == ida.ID_ACCOUNT_IDS["accrued_salaries"]
    assert budi["line_items"][1]["account_id"] == ida.ID_ACCOUNT_IDS["bank_idr"]
    assert budi["line_items"][0]["amount"] == round(people["Budi Santoso"]["netSalary"], 2)
    assert {l["customer_id"] for l in budi["line_items"]} == {"C-Budi Santoso"}
    usd_journal = next(p for p in posted if p.get("currency_id"))
    assert usd_journal["exchange_rate"] == FX and usd_journal["currency_id"] == ida.ID_USD_CURRENCY_ID
    assert usd_journal["line_items"][1]["account_id"] == ida.ID_ACCOUNT_IDS["bank_usd"]
    assert db.updates[-1]["status"] == "zoho_posted"


# ── Statutory schedules and remittance ───────────────────────────────────────
def test_schedules_registered_and_totalled(entities):
    gens = sf.get_statutory_file_generators("ID")
    assert set(gens) == {"PPH21", "BPJS_TK", "BPJS_KES"}
    emps = list(_people(entities).values())
    res = gens["BPJS_KES"]({"employee_data": emps, "wage_month": "202609", "entity": "PTHIT"})
    assert res["total_ee_amount"] == round(sum(e["bpjsKesEmployee"] for e in emps), 2)
    assert res["total_er_amount"] == round(sum(e["bpjsKesEmployer"] for e in emps), 2)


def test_remittance_clears_employee_and_employer_accounts(monkeypatch):
    posted = {}
    async def post(_org, payload):
        posted.update(payload)
        return {"journal_id": "J1"}
    monkeypatch.setattr("app.services.zoho.post_journal_entry", post)
    sub = {"entity": "PTHIT", "statutory_type": "BPJS_TK", "wage_month": "202609",
           "total_ee_amount": 330_000, "total_er_amount": 686_400, "total_amount": 1_016_400}
    assert asyncio.run(st._post_zoho(sub, "REF", "2026-10-10")) == "J1"
    lines = [(l["account_id"], l["debit_or_credit"], l["amount"]) for l in posted["line_items"]]
    assert lines == [(ida.ID_ACCOUNT_IDS["ee_bpjs_tk"], "debit", 330_000),
                     (ida.ID_ACCOUNT_IDS["er_bpjs_tk"], "debit", 686_400),
                     (ida.ID_ACCOUNT_IDS["bank_idr"], "credit", 1_016_400)]


def test_mandiri_file_refuses_what_it_cannot_send(entities):
    """A Mandiri account that isn't 13 digits, or a bank with no known code,
    goes to the manual list with the reason — never guessed into the file."""
    import copy
    ents = copy.deepcopy(entities)
    for ent in ents:
        for e in ent["employees"]:
            if e["name"] == "Riza Example":
                e["bankAccountNumber"] = "124001020601"          # a digit short, not a lost leading 0
            if e["name"] == "Ika Contractor":
                e["bankName"] = "Bank Antah Berantah"
    db = _DB()
    asyncio.run(bf.generate_and_store_bank_files_id(_case(ents, payment_date="2026-10-01"), db, "tester"))
    cd = db.updates[-1]["check_data"]
    assert cd["crosscheck"]["ok"], cd["crosscheck"]
    reasons = {m["name"]: m["reason"] for m in cd["manualPayments"]}
    assert "12 digits, not 13" in reasons["Riza Example"]
    assert "No Mandiri bank code for Bank Antah Berantah" in reasons["Ika Contractor"]
    _head, recs = _mandiri_records(base64.b64decode(cd["bankTxt"]["data"]))
    assert {r[4] for r in recs} == {"Budi Santoso", "Wang Wei"}


def test_mandiri_account_that_lost_its_leading_zero_is_put_back(entities):
    """Finance, 25 Dec 2026: a 12-digit Mandiri account starting 700 is the
    13-digit 0700… account — paid in the bulk file, with the fix shown."""
    import copy
    ents = copy.deepcopy(entities)
    for ent in ents:
        for e in ent["employees"]:
            if e["name"] == "Riza Example":
                e["bankAccountNumber"] = "700013113548"
    chk = pc._build_check_data(ents, None, currency="IDR", country="ID")
    fixed = [f for f in chk["flags"] if f["code"] == "BANK_ACCOUNT_CORRECTED"]
    assert [f["employee"] for f in fixed] == ["Riza Example"] and "0700013113548" in fixed[0]["reason"]
    db = _DB()
    asyncio.run(bf.generate_and_store_bank_files_id(_case(ents, payment_date="2026-10-01"), db, "tester"))
    cd = db.updates[-1]["check_data"]
    assert cd["crosscheck"]["ok"], cd["crosscheck"]
    assert "Riza Example" not in {m["name"] for m in cd["manualPayments"]}
    _head, recs = _mandiri_records(base64.b64decode(cd["bankTxt"]["data"]))
    assert {r[4]: r[1] for r in recs}["Riza Example"] == "0700013113548"
    assert bf.fix_mandiri_account("Bank BCA", "700013113548") == ("700013113548", "")
    assert bf.fix_mandiri_account("Bank Mandiri", "123456789012") == ("123456789012", "")


def test_mandiri_validator_catches_a_tampered_file():
    rows = [{"method": "In-House", "accountNumber": "1310002229633", "currency": "IDR", "amount": 100.5,
             "name": "A", "bankCode": "", "remark": "Hexa Sep26 Salary"},
            {"method": "Online", "accountNumber": "4670286512", "currency": "IDR", "amount": 200,
             "name": "B", "bankCode": "CENAIDJA", "remark": "Hexa Sep26 Salary"}]
    good = bf.build_mandiri_bulk_xlsx(rows, "2026-10-01", "1240007373641")
    assert bf._validate_mandiri_bulk_xlsx(good, rows, "2026-10-01", "1240007373641") == []
    bad = bf.build_mandiri_bulk_xlsx([rows[0], {**rows[1], "bankCode": "", "amount": 201}],
                                     "2026-10-02", "1240007373641")
    codes = [i["code"] for i in bf._validate_mandiri_bulk_xlsx(bad, rows, "2026-10-01", "1240007373641")]
    assert codes == ["MANDIRI_HEADER", "MANDIRI_RECORD", "FILE_MISMATCH"]


@pytest.mark.parametrize("name, mandiri, code", [
    ("Bank Mandiri", True, ""), ("BANK MANDIRI", True, ""), ("Mandiri Bank", True, ""),
    ("Bank Mandiri Taspen", False, "SIHBIDJ1"),          # a different bank
    ("Bank BCA", False, "CENAIDJA"), ("BCA Syariah", False, "SYCAIDJ1"),
    ("Bank BSI Syariah", False, "BSMDIDJA"), ("BANK SYARIAH INDONESIA", False, "BSMDIDJA"),
    ("BANK CIMB NIAGA", False, "BNIAIDJA"), ("Bank HSBC", False, "HSBCIDJA"),
    ("Bank Syariah", False, ""), ("", False, ""),       # not specific enough → not guessed
    # Dec 2026 pay file: a branch after the bank, and Seabank's short name
    ("BSI KCP Tempo Paviliion", False, "BSMDIDJA"), ("Bank BCA KC Sudirman", False, "CENAIDJA"),
    ("Bank Seabank", False, "SSPIIDJA"), ("PT Bank Seabank Indonesia", False, "SSPIIDJA"),
    ("KCP Tempo Paviliion", False, ""),                 # a branch alone names no bank
])
def test_mandiri_bank_codes(name, mandiri, code):
    assert bf.is_bank_mandiri(name) is mandiri
    assert bf.mandiri_bank_code(name) == code


# ── Finance, 7 Dec 2026: USD accrual for USD payees; month-end clients ───────
def test_usd_payees_are_accrued_in_usd_at_the_mof_rate(entities):
    journals, problems = ida.id_accrual_journals(list(_people(entities).values()))
    assert problems == []
    subex = {j["person"]["name"]: j for j in journals if j["client"] == "SUBEX"}
    assert {(j["currency"], j["fx"]) for j in subex.values()} == {("USD", FX)}
    bikash, reshma = _by_name(subex["Bikash Example"]["lines"]), _by_name(subex["Reshma Example"]["lines"])
    assert bikash["Income Tax Payable - PPH21"] == ("credit", 578)               # as the payroll states it
    assert reshma["Income Tax Payable - PPH21"] == ("credit", 944)
    assert reshma["Consultant Salary Advance"] == ("credit", 666.67)
    assert bikash["Accrued Salaries and Wages"] == ("credit", 2355.28)
    assert reshma["Accrued Salaries and Wages"] == ("credit", 2538.96)
    for j in subex.values():
        assert round(sum(a for _k, dc, a in j["lines"] if dc == "debit"), 2) == \
               round(sum(a for _k, dc, a in j["lines"] if dc == "credit"), 2)
    assert all(j["currency"] == "IDR" for j in journals if j["client"] != "SUBEX")


def test_usd_accrual_and_payment_post_in_usd_and_clear_each_other(monkeypatch, entities):
    posted = []
    _zoho(monkeypatch, posted)
    asyncio.run(pc._auto_book_accruals(_case(entities), _DB()))
    accr = next(p for p in posted if p.get("currency_id") and "Bikash" in p["notes"])
    assert accr["exchange_rate"] == FX and accr["reference_number"].endswith("-USD-0000abcd")
    accrued_cr = sum(l["amount"] for l in accr["line_items"]
                     if l["account_id"] == ida.ID_ACCOUNT_IDS["accrued_salaries"])
    posted.clear()
    asyncio.run(pc._auto_book_payment(_case(entities, payment_date="2026-10-01"), _DB()))
    pay = next(p for p in posted if p.get("currency_id") and "Bikash" in p["notes"])
    assert pay["exchange_rate"] == FX
    assert pay["line_items"][0]["amount"] == round(accrued_cr, 2)     # Accrued Salaries cleared to zero


def test_25th_payout_dates_link_net_amdocs_and_huawei_ics_at_month_end(monkeypatch, entities):
    posted = []
    _zoho(monkeypatch, posted)
    extra = [{"sheetName": c, "employees": [
        {"name": f"{c} P", "employeeId": f"E-{c}", "costCentre": c, "grossSalary": 1000, "netSalary": 1000,
         "totalBilling": 1500}]} for c in ("Link Net", "Amdocs")]
    kase = _case(entities + extra, period="202611-25th")
    res = asyncio.run(pc._auto_book_accruals(kase, _DB()))
    assert res["success"], res
    by_desc = {p["line_items"][0]["description"].split(" – ")[0]: p["journal_date"] for p in posted}
    assert by_desc["PTHIT_CSI_HUAWEI_Budi Santoso_Nov'26"] == "2026-11-25"
    assert by_desc["PTHIT_CSI_xFusion_Riza Example_Nov'26"] == "2026-11-25"
    assert by_desc["PTHIT_CSI_SUBEX_Bikash Example_Nov'26_USD"] == "2026-11-25"
    assert by_desc["PTHIT_CSI_HUAWEI_IC_Ika Contractor_Nov'26"] == "2026-11-30"
    assert by_desc["PTHIT_CSI_Link Net_Link Net P_Nov'26"] == "2026-11-30"
    assert by_desc["PTHIT_CSI_Amdocs_Amdocs P_Nov'26"] == "2026-11-30"
    assert res["journal_dates"] == ["2026-11-25", "2026-11-30"]

    posted.clear()
    kase["parsed_data"]["entities"].append(
        {"sheetName": "HUAWEI", "employees": [
            {"name": "H", "costCentre": "HUAWEI", "totalBilling": 900, "endDate": "2026-11-30"},
            {"name": "I", "costCentre": "HUAWEI", "isIC": True, "totalBilling": 600, "ctcHexa": 500}]})
    res = asyncio.run(pc._auto_book_revenue_accrual(kase, None))
    assert res["success"], res
    dates = {p["line_items"][1]["account_id"]: p["journal_date"] for p in posted}
    # Revenue dated like its cost; Amdocs and Link Net are invoiced, not accrued.
    assert dates == {REV["huawei"]: "2026-11-25", REV["huawei ic"]: "2026-11-30"}
    assert sorted(res["posted_clients"]) == ["HUAWEI", "HUAWEI IC"]


def test_mercans_is_a_client_found_by_name():
    emp = {"name": "M", "employeeId": "M1", "costCentre": "Mercans", "grossSalary": 100, "netSalary": 100}
    journals, problems = ida.id_accrual_journals([emp])
    assert problems == [] and journals[0]["lines"][0][0] == "expense:mercans"
    assert not journals[0]["monthEnd"]                               # Mercans accrues on the 25th
    # Pinned 2026-12-18: posting no longer depends on Zoho listing the account.
    ids, problems = ida.resolve_id_accounts([], ["expense:mercans"])
    assert ids == {"expense:mercans": "3002805000010234002"} and problems == []


# ── Prior-month set-off (journal #2669, finance 8 Dec 2026) ──────────────────
def _setoff_person(client="HUAWEI", eoc=0, leave=0):
    # EOC 30M and leave encashment 5M paid in this payroll, PPh 21 1M.
    return {"name": "S", "employeeId": "S1", "costCentre": client, "grossSalary": 45_000_000,
            "pph21": 1_000_000, "netSalary": 44_000_000,
            "priorAccrualSetoff": {"accrualMonth": "2026-10", "eoc": eoc, "leaveEncashment": leave}}


def test_prior_month_eoc_and_leave_debit_the_accrued_liabilities():
    lines, _c, problem = ida.id_person_lines(_setoff_person(eoc=30_000_000, leave=5_000_000))
    assert problem is None
    got = {k: a for k, a, _l in lines}
    assert got == {"expense:huawei": 10_000_000, "huawei_eoc_accrued": 30_000_000,
                   "huawei_leave_accrued": 5_000_000, "pph21": -1_000_000, "accrued_salaries": -44_000_000}


def test_set_off_is_refused_outside_huawei_and_amdocs():
    assert "Huawei's and Amdocs' only" in ida.id_person_lines(_setoff_person("xFusion", eoc=1))[2]
    assert "only the EOC" in ida.id_person_lines(_setoff_person("Applications", leave=1))[2]
    assert "negative" in ida.id_person_lines(_setoff_person(leave=-1))[2]


def test_set_off_above_the_cost_turns_salary_ctc_negative():
    # Finance, 11 Dec 2026 (leave tab): allowed; tax and net unchanged.
    lines, _c, problem = ida.id_person_lines(_setoff_person(eoc=46_000_000))
    assert problem is None
    got = {k: a for k, a, _l in lines}
    assert got == {"expense:huawei": -1_000_000, "huawei_eoc_accrued": 46_000_000,
                   "pph21": -1_000_000, "accrued_salaries": -44_000_000}


def test_amdocs_eoc_set_off_debits_eoc_2025():
    for client in ("Amdocs", "Applications"):
        lines, _c, problem = ida.id_person_lines(_setoff_person(client, eoc=30_000_000))
        assert problem is None
        got = {k: a for k, a, _l in lines}
        assert got["eoc_2025_accrued"] == 30_000_000 and "huawei_eoc_accrued" not in got
    assert ida.ID_ACCOUNT_IDS["eoc_2025_accrued"] == "3002805000008792272"


def test_set_off_posts_to_the_huawei_liability_accounts(monkeypatch):
    posted = []
    _zoho(monkeypatch, posted)
    kase = _case([{"sheetName": "HUAWEI", "employees": [_setoff_person(eoc=30_000_000, leave=5_000_000)]}])
    res = asyncio.run(pc._auto_book_accruals(kase, _DB()))
    assert res["success"], res
    by_acct = {l["account_id"]: (l["debit_or_credit"], l["amount"]) for l in posted[0]["line_items"]}
    assert by_acct[ida.ID_ACCOUNT_IDS["huawei_eoc_accrued"]] == ("debit", 30_000_000)
    assert by_acct[ida.ID_ACCOUNT_IDS["huawei_leave_accrued"]] == ("debit", 5_000_000)
    assert by_acct[ida.ID_CLIENT_EXPENSE["huawei"][1]] == ("debit", 10_000_000)


def test_preferred_account_name_wins_over_its_alternative(monkeypatch):
    monkeypatch.setitem(ida.ID_ACCOUNT_IDS, "other_receivable", "")   # exercise the name lookup
    chart = [{"id": "P", "name": "Other Receivables"}, {"id": "S", "name": "Other Receivable"}]
    ids, problems = ida.resolve_id_accounts(chart, ["other_receivable"])
    assert ids == {"other_receivable": "P"} and problems == []
    ids, problems = ida.resolve_id_accounts(chart[1:], ["other_receivable"])
    assert ids == {"other_receivable": "S"} and problems == []
    ids, problems = ida.resolve_id_accounts(chart[:1] * 2, ["other_receivable"])
    assert problems and "more than one" in problems[0]


# ── Finance, 10–12 Dec 2026: Novartis → Sky Systems; USD at the MoF rate ─────
def test_novartis_books_to_salary_ctc_sky_systems():
    emp = {"name": "N", "employeeId": "N1", "costCentre": "Novartis", "grossSalary": 100, "netSalary": 100}
    journals, problems = ida.id_accrual_journals([emp])
    assert problems == []
    assert _by_name(journals[0]["lines"]) == {"Salary CTC - Sky Systems": ("debit", 100),
                                             "Accrued Salaries and Wages": ("credit", 100)}
    ids, problems = ida.resolve_id_accounts([], ["expense:novartis"])
    assert ids == {"expense:novartis": "3002805000010053022"} and problems == []


def _usd_person(**kw):
    # Salary advice: USD 1,000.00 gross, USD 100.00 PPh 21, USD 900.00 net, converted at 18,032.
    pay = 18_032.0
    return {"name": "U", "employeeId": "U1", "costCentre": "SUBEX", "payCurrency": "USD", "fxRate": pay,
            "grossSalary": 1000 * pay, "pph21": 100 * pay, "netSalary": 900 * pay, "payNet": 900.0, **kw}


def test_usd_journal_posts_at_the_mof_rate_with_the_salary_advice_amounts():
    journals, problems = ida.id_accrual_journals([_usd_person(journalFxRate=18_263.0)])
    assert problems == []
    j = journals[0]
    assert j["fx"] == 18_263.0                                     # the journal's exchange rate
    assert _by_name(j["lines"]) == {"Salary CTC - HSPL": ("debit", 1000.0),          # USD as the advice states
                                    "Income Tax Payable - PPH21": ("credit", 100.0),
                                    "Accrued Salaries and Wages": ("credit", 900.0)}
    # The pay file's USD sheet is already at the MoF rate: it serves for both.
    assert ida.id_accrual_journals([_usd_person()])[0][0]["fx"] == 18_032.0


def test_usd_accrual_and_payment_both_post_at_the_mof_rate(monkeypatch):
    posted = []
    _zoho(monkeypatch, posted)
    ents = [{"sheetName": "SUBEX", "employees": [_usd_person(journalFxRate=18_263.0)]}]
    asyncio.run(pc._auto_book_accruals(_case(ents), _DB()))
    asyncio.run(pc._auto_book_payment(_case(ents, payment_date="2026-10-01"), _DB()))
    assert [p["exchange_rate"] for p in posted] == [18_263.0, 18_263.0]
    assert posted[1]["line_items"][0]["amount"] == 900.0


# ── Finance, 10–11 Dec 2026: Non-Taxable Deduction types ──────────────────────
def _deducted(client, **split):
    total = sum(split.values())
    return {"name": "D", "employeeId": "D1", "costCentre": client, "grossSalary": 10_000_000,
            "nonTaxableDeduction": total, "nonTaxableDeductions": split, "netSalary": 10_000_000 - total}


def test_nontax_deductions_go_to_the_clients_own_accounts():
    lines, _c, problem = ida.id_person_lines(_deducted(
        "HUAWEI", immigration=100, transport=200, travel=300, laptop=400, other_receivable=500,
        accrued_salaries=600, salary_ctc=700, ee_bpjs=800))
    assert problem is None
    tot = {}
    for k, a, _l in lines:
        tot[k] = tot.get(k, 0) + a
    assert tot == {"expense:huawei": 10_000_000 - 700, "immigration:huawei": -100, "transport:huawei": -200,
                   "travel:huawei": -300, "laptop:huawei": -400, "other_receivable": -500, "ee_bpjs": -800,
                   "accrued_salaries": -(10_000_000 - 3600) - 600}
    ids, problems = ida.resolve_id_accounts([], [k for k in tot if ":" in k])
    assert problems == []
    assert ids["transport:huawei"] == "3002805000010047339"       # "… (Taxi/Grab) – Huawei"
    assert ids["laptop:huawei"] == "3002805000002700442"
    # "Other" (lost card) lowers the Salary CTC debit itself; no separate line.
    j = ida.id_accrual_journals([_deducted("HUAWEI", salary_ctc=700)])[0][0]
    assert _by_name(j["lines"])["Salary CTC - Huawei"] == ("debit", 10_000_000 - 700)


def test_huawei_ic_deductions_use_huaweis_accounts_but_their_own_salary_ctc():
    emp = {**_deducted("HUAWEI", immigration=100, salary_ctc=50), "isIC": True}
    keys = {k for k, _a, _l in ida.id_person_lines(emp)[0]}
    assert {"immigration:huawei", "expense:huawei ic"} <= keys


def test_client_account_missing_from_chart_is_refused():
    lines, _c, problem = ida.id_person_lines(_deducted("Link Net", immigration=100))
    assert problem is None
    ids, problems = ida.resolve_id_accounts([], [k for k, _a, _l in lines if k.startswith("immigration:")])
    assert problems == ["no Zoho account named 'Cost of Immigration - link net'"]


def test_usd_salary_overpayment_is_not_mistaken_for_the_net():
    pay = 18_032.0
    emp = _usd_person(nonTaxableDeduction=50 * pay, nonTaxableDeductions={"accrued_salaries": 50 * pay},
                      netSalary=850 * pay, payNet=850.0)
    j = ida.id_accrual_journals([emp])[0][0]
    assert _by_name(j["lines"])["Accrued Salaries and Wages"] == ("credit", 900.0)   # 850 net + 50 overpayment


def test_every_fixed_pthit_account_is_pinned():
    """The Zoho list endpoint hides sub-accounts, so a name lookup can find
    nothing and the whole accrual refuses (finance, 17 Dec: PTHIT journals
    could not be published). Every fixed account carries its ID."""
    assert all(ida.ID_ACCOUNT_IDS.values()), [k for k, v in ida.ID_ACCOUNT_IDS.items() if not v]


def test_mandiri_file_is_kopras_own_template_filled_in():
    """Kopra refused the re-saved template ("Invalid File Structure", 25 Dec
    2026): the file must keep Kopra's sheets, A–W headings, picklist and
    protection, with only the header and record cells written."""
    import io, zipfile, warnings
    import openpyxl
    from app.services import bank_files as bf
    rows = [{"method": "In-House", "accountNumber": "0700011032500", "currency": "IDR", "amount": 25142058.59,
             "name": "Ade & Co", "bankCode": "", "remark": "Hexa Dec26 Salary"},
            {"method": "Online", "accountNumber": "7951739210", "currency": "IDR", "amount": 1000,
             "name": "Hamed", "bankCode": "BSMDIDJA", "remark": "Hexa Dec26 Salary"}]
    data = bf.build_mandiri_bulk_xlsx(rows, "2026-12-31", bf.MANDIRI_IDR_DEBIT_ACCOUNT)
    z, t = zipfile.ZipFile(io.BytesIO(data)), zipfile.ZipFile(bf.MANDIRI_TEMPLATE_PATH)
    assert z.namelist() == t.namelist()
    assert [n for n in t.namelist() if z.read(n) != t.read(n)] == ["xl/worksheets/sheet1.xml", "xl/sharedStrings.xml"]
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        wb = openpyxl.load_workbook(io.BytesIO(data))
    ws = wb[bf.MANDIRI_SHEET]
    assert wb.sheetnames == ["INPUT TRANSACTION HERE", "List of Bank Codes", "Country Code", "Picklist"]
    assert ws["W16"].value == "Underlying Document Code"
    assert (ws["B14"].value, ws["C14"].value) == (20261231, "1240007373641")
    assert [c.value for c in ws[19]][:11] == [1, "In-House", "0700011032500", "IDR", 25142058.59, "Ade & Co",
                                             None, None, "OUR", None, "Hexa Dec26 Salary"]
    assert ws["H20"].value == "BSMDIDJA" and ws["B21"].value is None
    assert bf._validate_mandiri_bulk_xlsx(data, rows, "2026-12-31", bf.MANDIRI_IDR_DEBIT_ACCOUNT) == []


def test_kopra_rejections_are_routed_before_upload(entities):
    """Kopra's Dec 2026 result: Online over Rp 50M rejected ("ONLINE
    Threshold"), IDR into a USD account rejected, 9-digit BCA rejected.
    No BI FAST and no splitting (26 Dec 2026): Rp 50M or more to another
    bank goes on the manual list, like the other two."""
    import copy
    ents = copy.deepcopy(entities)
    emps = [e for ent in ents for e in ent["employees"]
            if (e.get("payCurrency") or "IDR").upper() == "IDR" and float(e.get("netSalary") or 0) > 0]
    big, usd, bca = emps[0], emps[1], emps[2]
    for e, bank, acct in ((big, "Bank BCA", "0358262697"), (usd, "Bank Mandiri", "1240009929739"),
                          (bca, "Bank BCA", "205434426")):
        e.update(bankName=bank, bankAccountNumber=acct, bankProblem="", bankCode="")
    big.update(netSalary=131_787_991.90, payNet=131_787_991.90)
    usd["bankCurrency"] = "USD"
    db = _DB()
    asyncio.run(bf.generate_and_store_bank_files_id(_case(ents, payment_date="2026-12-31"), db, "tester"))
    cd = db.updates[-1]["check_data"]
    manual = {m["name"]: m["reason"] for m in cd["manualPayments"]}
    assert "USD account" in manual[usd["name"]] and "BCA account has 9 digits" in manual[bca["name"]]
    _head, recs = _mandiri_records(base64.b64decode(cd["bankTxt"]["data"]))
    assert "Online limit" in manual[big["name"]] and big["name"] not in {r[4] for r in recs}
    assert {r[0] for r in recs} <= {"In-House", "Online"}
    assert all(r[0] == "In-House" or r[3] < bf.MANDIRI_ONLINE_MAX for r in recs)
    assert cd["crosscheck"]["ok"], cd["crosscheck"]
    assert not [i for i in cd["crosscheck"].get("issues", []) if i["code"].startswith("MANDIRI")]


# ── Partial posting (26 Dec 2026): clean consultants post, problem ones wait ──
def _untyped(entities):
    """The fixture's entities with Budi's row given a deduction of no kind."""
    import copy
    ents = copy.deepcopy(entities)
    budi = next(e for ent in ents for e in ent["employees"] if e["name"] == "Budi Santoso")
    budi["nonTaxableDeductionProblem"] = "Non-Taxable Deduction 120,000.00: no kind given. Write its kind …"
    return ents, budi


def test_accrual_holds_a_problem_consultant_and_posts_the_rest(monkeypatch, entities):
    posted = []
    _zoho(monkeypatch, posted)
    ents, budi = _untyped(entities)
    kase, db = _case(ents), _DB()
    first = asyncio.run(pc._auto_book_accruals(kase, db))
    assert not first["success"] and first["posted"] == 7, first
    assert [(h["name"], h["fix"], h["key"]) for h in first["held"]] == [("Budi Santoso", "kind", h["key"])
                                                                         for h in first["held"]]
    assert "1 consultant(s) held" in first["error"] and "7 of 8" in first["error"]
    assert all("Budi Santoso" not in p["notes"] for p in posted)

    # Finance supplies the kind; Retry posts Budi alone — nobody twice.
    budi["nonTaxableDeductionProblem"] = ""
    second = asyncio.run(pc._auto_book_accruals(kase, db))
    assert second["success"] and second["posted"] == 8 and second["posted_now"] == 1, second
    refs = [p["reference_number"] for p in posted]
    assert len(refs) == len(set(refs)) == 8 and "Budi Santoso" in posted[-1]["notes"]


def test_consultants_sharing_a_ktp_are_held_not_everyone(monkeypatch, entities):
    import copy
    posted = []
    _zoho(monkeypatch, posted)
    ents = copy.deepcopy(entities)
    rows = [e for ent in ents for e in ent["employees"] if e["name"] in ("Budi Santoso", "Riza Example")]
    rows[1]["employeeId"] = rows[0]["employeeId"]
    res = asyncio.run(pc._auto_book_accruals(_case(ents), _DB()))
    assert not res["success"] and res["posted"] == 6
    assert sorted(h["name"] for h in res["held"]) == ["Budi Santoso", "Riza Example"]
    assert all(h["fix"] is None for h in res["held"])          # only a corrected file fixes a KTP


def test_revenue_holds_leavers_without_billing_and_tops_up_later(monkeypatch):
    posted = []
    _zoho(monkeypatch, posted)
    a = _billed("HUAWEI", 1_000_000, endDate="2026-09-30", employeeId="A1")
    b = {**_billed("HUAWEI", 0, endDate="2026-09-30", employeeId="B1"), "name": "Bee"}
    kase = _case([{"sheetName": "x", "employees": [a, b, _billed("HUAWEI", 9, employeeId="C1")]}])
    first = asyncio.run(pc._auto_book_revenue_accrual(kase, None))
    assert not first["success"] and first["posted"] == 1 and first["total"] == 1_000_000, first
    assert [(h["name"], h["fix"]) for h in first["held"]] == [("Bee", "billing")]
    assert first["posted_people"] == ["A1|HUAWEI person"]
    ref = posted[0]["reference_number"]

    b["totalBilling"] = 250_000
    again = asyncio.run(pc._auto_book_revenue_accrual(kase, None, set(first["posted_clients"]),
                                                      set(first["posted_people"])))
    assert again["success"] and again["posted"] == 1 and again["total"] == 250_000, again
    top = posted[-1]
    assert top["line_items"][0]["amount"] == 250_000 and top["reference_number"].startswith(ref + "-")
    assert "held earlier" in top["notes"]
    done = asyncio.run(pc._auto_book_revenue_accrual(
        kase, None, {"HUAWEI"}, set(first["posted_people"]) | set(again["posted_people"])))
    assert done["success"] and done["posted"] == 0 and len(posted) == 2


def test_a_whole_file_without_billing_is_held_not_skipped(monkeypatch):
    posted = []
    _zoho(monkeypatch, posted)
    kase = _case([{"sheetName": "x", "employees": [_billed("HUAWEI", 0, endDate="2026-09-30")]}])
    res = asyncio.run(pc._auto_book_revenue_accrual(kase, None))
    assert not res["success"] and not res.get("not_applicable") and len(res["held"]) == 1 and posted == []


def test_revenue_posted_before_people_were_recorded_stays_complete(monkeypatch):
    posted = []
    _zoho(monkeypatch, posted)
    kase = _case([{"sheetName": "x", "employees": [_billed("HUAWEI", 1_000_000, endDate="2026-09-30")]}])
    res = asyncio.run(pc._auto_book_revenue_accrual(kase, None, {"HUAWEI"}, set()))
    assert res["success"] and res["posted"] == 0 and posted == []


def test_payment_waits_for_a_held_accrual(monkeypatch, entities):
    posted = []
    _zoho(monkeypatch, posted)
    ents, budi = _untyped(entities)
    kase, db = _case(ents, payment_date="2026-10-01"), _DB()
    asyncio.run(pc._auto_book_accruals(kase, db))
    pay = asyncio.run(pc._auto_book_payment(kase, db))
    assert not pay["success"] and pay["waiting"] == ["Budi Santoso"], pay
    assert "held until their accrual posts" in pay["error"]
    assert not any(p["reference_number"].startswith("PMT-") and "Budi" in p["notes"] for p in posted)
    assert not any(u.get("status") == "zoho_posted" for u in db.updates)

    budi["nonTaxableDeductionProblem"] = ""
    asyncio.run(pc._auto_book_accruals(kase, db))
    pay2 = asyncio.run(pc._auto_book_payment(kase, db))
    assert pay2["success"], pay2
    pmts = [p["reference_number"] for p in posted if p["reference_number"].startswith("PMT-")]
    assert len(pmts) == len(set(pmts))                         # nobody paid twice in Zoho
    assert any(u.get("status") == "zoho_posted" for u in db.updates)


class _HeldDB:
    def __init__(self, kase, logs):
        self.kase, self.logs, self.updates, self.audit, self._t = kase, logs, [], [], None
    def from_(self, t):
        self._t = t
        return self
    def select(self, *_a, **_k):
        return self
    def eq(self, *_a):
        return self
    def order(self, *_a):
        return self
    def single(self):
        return self
    def update(self, p):
        self.updates.append(p)
        self.kase.update(p)
        return self
    def insert(self, p):
        self.audit.append(p)
        return self
    def execute(self):
        data = self.logs if self._t == "payroll_audit_log" else self.kase
        return type("R", (), {"data": data})()


def test_finance_supplies_kind_and_billing_for_held_consultants(monkeypatch):
    emp_a = {"name": "Ana", "costCentre": "HUAWEI", "nonTaxableDeduction": 120_000,
             "nonTaxableDeductionProblem": "Non-Taxable Deduction 120,000.00: no kind given."}
    emp_b = {"name": "Bee", "costCentre": "HUAWEI", "totalBilling": 0}
    kase = {"id": "c1", "entity": "PTHIT", "type": "CSI", "period": "202612-EOM",
            "parsed_data": {"entities": [{"employees": [emp_a, emp_b]}]}}
    logs = [{"event_type": "ZOHO_ACCRUAL_AUTO", "metadata": {"success": False, "held": [
                {"key": "e0_0", "name": "Ana", "client": "HUAWEI", "reason": "Ana: no kind", "fix": "kind",
                 "amount": 120_000}]}},
            {"event_type": "ZOHO_REVENUE_ACCRUAL", "metadata": {"success": False, "held": [
                {"key": "e0_1", "name": "Bee", "client": "HUAWEI", "reason": "no Total Billing", "fix": "billing"}]}}]
    rows = pc._id_held_rows(kase, logs)
    assert [(r["name"], r["stage"], r["ready"]) for r in rows] == [
        ("Ana", "Salary accrual", False), ("Bee", "Revenue accrual", False)]

    db = _HeldDB(kase, logs)
    monkeypatch.setattr(pc, "get_db", lambda: db)
    who = {"role": "finance", "name": "Fin", "id": "u1"}
    monkeypatch.setattr(pc, "get_current_user", lambda _r: who)
    async def refresh(*_a, **_k):
        return pc.HTMLResponse("ok")
    monkeypatch.setattr(pc, "_refresh_detail", refresh)

    class Req:
        def __init__(self, form):
            self._form, self.headers, self.client = form, {}, None
        async def form(self):
            return self._form
    resp = asyncio.run(pc.fix_held("c1", Req({"kind_e0_0": "Laptop rental", "billing_e0_1": "1,250,000"})))
    assert bytes(resp.body) == b"ok"
    assert emp_a["nonTaxableDeductions"] == {"laptop": 120_000} and not emp_a["nonTaxableDeductionProblem"]
    assert emp_b["totalBilling"] == 1_250_000
    log = next(a for a in db.audit if a.get("event_type") == "HELD_CONSULTANT_FIXED")
    assert [c["field"] for c in log["metadata"]["changes"]] == ["Non-Taxable Deduction Type", "Total Billing"]
    assert all(r["ready"] for r in pc._id_held_rows(kase, logs))

    # A kind not on finance's list is refused; the preparer can't fix at all.
    emp_a["nonTaxableDeductionProblem"] = "x"
    resp = asyncio.run(pc.fix_held("c1", Req({"kind_e0_0": "Snacks"})))
    assert b"not on finance" in bytes(resp.body) and emp_a["nonTaxableDeductionProblem"] == "x"
    who["role"] = "arranger"
    resp = asyncio.run(pc.fix_held("c1", Req({"kind_e0_0": "Travel"})))
    assert b"not the preparer" in bytes(resp.body)


def test_revenue_accrual_is_off_for_pthit(monkeypatch, entities):
    """Praphulla, 26 Dec 2026: no PTHIT revenue accrual for now — APEX posts
    cost of sales only, and a missing Total Billing is not flagged."""
    monkeypatch.setattr(pc, "ID_REVENUE_ACCRUAL_ON", False)
    posted = []
    _zoho(monkeypatch, posted)
    kase = _case([{"sheetName": "x", "employees": [_billed("HUAWEI", 0, endDate="2026-09-30"),
                                                   _billed("Ericsson", 300_000)]}])
    res = asyncio.run(pc._auto_book_revenue_accrual(kase, None))
    assert res["success"] and res["not_applicable"] and "off" in res["note"] and posted == []
    chk = pc._build_check_data([{"sheetName": "x", "employees": [_billed("Ericsson", 0)]}], None,
                               currency="IDR", country="ID")
    assert "MISSING_BILLING" not in {f["code"] for f in chk["flags"]}


def test_contact_creation_stops_at_the_time_limit_and_retry_reuses_them(monkeypatch, entities):
    """26 Dec 2026: the first Huawei run spent its whole request creating
    ~300 Zoho contacts and was cut off with no result. Contacts now share the
    time budget; a retry reuses the ones created and then posts."""
    posted, made = [], {}
    _zoho(monkeypatch, posted)
    async def contacts(_org):
        return dict(made)
    async def create_contact(_org, name, _kind):
        made[name.lower()] = "C-" + name
        return "C-" + name
    monkeypatch.setattr(pc, "fetch_contacts", contacts)
    monkeypatch.setattr(pc, "create_contact", create_contact)
    clock = iter(range(0, 100_000, 100))               # each step "100 s"
    monkeypatch.setattr(pc.time, "monotonic", lambda: next(clock))
    kase, db = _case(entities), _DB()
    first = asyncio.run(pc._auto_book_accruals(kase, db))
    assert not first["success"] and "press Retry" in first["error"] and posted == [], first
    assert 0 < len(made) < 8
    clock = iter(range(0, 100_000, 1))
    monkeypatch.setattr(pc.time, "monotonic", lambda: next(clock))
    second = asyncio.run(pc._auto_book_accruals(kase, db))
    assert second["success"] and second["posted"] == 8 and len(made) == 8


def test_a_stopped_attempt_offers_retry():
    from datetime import datetime, timezone
    now = datetime(2026, 12, 26, 11, 10, tzinfo=timezone.utc)
    started = [{"event_type": "ZOHO_ACCRUAL_STARTED", "created_at": "2026-12-26T10:57:29+00:00"}]
    assert pc._accrual_stalled(started, now)
    assert not pc._accrual_stalled([{**started[0], "created_at": "2026-12-26T11:08:00+00:00"}], now)
    assert not pc._accrual_stalled(started + [{"event_type": "ZOHO_ACCRUAL_AUTO"}], now)



def test_pay_by_hand_list_keeps_people_out_of_the_bulk_file(monkeypatch, entities):
    """Finance's pay-by-hand list for the month wins over good bank details
    (26 Dec 2026); other months are not affected."""
    monkeypatch.setattr(bf, "MANDIRI_PAY_BY_HAND", {"202609": {"budi  SANTOSO"}})
    db = _DB()
    asyncio.run(bf.generate_and_store_bank_files_id(_case(entities, payment_date="2026-10-01"), db, "tester"))
    cd = db.updates[-1]["check_data"]
    manual = {m["name"]: m["reason"] for m in cd["manualPayments"]}
    assert "pay-by-hand" in manual["Budi Santoso"]
    _head, recs = _mandiri_records(base64.b64decode(cd["bankTxt"]["data"]))
    assert "Budi Santoso" not in {r[4] for r in recs} and cd["crosscheck"]["ok"]
    db = _DB()
    asyncio.run(bf.generate_and_store_bank_files_id(_case(entities, period="202610-EOM", payment_date="2026-11-01"),
                                                    db, "tester"))
    assert "Budi Santoso" not in {m["name"] for m in db.updates[-1]["check_data"]["manualPayments"]}


def test_pay_by_hand_list_is_read_from_the_environment(monkeypatch):
    monkeypatch.setattr(bf, "MANDIRI_PAY_BY_HAND", None)
    monkeypatch.setenv("MANDIRI_PAY_BY_HAND", '{"202612": ["Ana  Example"]}')
    assert bf._pay_by_hand("202612-EOM", "ana example") and not bf._pay_by_hand("202701", "Ana Example")
    monkeypatch.delenv("MANDIRI_PAY_BY_HAND")
    assert not bf._pay_by_hand("202612", "Ana Example")
    monkeypatch.setenv("MANDIRI_PAY_BY_HAND", "{not json")
    with pytest.raises(ValueError, match="not valid JSON"):
        bf._pay_by_hand("202612", "x")


def test_pph21_under_deduction_kind_credits_pph21_payable():
    """28 Dec 2026: PPh 21 under-deducted earlier and recovered in this payroll
    is a Non-Taxable Deduction kind that credits Income Tax Payable - PPH21."""
    from app.services.parser import parse_id_deduction_kinds
    for kind in ("Under deducted PPh21", "PPh21 under deduction", "PPh21"):
        assert parse_id_deduction_kinds(kind, "", 294_625) == ({"pph21": 294_625}, "")
    split, problem = parse_id_deduction_kinds("", "Under deducted PPh21: 294,625", 294_625)
    assert (split, problem) == ({"pph21": 294_625}, "")
    emp = {"name": "Ana", "costCentre": "SUBEX", "grossSalary": 1_000_000, "pph21": 50_000,
           "nonTaxableDeduction": 20_000, "nonTaxableDeductions": {"pph21": 20_000},
           "netSalary": 930_000, "ctcHexa": 1_000_000}
    from app.services import id_accounting
    lines, _neg, problem = id_accounting.id_person_lines(emp)
    assert problem is None
    pph = [a for k, a, _l in lines if k == "pph21"]
    assert sorted(pph) == [-50_000, -20_000]                # both credit Income Tax Payable - PPH21


def test_usd_salaries_get_their_own_mandiri_bulk_file(monkeypatch, entities):
    """28 Dec 2026: USD payees go in a separate Kopra file, debited from
    Bank_Mandiri_USD, In-House, in USD — once its account number is set."""
    monkeypatch.setenv("MANDIRI_USD_DEBIT_ACCOUNT", "1240012343658")
    import copy
    entities = copy.deepcopy(entities)
    usd_accts = iter(["1240009929739", "1240009922874"])     # the sample's own are 14 digits
    for e in entities:
        for p in e["employees"]:
            if p.get("payCurrency") == "USD":
                p["bankAccountNumber"] = next(usd_accts)
    db = _DB()
    kase = _case(entities, payment_date="2026-10-01")
    asyncio.run(bf.get_bank_file_generator("ID")(kase, db, "tester"))
    cd = db.updates[-1]["check_data"]
    assert cd["crosscheck"]["ok"], cd["crosscheck"]
    assert cd["manualPayments"] == []
    head, recs = _mandiri_records(base64.b64decode(cd["bankTxt"]["data"]))
    assert {r[2] for r in recs} == {"IDR"}
    assert cd["bankTxtUsd"]["name"] == "PTHIT_Mandiri_Bulk_USD_01102026.xlsx"
    head, recs = _mandiri_records(base64.b64decode(cd["bankTxtUsd"]["data"]))
    assert head == (20261001, "1240012343658")
    by_name = {r[4]: r for r in recs}
    assert set(by_name) == {"Bikash Example", "Reshma Example"}
    assert by_name["Bikash Example"][:3] == ["In-House", by_name["Bikash Example"][1], "USD"]
    assert by_name["Bikash Example"][3] == round(3000 - 578 - 60 - 120000 / FX, 2)
    wb = openpyxl.load_workbook(io.BytesIO(base64.b64decode(db.updates[-1]["bank_file_data"])))
    assert wb.sheetnames == ["Mandiri Upload (IDR)", "Mandiri Upload (USD)", "Manual Payments"]

    monkeypatch.setenv("MANDIRI_USD_DEBIT_ACCOUNT", "1240007373641")   # the IDR account: refused
    with pytest.raises(ValueError, match="3658"):
        asyncio.run(bf.get_bank_file_generator("ID")(kase, _DB(), "tester"))


def test_sighting_table_shows_usd_payees_in_usd():
    """28 Dec 2026: Step 2 shows a USD payee's salary-advice USD figures
    (and the Rp equivalent), not only Rp."""
    emp = {"employeeId": "Z1", "name": "Bikash", "costCentre": "SUBEX", "payCurrency": "USD", "fxRate": 18430.0,
           "grossSalary": 55_290_000.0, "netSalary": 47_537_973.4, "payNet": 2579.38, "ctcHexa": 58_114_296.0}
    idr = {"employeeId": "I1", "name": "Ika", "costCentre": "SUBEX", "grossSalary": 1_000_000.0,
           "netSalary": 900_000.0, "ctcHexa": 1_100_000.0}
    ct = pc._csi_table({"parsed_data": {"entities": [{"sheetName": "S", "employees": [emp, idr]}]}}, {}, [])
    usd, plain = ct["rows"]
    assert (usd["usd"], usd["usdGross"], usd["usdNet"], usd["usdCtc"]) == (True, 3000.0, 2579.38, 3153.24)
    assert "usd" not in plain
    assert (ct["totals"]["usdNet"], ct["totals"]["usdCount"], ct["totals"]["net"]) == (2579.38, 1, 48_437_973.4)


def test_deduction_kind_read_from_a_note_cell():
    """28 Dec 2026: with nothing in Type or Remarks, a note cell in the row
    that names one kind (e.g. BI 'Under deducted PPh21 in Jan & Feb26...')
    gives the kind. 'Other' is never read from a note; two kinds → held."""
    from app.services.parser import parse_id_deduction_kinds as kinds
    note = "Under deducted PPh21 in Jan & Feb26, deducted in Dec26 payroll"
    assert kinds("", "Monthly Tax will be borne by employee", 362_843, ["Ok", "Insurance", note]) == ({"pph21": 362_843}, "")
    assert kinds("", "", 100, ["Laptop rental for Dec"]) == ({"laptop": 100}, "")
    assert kinds("", "", 100, ["Other costs"])[0] == {}                     # the catch-all is not read from notes
    assert kinds("", "", 100, ["Ok", "Rounding"])[0] == {}
    assert kinds("", "", 100, [note, "Travel to site"])[0] == {}             # two kinds: not guessed
    assert kinds("Travel", "", 100, [note]) == ({"travel": 100}, "")       # the Type column wins


def test_pph21_catch_up_borne_by_company_is_expensed():
    """28 Dec 2026: tax borne by the company and the Net Transfer not reduced
    by the PPh 21 catch-up → DR Salary CTC / CR PPh 21 payable for it."""
    from app.services import id_accounting
    base = {"name": "Usep", "costCentre": "SUBEX", "grossSalary": 1_000_000, "pph21": 50_000,
            "bpjsTkEmployee": 20_000, "nonTaxableDeduction": 30_000, "nonTaxableDeductions": {"pph21": 30_000},
            "netSalary": 930_000, "remarks": "Monthly Tax & BPJS will be borne by company"}
    lines, _c, problem = id_accounting.id_person_lines(base)
    assert problem is None
    assert [a for k, a, _l in lines if k.startswith("expense:")] == [1_030_000]
    assert sorted(a for k, a, _l in lines if k == "pph21") == [-50_000, -30_000]
    assert round(sum(a for _k, a, _l in lines), 2) == 0
    # Tax borne by the employee (only BPJS by the company): still held.
    emp = {**base, "remarks": "Monthly Tax will be borne by employee but BPJS borne by company"}
    assert "Net Transfer differs" in id_accounting.id_person_lines(emp)[2]
    # A net that is off by anything else is still held.
    assert "Net Transfer differs" in id_accounting.id_person_lines({**base, "netSalary": 920_000})[2]
