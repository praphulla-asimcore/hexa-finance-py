"""CSI accrual / remittance postings per "APEX Required Accounting Entries vr.1"
(docs/apex-accounting-entries.md). Pure logic only — no DB or Zoho calls."""
import asyncio

import pytest

from app.config import ORGS
from app.routers import payroll_cases as pc
from app.routers import statutory as st
from app.services import statutory_files as sf

APEX_ENTITIES = ("HSSB", "HCSSB", "HEDU", "DATACRATS")
COMPONENTS = ("basic", "bonus", "ca_dedn", "epf", "socso_eis", "hrdf", "mtd")

EMP = {
    "netSalary": 5000.0, "claim": 300.0, "bonus": 200.0,
    "epfEmployee": 550.0, "epfEmployer": 650.0,
    "socsoEmployee": 24.75, "socsoEmployer": 86.65, "socsoLindung": 12.50,
    "eisEmployee": 9.90, "eisEmployer": 9.90,
    "hrdf": 50.0, "mtd": 120.0,
}


@pytest.mark.parametrize("entity", APEX_ENTITIES)
def test_every_apex_entity_has_a_complete_account_map(entity):
    org_id = ORGS[entity]["id"]
    accts = pc._CSI_ACCOUNTS[org_id]
    for side in ("apc", "cc"):
        assert set(accts[side]) == set(COMPONENTS)
    # Malaysia has no PhilHealth (health) or SHG/FWL (shg) scheme.
    assert set(accts["statutory"]) == {"epf", "socso_eis", "hrdf", "mtd"}
    assert accts["payable"] and accts["bank"]
    ids = [*accts["apc"].values(), *accts["cc"].values(), *accts["statutory"].values(),
           accts["payable"], accts["bank"]]
    assert len(ids) == len(set(ids))   # no account reused across roles


def test_claims_fold_into_salaries_and_lindung_into_socso():
    comps = dict(pc._csi_components(EMP))
    assert "claim" not in comps
    assert comps["basic"] == 4800.0            # net − bonus (claims stay inside)
    assert comps["socso_eis"] == round(24.75 + 86.65 + 12.50 + 9.90 + 9.90, 2)


def test_accrual_credits_payable_for_salary_and_statutory_liabilities_for_statutory():
    accts = pc._CSI_ACCOUNTS[ORGS["HSSB"]["id"]]
    lines, unmapped = pc._accrual_lines(
        pc._csi_components(EMP), accts["apc"], accts["payable"], accts["statutory"], {})
    assert unmapped == []

    dr = sum(l["amount"] for l in lines if l["debit_or_credit"] == "debit")
    cr = sum(l["amount"] for l in lines if l["debit_or_credit"] == "credit")
    assert round(dr, 2) == round(cr, 2)

    credits = {}
    for l in lines:
        if l["debit_or_credit"] == "credit":
            credits[l["account_id"]] = round(credits.get(l["account_id"], 0) + l["amount"], 2)
    # Consultant Salary Payable carries exactly what the bank pays out.
    assert credits[accts["payable"]] == EMP["netSalary"]
    assert credits[accts["statutory"]["epf"]] == 1200.0
    assert credits[accts["statutory"]["hrdf"]] == 50.0
    assert credits[accts["statutory"]["mtd"]] == 120.0
    assert credits[accts["statutory"]["socso_eis"]] == round(24.75 + 86.65 + 12.50 + 9.90 + 9.90, 2)


def test_cc_consultant_debits_cc_accounts():
    accts = pc._CSI_ACCOUNTS[ORGS["DATACRATS"]["id"]]
    lines, _ = pc._accrual_lines(
        pc._csi_components(EMP), accts["cc"], accts["payable"], accts["statutory"], {})
    debits = {l["account_id"] for l in lines if l["debit_or_credit"] == "debit"}
    assert debits <= set(accts["cc"].values())


def test_payroll_statutory_credits_same_liabilities_as_csi():
    maps = pc._PAYROLL_ORG_MAP[ORGS["HSSB"]["id"]]
    assert maps["statutory"] == pc._CSI_ACCOUNTS[ORGS["HSSB"]["id"]]["statutory"]


@pytest.mark.parametrize("stat_type,component",
                         [("EPF", "epf"), ("SOCSO_EIS", "socso_eis"), ("HRDF", "hrdf"), ("MTD", "mtd")])
