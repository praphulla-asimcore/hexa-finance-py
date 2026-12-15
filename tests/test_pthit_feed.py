"""PTHIT (Indonesia) runs from the HexaFlow CSI feed — Lohan's field list and
sample payloads (2026-11-27). A feed case must book exactly like an uploaded
pay file: same employee fields, same journals, same Mandiri file.
Run: python -m pytest tests/test_pthit_feed.py
"""
import asyncio
import base64
import copy

import pytest
from fastapi.testclient import TestClient

from app.main import app
import app.routers.ingest as ingest
from app.routers import payroll_cases as pc
from app.services import bank_files as bf
from app.services import id_accounting as ida
from app.services.hexaflow_finance_profiles import _extract_record
from app.services.pthit_feed import employee_from_feed

from test_ingest import API_KEY, FakeAsyncClient, FakeConn, FakeDBState, FakePgClient
from test_pthit import _DB, _mandiri_records, _zoho


# Lohan's sample consultant, verbatim.
SAMPLE = {
    "consultant_id": "HEX-0000", "name": "Test Consultant", "cost_centre": "E2E Indonesia Client",
    "engagement_type": "employee", "contract_type": "Fixed-Term", "pay_group": "MAIN",
    "pay_currency": "IDR", "pay_fx_rate": None, "pay_fx_rate_source": None,
    "basic": "9000000.00", "gross": "10600000.00", "claims": "0.00", "net_salary": "9813110.00",
    "pay_components": [
        {"code": "BASIC", "label": "Basic salary", "kind": "earning", "taxable": True, "amount": "9000000.00"},
        {"code": "ALLOWANCE", "label": "Allowances", "kind": "earning", "taxable": True, "amount": "1600000.00"},
        {"code": "OVERTIME", "label": "Overtime", "kind": "earning", "taxable": True, "amount": "0.00"},
        {"code": "ADVANCE_RECOVERY", "label": "Advance deduction", "kind": "deduction", "taxable": False,
         "amount": "0.00"},
    ],
    "statutory": [
        {"code": "JHT", "label": "BPJS TK JHT", "employee": "200000.00", "employer": "370000.00"},
        {"code": "JP", "label": "BPJS TK JP", "employee": "100000.00", "employer": "200000.00"},
        {"code": "JKK", "label": "BPJS TK JKK", "employee": "0.00", "employer": "24000.00"},
        {"code": "JKM", "label": "BPJS TK JKM", "employee": "0.00", "employer": "30000.00"},
        {"code": "BPJS_KES", "label": "BPJS Kesehatan", "employee": "100000.00", "employer": "400000.00"},
        {"code": "PPH21", "label": "PPh 21", "employee": "386890.00", "employer": "0.00"},
    ],
    "ctc_hexa": "11624000.00", "ctc_client": "11624000.00", "total_billing": "11972720.00",
    "tax_on_billing": "1316999.00", "invoice_total": "13289719.00", "documents": [],
}


def _run(consultants, run_ref="HEXA-CSI:2026-11:EOM:PTHIT:run-1"):
    return {
        "run_ref": run_ref, "hexaflow_csi_run_id": "run-1", "period_month": "2026-11",
        "cycle_code": "EOM", "entity": "PTHIT", "country": "ID", "currency": "IDR",
        "generated_by": "HexaFlow", "generated_at": "2026-11-27T00:00:00Z",
        "totals": {"invoice_total": "11972720.00", "net_salary_total": "9813110.00",
                   "pph21_total": "386890.00", "gp_total": "348720.00",
                   "tax_on_billing_total": "1316999.00", "invoice_total_incl_tax": "13289719.00"},
        "consultants": consultants,
    }


def _person(**over):
    c = copy.deepcopy(SAMPLE)
    c.update(over)
    return c


@pytest.fixture
def state():
    return FakeDBState()