def test_remittance_debits_the_statutory_liability(monkeypatch, stat_type, component):
    posted = {}

    async def fake_post(org_id, payload):
        posted.update(org_id=org_id, **payload)
        return {"journal_id": "J1"}

    monkeypatch.setattr("app.services.zoho.post_journal_entry", fake_post)
    sub = {"entity": "HEDU", "statutory_type": stat_type, "total_amount": 100, "wage_month": "202609"}
    assert asyncio.run(st._post_zoho(sub, "REF", "2026-10-15")) == "J1"

    accts = pc._CSI_ACCOUNTS[ORGS["HEDU"]["id"]]
    dr, cr = posted["line_items"]
    assert dr["debit_or_credit"] == "debit" and dr["account_id"] == accts["statutory"][component]
    assert cr["debit_or_credit"] == "credit" and cr["account_id"] == accts["bank"]


def test_socso_schedule_includes_lindung():
    sub = {"employee_data": [{"name": "A", "socsoEmployee": 24.75, "socsoEmployer": 86.65,
                              "eisEmployee": 9.90, "eisEmployer": 9.90, "socsoLindung": 12.50}]}
    res = sf.generate_socso_eis_file(sub)
    assert res["total_er_amount"] == round(86.65 + 9.90 + 12.50, 2)
    assert res["total_amount"] == round(24.75 + 86.65 + 9.90 + 9.90 + 12.50, 2)


@pytest.mark.parametrize("apex_entity", ["HSSB", "HCSSB", "HEDU", "Datacrats"])
def test_apex_entity_spelling_resolves_to_mapped_org(apex_entity):
    # APEX pushes "Datacrats" (mixed case); the org lookup must not miss it.
    from app.config import get_entity_org
    assert get_entity_org(apex_entity)["id"] in pc._CSI_ACCOUNTS


# ── Revenue accrual (every payout, non-APC) ──────────────────────────────────
def _case(cycle_code="7TH", entity="HSSB", employees=None):
    return {"id": "case-00000001", "type": "CSI", "entity": entity, "period": "2026-08",
            "reference": "REF", "parsed_data": {"cycle_code": cycle_code, "entities": [
                {"sheetName": entity, "employees": employees or []}]}}


# socsoLindungSent marks current-format pay data (see _with_client_types).
_NEW = {"socsoLindungSent": True}
EMPS = [
    {"costCentre": "AcmeCo", "clientType": "CC",  "totalBilling": 1000.0, **_NEW},
    {"costCentre": "AcmeCo", "clientType": "CC",  "totalBilling": 500.25, **_NEW},
    {"costCentre": "BetaCo", "clientType": "APC", "totalBilling": 9999.0, **_NEW},   # APC: billed in advance
    {"costCentre": "GammaCo", "clientType": "CC", "totalBilling": 300.0, **_NEW},
    {"costCentre": "DeltaCo", "clientType": "CC", "totalBilling": 0, **_NEW},
]


def test_revenue_grouped_per_non_apc_client():
    assert pc._revenue_accrual_by_client(EMPS) == {"AcmeCo": 1500.25, "GammaCo": 300.0}


@pytest.mark.parametrize("cycle", ["7TH", "15TH"])
def test_revenue_accrued_for_7th_and_15th_payouts_at_month_end(zoho, cycle):
    kase = _case(cycle, employees=EMPS)
    res = asyncio.run(pc._auto_book_revenue_accrual(kase, _FakeDB()))
    assert res["success"] and res["posted"] == 2 and res["cycle"] == cycle
    assert {j["journal_date"] for j in zoho} == {"2026-08-31"} == {pc._accrual_date(kase)}


@pytest.mark.parametrize("cycle", ["25TH", "EOM"])
def test_no_revenue_accrual_for_25th_and_eom_payouts(zoho, cycle):
    """Finance, 2026-12-17: 25th and EOM clients are invoiced by month end."""
    res = asyncio.run(pc._auto_book_revenue_accrual(_case(cycle, employees=EMPS), _FakeDB()))
    assert res["success"] and res["not_applicable"] and zoho == []


def test_revenue_refuses_client_with_no_type(zoho):
    emps = EMPS + [{"costCentre": "EpsilonCo", "totalBilling": 50.0, **_NEW}]
    res = asyncio.run(pc._auto_book_revenue_accrual(_case(employees=emps), _FakeDB()))
    assert not res["success"] and "EpsilonCo" in res["error"] and zoho == []


def test_legacy_default_cc_is_not_trusted():
    """Cases built before 2026-12-18 stored CC when nothing said so."""
    out = pc._with_client_types([{"costCentre": "OldCo", "clientType": "CC"},
                                 {"costCentre": "OldApc", "clientType": "APC"}], None, "HSSB")
    assert [(e["clientType"], e["clientTypeSource"]) for e in out] == [("", "unset"), ("APC", "pay data")]


class _ProfileDB:
    """client_document_profiles rows for the profile table, a case row otherwise."""
    def __init__(self, profiles):
        self.profiles, self.updates, self._t = profiles, [], None
    def from_(self, t):
        self._t = t
        return self
    def select(self, *_a):
        return self
    def eq(self, *_a):
        return self
    def single(self):
        return self
    def update(self, payload):
        self.updates.append(payload)
        return self
    def execute(self):
        data = (self.profiles if self._t == "client_document_profiles"
                else {"zoho_journal_ids": ["COST1"], "parsed_data": {"cycle_code": "7TH"}})
        return type("R", (), {"data": data})()


def _profile(client, entity, invoicing_from, client_type=None):
    return {"client_name_csi": client, "entity": entity, "invoicing_from": invoicing_from,
            "client_type": client_type, "effective_to": None}


def test_revenue_booked_in_the_invoicing_entity_not_the_cost_entity(zoho, monkeypatch):
    """Finance, 2026-12-17: HCSSB consultants' clients are invoiced by HSSB."""
    orgs = []
    async def fake_post(org_id, payload):
        orgs.append(org_id)
        zoho.append(payload)
        return {"journal_id": f"J{len(zoho)}"}
    monkeypatch.setattr(pc, "post_journal_entry", fake_post)
    db = _ProfileDB([_profile("AcmeCo", "HSSB", "Hexamatics Servcomm Sdn Bhd", "CC"),
                     _profile("GammaCo", "KISB", "Karya Indah Sdn Bhd", "CC")])
    res = asyncio.run(pc._auto_book_revenue_accrual(_case(entity="HCSSB", employees=EMPS), db))
    assert res["success"] and res["revenue_entities"] == {"AcmeCo": "HSSB", "GammaCo": "HEDU"}
    assert orgs == [ORGS["HEDU"]["id"], ORGS["HSSB"]["id"]]
    hssb = pc._REVENUE_ACCOUNTS[ORGS["HSSB"]["id"]]
    acme = next(j for j in zoho if "AcmeCo" in j["notes"])
    assert acme["line_items"][0]["account_id"] == hssb["wip"] and "cost entity HCSSB" in acme["notes"]
    # Other-org journals are kept with their org, not in the case's own list.
    upd = db.updates[-1]
    assert "zoho_journal_ids" not in upd
    assert {(j["entity"], j["org_id"]) for j in upd["parsed_data"]["crossOrgJournals"]} == {
        ("HSSB", ORGS["HSSB"]["id"]), ("HEDU", ORGS["HEDU"]["id"])}


def test_revenue_stays_in_cost_entity_without_invoicing_from(zoho):
    db = _ProfileDB([_profile("AcmeCo", "HSSB", "", "CC")])
    res = asyncio.run(pc._auto_book_revenue_accrual(_case(entity="Datacrats", employees=EMPS), db))
    assert res["success"] and set(res["revenue_entities"].values()) == {"Datacrats"}
    assert db.updates[-1]["zoho_journal_ids"] == ["COST1", "J1", "J2"]


def test_revenue_refuses_unknown_invoicing_entity(zoho):
    db = _ProfileDB([_profile("AcmeCo", "HSSB", "Some Other Co Ltd", "CC")])
    res = asyncio.run(pc._auto_book_revenue_accrual(_case(employees=EMPS), db))
    assert not res["success"] and "Some Other Co Ltd" in res["error"] and zoho == []


def test_lindung_missing_refuses_malaysian_accrual():
    kase = _case(entity="HSSB")
    sent = {"name": "A", "socsoEmployee": 29.75, "socsoLindung": 44.65, "socsoLindungSent": True}
    zero = {"name": "B", "socsoEmployee": 29.75, "socsoLindung": 0, "socsoLindungSent": True}
    missing = {"name": "C", "socsoEmployee": 29.75, "socsoLindung": 0, "socsoLindungSent": False}
    no_socso = {"name": "D", "socsoEmployee": 0}
    assert pc._lindung_problem(kase, [sent, zero, no_socso]) is None
    assert "C" in pc._lindung_problem(kase, [sent, missing])
    assert pc._lindung_problem(_case(entity="HCI"), [missing]) is None     # Malaysia only


def test_payroll_case_gets_no_revenue_accrual():
    res = asyncio.run(pc._auto_book_revenue_accrual({**_case(), "type": "PAYROLL"}, db=None))
    assert res == {"success": True, "not_applicable": True}