@pytest.fixture
def client(monkeypatch, state):
    async def no_pull(*_a, **_k):
        return None
    monkeypatch.setattr(ingest, "APEX_INGEST_API_KEY", API_KEY)
    monkeypatch.setattr(ingest, "DATABASE_URL", "postgresql://test")
    monkeypatch.setattr(ingest, "get_db", lambda: FakePgClient(state))
    monkeypatch.setattr(ingest.psycopg, "connect", lambda *a, **k: FakeConn(state))
    monkeypatch.setattr(ingest.httpx, "AsyncClient", FakeAsyncClient)
    monkeypatch.setattr(ingest, "pull_finance_profiles", no_pull)
    return TestClient(app)


def _post(client, body):
    return client.post("/api/apex/ingest", json=body, headers={"x-api-key": API_KEY})


# ── Mapping ───────────────────────────────────────────────────────────────────
def test_lohans_sample_maps_onto_the_pay_file_fields():
    emp, problems = employee_from_feed(SAMPLE, 0)
    assert problems == []
    assert emp["pph21"] == emp["mtd"] == 386_890
    assert (emp["bpjsTkEmployee"], emp["bpjsTkEmployer"]) == (300_000, 624_000)   # JHT+JP, +JKK+JKM
    assert (emp["bpjsKesEmployee"], emp["bpjsKesEmployer"]) == (100_000, 400_000)
    assert emp["ctcHexa"] == 11_624_000            # = HexaFlow's own ctc_hexa
    assert emp["netSalary"] == emp["payNet"] == 9_813_110 and emp["payCurrency"] == "IDR"
    assert emp["basicSalary"] == 9_000_000 and emp["allowance"] == 1_600_000
    assert emp["costCentre"] == "E2E Indonesia Client" and emp["isIC"] is False
    lines, carried, problem = ida.id_person_lines(emp)
    assert problem is None and carried == 0       # the row balances: net = gross − PPh21 − EE BPJS


def test_ingest_accepts_the_sample_and_groups_by_client(client, state):
    other = _person(consultant_id="HEX-0001", name="Second", cost_centre="Huawei",
                    engagement_type="independent_consultant", pay_group="IC", end_date="2027-06-30")
    r = _post(client, _run([SAMPLE, other]))
    assert r.status_code == 201, r.json()
    pd = state.last_parsed
    assert [e["sheetName"] for e in pd["entities"]] == ["E2E Indonesia Client", "Huawei"]
    assert pd["totals"]["pph21_total"] == "386890.00"
    people = [e for ent in pd["entities"] for e in ent["employees"]]
    journals, problems = ida.id_accrual_journals(people)
    assert problems == []
    ic = next(j for j in journals if j["person"])
    assert ic["lines"][0][0] == "expense:huawei ic"   # IC from engagement_type, not the Status text
    chk = pc._build_check_data(pd["entities"], None, currency="IDR", country="ID")
    assert not [f for f in chk["flags"] if f["code"] == "CANNOT_ACCRUE"]


@pytest.mark.parametrize("change, expect", [
    ({"statutory": [{"code": "BPJS_XX", "employee": "1", "employer": "1"}]}, "unknown code 'BPJS_XX'"),
    ({"pay_components": [{"code": "MYSTERY", "amount": "5.00"}]}, "unknown code 'MYSTERY'"),
    ({"net_salary": "abc"}, "is not an amount"),
    ({"cost_centre": ""}, "no cost_centre"),
    ({"pay_currency": "SGD"}, "IDR or USD only"),
    ({"pay_currency": None, "pay_group": "USD"}, "would pay them in IDR"),
    ({"pay_currency": "USD"}, "no pay_fx_rate"),
    ({"claims": "50000.00"}, "no PTHIT account for claims"),
])
def test_runs_apex_cannot_book_are_refused_before_storing(client, state, change, expect):
    r = _post(client, _run([_person(**change)]))
    assert r.status_code == 422
    body = r.json()
    assert body["error_code"] == "PTHIT_FEED_INVALID"
    assert any(expect in e for e in body["errors"]), body["errors"]
    assert state.cases == []


def test_usd_consultant_books_usd_net_at_the_rate():
    fx = 16_000.0
    usd = _person(pay_currency="USD", pay_group="USD", pay_fx_rate="16000.0000", tax_fx_rate="16250.0000",
                  net_salary_pay_currency="613.32", net_salary="9813110.00")
    emp, problems = employee_from_feed(usd, 0)
    assert problems == []
    assert emp["payNet"] == 613.32 and emp["netSalary"] == round(613.32 * fx, 2) and emp["fxRate"] == fx
    assert emp["journalFxRate"] == 16_250.0
    assert ida.id_person_lines(emp)[2] is None   # within half a US cent of the parts
    journals, problems = ida.id_accrual_journals([emp])
    assert problems == [] and journals[0]["fx"] == 16_250.0     # posted at the Minister of Finance rate

    _emp, problems = employee_from_feed({**usd, "net_salary_pay_currency": "700.00"}, 0)
    assert any("disagree" in p for p in problems)


def test_usd_consultant_without_tax_fx_rate_refuses_the_run():
    usd = _person(pay_currency="USD", pay_group="USD", pay_fx_rate="16000.0000",
                  net_salary_pay_currency="613.32", net_salary="9813110.00")
    _emp, problems = employee_from_feed(usd, 0)
    assert any("no tax_fx_rate" in p for p in problems)
    assert employee_from_feed(SAMPLE, 0)[0]["journalFxRate"] is None     # IDR people need none


def test_merged_bpjs_tk_accepted_but_not_together_with_its_parts():
    merged = _person(statutory=[s for s in SAMPLE["statutory"] if s["code"] not in ("JHT", "JP", "JKK", "JKM")]
                     + [{"code": "BPJS_TK", "employee": "300000.00", "employer": "624000.00"}])
    emp, problems = employee_from_feed(merged, 0)
    assert problems == [] and emp["bpjsTkEmployer"] == 624_000
    both = _person(statutory=SAMPLE["statutory"] + [{"code": "BPJS_TK", "employee": "1", "employer": "1"}])
    assert any("both the merged" in p for p in employee_from_feed(both, 0)[1])


def test_company_borne_tax_counted_once_or_refused():
    """Tax on the employer side: fine when it was grossed up into gross
    (TAX_BORNE), refused when it wasn't — never booked twice or guessed."""
    tax = 386_890
    borne = _person(statutory=[s if s["code"] != "PPH21" else
                               {"code": "PPH21", "employee": "0.00", "employer": f"{tax}.00"}
                               for s in SAMPLE["statutory"]])
    emp, _ = employee_from_feed(borne, 0)
    assert emp["pph21"] == tax and ida.id_person_lines(emp)[2] is None   # gross already net of it

    not_grossed = {**borne, "net_salary": f"{9_813_110 + tax}.00"}
    emp, _ = employee_from_feed(not_grossed, 0)
    assert "Net Transfer differs" in ida.id_person_lines(emp)[2]


# ── Finance profile and the Mandiri file ──────────────────────────────────────
def test_flat_pthit_finance_profile_is_read():
    rec = _extract_record({"employee_id": "HEX-0000", "name": "Test Consultant", "id_type": "KTP",
                           "id_number": "3171000000001234", "bank_name": "Bank Central Asia",
                           "bank_code": "CENAIDJA", "bank_account_number": "0123457890",
                           "tin": "000000005000"})
    assert (rec["bank_name"], rec["bank_code"], rec["bank_account_number"]) == \
        ("Bank Central Asia", "CENAIDJA", "0123457890")
    assert rec["id_type"] == "KTP" and rec["tin_number"] == "000000005000"
    nested = _extract_record({"employee_id": "X", "bank": {"bank_name": "Maybank", "bank_account_number": "1"}})
    assert nested["bank_name"] == "Maybank"


class _ProfileDB(_DB):
    def __init__(self, profiles):
        super().__init__()
        self.profiles, self._table = profiles, None
    def from_(self, t):
        self._table = t
        return self
    def execute(self):
        data = self.profiles if self._table == "consultant_finance_profiles" else []
        return type("R", (), {"data": data})()