def test_payout_cycle_from_manual_period():
    assert pc._payout_cycle({"period": "202608-7th", "parsed_data": {}}) == "7TH"


class _FakeDB:
    def __init__(self):
        self.updates = []
    def from_(self, _t):
        return self
    def select(self, *_a):
        return self
    def eq(self, *_a):
        return self
    def single(self):
        return self
    def update(self, payload):
        self.updates.append(payload)
        return self
    def execute(self):
        return type("R", (), {"data": {"zoho_journal_ids": ["COST1"]}})()


@pytest.fixture
def zoho(monkeypatch):
    posted = []

    async def fake_post(org_id, payload):
        posted.append(payload)
        return {"journal_id": f"J{len(posted)}"}

    async def fake_tags(org_id):
        return [{"tag_name": "Customer", "tag_id": "T1"}]

    async def fake_opts(org_id, tag_id):
        return {"acmeco": "O1"}

    async def fake_create_opt(org_id, tag_id, name):
        return "O-" + name

    monkeypatch.setattr(pc, "post_journal_entry", fake_post)
    monkeypatch.setattr(pc, "fetch_reporting_tags", fake_tags)
    monkeypatch.setattr(pc, "fetch_tag_options", fake_opts)
    monkeypatch.setattr(pc, "create_tag_option", fake_create_opt)
    return posted


def test_revenue_journal_dr_wip_cr_eor_at_month_end(zoho):
    db = _FakeDB()
    res = asyncio.run(pc._auto_book_revenue_accrual(_case(employees=EMPS), db))
    assert res["success"] and res["posted"] == 2 and res["total"] == 1800.25
    assert res["posted_clients"] == ["AcmeCo", "GammaCo"]

    accts = pc._REVENUE_ACCOUNTS[ORGS["HSSB"]["id"]]
    first = zoho[0]
    assert first["journal_date"] == "2026-08-31"
    dr, cr = first["line_items"]
    assert (dr["account_id"], dr["debit_or_credit"], dr["amount"]) == (accts["wip"], "debit", 1500.25)
    assert (cr["account_id"], cr["debit_or_credit"], cr["amount"]) == (accts["revenue"], "credit", 1500.25)
    assert dr["tags"] == [{"tag_id": "T1", "tag_option_id": "O1"}]
    # revenue journals are appended after the cost accrual's ids
    assert db.updates[-1]["zoho_journal_ids"] == ["COST1", "J1", "J2"]


def test_revenue_retry_skips_clients_already_posted(zoho):
    res = asyncio.run(pc._auto_book_revenue_accrual(_case(employees=EMPS), _FakeDB(), {"AcmeCo"}))
    assert res["posted_clients"] == ["GammaCo"] and len(zoho) == 1


@pytest.mark.parametrize("entity", APEX_ENTITIES)
def test_every_apex_entity_has_revenue_accounts(entity):
    accts = pc._REVENUE_ACCOUNTS[ORGS[entity]["id"]]
    assert accts["wip"] and accts["revenue"] and accts["wip"] != accts["revenue"]


def test_revenue_fails_closed_when_account_missing(zoho, monkeypatch):
    monkeypatch.setitem(pc._REVENUE_ACCOUNTS, ORGS["DATACRATS"]["id"], {"wip": None, "revenue": "R"})
    res = asyncio.run(pc._auto_book_revenue_accrual(_case(entity="Datacrats", employees=EMPS), _FakeDB()))
    assert not res["success"] and "Work In Progress_Sales" in res["error"] and zoho == []


def test_csi_file_lindung_column_and_client_type_parsed():
    from app.services import parser
    hdr = ["Entity", "Employee ID", "Name", "Client", "Gross Salary", "Net Salary", "SOCSO Employee",
           "SOCSO Lindung 24 Jam", "CTC Hexa", "Margin Type"]
    cm = parser._build_col_map(hdr)
    row = ["HSSB", "HEX-1", "A", "AcmeCo", 6000, 5000, 29.75, 44.65, 6200, "Percentage"]
    emp = parser._parse_employee_my(row, cm)
    assert emp["socsoLindung"] == 44.65 and emp["socsoLindungSent"]
    assert emp["clientType"] == ""            # a margin type is not APC/CC → unset, never CC
    old = parser._parse_employee_my(row[:7] + row[8:], parser._build_col_map(hdr[:7] + hdr[8:]))
    assert old["socsoLindung"] == 0 and not old["socsoLindungSent"]