def test_feed_case_bank_file_uses_finance_profiles(monkeypatch):
    people = []
    for i, (name, bank) in enumerate([("Mandiri Holder", "Bank Mandiri"), ("BCA Holder", "Bank Central Asia"),
                                      ("Masked Holder", "Bank Central Asia"), ("Odd Code", "Bank XYZ")]):
        emp, _ = employee_from_feed(_person(consultant_id=f"HEX-{i}", name=name), i)
        people.append(emp)
    profiles = [
        {"employee_id": "HEX-0", "bank_name": "Bank Mandiri", "bank_account_number": "1310002229633", "bank_code": ""},
        # Leading zero kept: the account is text end to end.
        {"employee_id": "HEX-1", "bank_name": "Bank Central Asia", "bank_account_number": "0123457890",
         "bank_code": "CENAIDJA"},
        {"employee_id": "HEX-2", "bank_name": "Bank Central Asia", "bank_account_number": "******7890",
         "bank_code": "CENAIDJA"},
        {"employee_id": "HEX-3", "bank_name": "Bank XYZ", "bank_account_number": "998877", "bank_code": "NOTREAL1"},
    ]
    kase = {"id": "case-0000feed", "type": "CSI", "entity": "PTHIT", "period": "202611-EOM",
            "reference": "HEXA-CSI:2026-11:EOM:PTHIT:run-1", "payment_date": "2026-11-28",
            "parsed_data": {"source": "APEX_CSI_GENERATOR",
                            "entities": [{"sheetName": "E2E Indonesia Client", "employees": people}]}}
    db = _ProfileDB(profiles)
    asyncio.run(bf.generate_and_store_bank_files_id(kase, db, "tester"))
    cd = db.updates[-1]["check_data"]
    assert cd["crosscheck"]["ok"], cd["crosscheck"]
    _head, recs = _mandiri_records(base64.b64decode(cd["bankTxt"]["data"]))
    by_name = {r[4]: r for r in recs}
    assert set(by_name) == {"Mandiri Holder", "BCA Holder"}
    assert by_name["Mandiri Holder"][0] == "In-House"
    assert by_name["BCA Holder"][:2] == ["Online", "0123457890"] and by_name["BCA Holder"][6] == "CENAIDJA"
    reasons = {m["name"]: m["reason"] for m in cd["manualPayments"]}
    assert "masked" in reasons["Masked Holder"]
    assert "NOTREAL1 is not on Mandiri's list" in reasons["Odd Code"]


def test_prior_accrual_setoff_is_read_from_the_feed():
    emp, problems = employee_from_feed(_person(cost_centre="Huawei", end_date=None, prior_accrual_setoff={
        "accrual_month": "2026-10", "eoc": "5000000.00", "leave_encashment": "1000000.00"}), 0)
    assert problems == []
    assert emp["priorAccrualSetoff"] == {"accrualMonth": "2026-10", "eoc": 5_000_000, "leaveEncashment": 1_000_000}
    got = {k: a for k, a, _l in ida.id_person_lines(emp)[0]}
    assert got["huawei_eoc_accrued"] == 5_000_000 and got["huawei_leave_accrued"] == 1_000_000
    assert got["expense:huawei"] == 11_624_000 - 6_000_000
    assert employee_from_feed(SAMPLE, 0)[0]["priorAccrualSetoff"] is None


def test_bad_prior_accrual_setoff_refuses_the_run():
    for bad, why in (({"eoc": "5"}, "no accrual_month"), ({"accrual_month": "2026-10", "eoc": "-5"}, "negative"),
                     ({"accrual_month": "2026-10", "eoc": "x"}, "not an amount"), ("5", "must be an object")):
        _emp, problems = employee_from_feed(_person(cost_centre="Huawei", prior_accrual_setoff=bad), 0)
        assert any(why in p for p in problems), (bad, problems)


# ── Non-Taxable Deduction types (finance's list, Dec 2026) ────────────────────
def _with_deductions(*items):
    c = _person(cost_centre="Huawei", end_date=None)
    c["pay_components"] = c["pay_components"] + [
        {"code": "NONTAX_DEDUCTION", "amount": a, **({"type": t} if t is not None else {})} for t, a in items]
    c["net_salary"] = f"{9_813_110 - sum(float(a) for _t, a in items):.2f}"
    return c


def test_nontax_deduction_types_go_to_their_own_accounts():
    emp, problems = employee_from_feed(_with_deductions(("Bluebird car", "100000"), ("BPJS_FAMILY", "50000"),
                                                        ("Garuda travel", "30000"), (None, "20000")), 0)
    assert problems == []
    assert emp["nonTaxableDeduction"] == 200_000
    assert emp["nonTaxableDeductions"] == {"transport": 100_000, "ee_bpjs": 50_000,
                                           "travel": 30_000, "kitas_advance": 20_000}
    lines, _c, problem = ida.id_person_lines(emp)
    assert problem is None
    tot = {}
    for k, a, _l in lines:
        tot[k] = tot.get(k, 0) + a
    assert tot["transport:huawei"] == -100_000 and tot["travel:huawei"] == -30_000
    assert tot["kitas_advance"] == -20_000 and tot["ee_bpjs"] == -150_000       # 100k employee BPJS + 50k family
    assert round(sum(tot.values()), 2) == 0


def test_new_nontax_deduction_types_are_accepted():
    emp, problems = employee_from_feed(_with_deductions(
        ("Other receivable", "1000"), ("Laptop repair", "2000"), ("Family WP", "3000"),
        ("Salary overpayment", "4000"), ("Laptop rental", "5000"), ("Other", "6000"), ("KITAS", "7000")), 0)
    assert problems == []
    assert emp["nonTaxableDeductions"] == {"other_receivable": 3000, "immigration": 10_000,
                                           "accrued_salaries": 4000, "laptop": 5000, "salary_ctc": 6000}
    assert ida.id_person_lines(emp)[2] is None


def test_unmapped_nontax_deduction_type_refuses_the_run():
    _emp, problems = employee_from_feed(_with_deductions(("Laptop damage", "10000")), 0)
    assert any("'Laptop damage' has no account" in p for p in problems)


def test_untyped_nontax_deduction_stays_on_kitas_advance():
    assert ida.nontax_deduction_key("") == "kitas_advance"
    assert ida.nontax_deduction_key("KITAS / Hanwha claim") == "kitas_advance"
    assert ida.nontax_deduction_key("KITAS") == "immigration"
    assert ida.nontax_deduction_key("Other") == "salary_ctc"


# ── end_date (revenue accrual: Huawei people leaving in the month) ───────────
def test_end_date_is_read_and_required_for_huawei():
    emp, problems = employee_from_feed(_person(cost_centre="Huawei", end_date="2026-11-30"), 0)
    assert problems == [] and emp["endDate"] == "2026-11-30"
    emp, problems = employee_from_feed(_person(cost_centre="Huawei", end_date=None), 0)
    assert problems == [] and emp["endDate"] is None                # null: no end date
    _emp, problems = employee_from_feed(_person(cost_centre="Huawei"), 0)
    assert any("no end_date" in p for p in problems)                # a CSI from before HexaFlow's change
    _emp, problems = employee_from_feed(_person(cost_centre="Huawei", end_date="30/11/2026"), 0)
    assert any("not YYYY-MM-DD" in p for p in problems)
    assert employee_from_feed(SAMPLE, 0)[1] == []                   # other clients may leave it out


def test_feed_huawei_leaver_is_revenue_accrued():
    people = [employee_from_feed(_person(consultant_id=f"H{i}", cost_centre="Huawei", end_date=d), i)[0]
              for i, d in enumerate(("2026-11-30", "2027-06-30", None))]
    journals, _other, _seen = ida.id_revenue_journals(people, "2026-11")
    assert [(j["key"], j["amount"], j["count"]) for j in journals] == [("revenue:huawei", 11_972_720, 1)]
