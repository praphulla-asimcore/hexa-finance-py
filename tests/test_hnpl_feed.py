"""HNPL (Nepal) runs from the HexaFlow CSI feed. A feed consultant must book
exactly like the same person on HNPL's payroll template (test_hnpl's GW / SBC
rows): same employee fields, same journal, same bulk bank file.
Run: python -m pytest tests/test_hnpl_feed.py
"""
import asyncio
import base64
import copy
import io

import openpyxl
import pytest
from fastapi.testclient import TestClient

from app.main import app
import app.routers.ingest as ingest
from app.services import bank_files as bf
from app.services import np_accounting as npa
from app.services.hnpl_feed import employee_from_feed

from test_hnpl import GW, SBC
from test_ingest import API_KEY, FakeAsyncClient, FakeConn, FakeDBState, FakePgClient


def _earn(code, amount):
    return {"code": code, "kind": "earning", "amount": f"{amount}.00"}


def _dedn(code, amount):
    return {"code": code, "kind": "deduction", "amount": f"{amount}.00"}


# test_hnpl's GW row, as HexaFlow would send it.
GW_FEED = {
    "consultant_id": "HEX-902", "name": "Ram Example", "cost_centre": "GuardWare",
    "gross": "300000.00", "net_salary": "221000.00", "basic": "180000.00",
    "pay_components": [_earn("BASIC", 180000), _earn("OVERTIME", 5000),       # OVERTIME: inside gross
                       _earn("TRAVEL_ALLOWANCE", 10000), _earn("EDUCATION_ALLOWANCE", 15000),
                       _dedn("UNPAID_LEAVE_DEDUCTION", 2000), _dedn("TAX_ADJUSTMENT", 5000)],
    "statutory": [{"code": "SSF", "employee": "11000.00", "employer": "20000.00"},
                  {"code": "SST", "employee": "1000.00", "employer": "0.00"},
                  {"code": "TDS", "employee": "40000.00", "employer": "0.00"}],
    "documents": [],
}
SBC_FEED = {
    "consultant_id": "HEX-901", "name": "Sita Example", "cost_centre": "SBC and Co.",
    "gross": "48000.00", "net_salary": "35600.00",
    "statutory": [{"code": "SSF", "employee": "4400.00", "employer": "8000.00"}],
    "documents": [],
}


def _run(consultants, run_ref="HEXA-CSI:2026-11:EOM:HNPL:run-1"):
    return {"run_ref": run_ref, "hexaflow_csi_run_id": "run-1", "period_month": "2026-11",
            "cycle_code": "EOM", "entity": "HNPL", "country": "NP", "currency": "NPR",
            "generated_by": "HexaFlow", "generated_at": "2026-11-27T00:00:00Z",
            "consultants": consultants}


def _with(base, **over):
    c = copy.deepcopy(base)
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


def _lines(emp):
    lines, problem = npa.np_journal_lines(emp, internal=False)
    assert problem is None, problem
    return sorted((k, dc, a) for k, dc, a, _l in lines)


# ── Mapping ───────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("feed, template_row", [(GW_FEED, GW), (SBC_FEED, SBC)])
def test_feed_books_the_same_journal_as_the_template(feed, template_row):
    emp, problems = employee_from_feed(feed, 0)
    assert problems == []
    assert emp["ssfContribution"] == template_row["ssfContribution"]   # employer 20%
    assert emp["ssfDeduction"] == template_row["ssfDeduction"]         # the 31% line
    assert emp["ctcHexa"] == template_row["grossSalary"]               # gross already holds employer SSF
    assert _lines(emp) == _lines(template_row)


def test_ingest_accepts_hnpl_and_groups_by_client(client, state):
    r = _post(client, _run([GW_FEED, SBC_FEED]))
    assert r.status_code == 201, r.json()
    ents = state.last_parsed["entities"]
    assert [e["sheetName"] for e in ents] == ["GuardWare", "SBC and Co."]
    gw = ents[0]["employees"][0]
    assert (gw["employeeId"], gw["tds"], gw["sst"], gw["taxAdjustment"]) == ("HEX-902", 40000, 1000, 5000)


@pytest.mark.parametrize("change, expect", [
    ({"statutory": [{"code": "EPF", "employee": "1", "employer": "1"}]}, "unknown code 'EPF'"),
    ({"pay_components": [_dedn("LOAN", 100)]}, "unknown deduction code 'LOAN'"),
    ({"pay_components": [{"code": "BASIC", "amount": "1.00"}]}, "kind must be"),
    ({"statutory": [{"code": "TDS", "employee": "0", "employer": "500.00"}]}, "employer share"),
    ({"statutory": GW_FEED["statutory"] + [{"code": "SST", "employee": "1", "employer": "0"}]}, "sent twice"),
    ({"cost_centre": "Internal Employee"}, "client consultants only"),
    ({"cost_centre": ""}, "no cost_centre"),
    ({"pay_currency": "USD"}, "NPR only"),
    ({"gross": "lots"}, "is not an amount"),
    ({"claims": "500.00"}, "no HNPL account for claims"),
])
def test_runs_apex_cannot_book_are_refused_before_storing(client, state, change, expect):
    r = _post(client, _run([_with(GW_FEED, **change)]))
    assert r.status_code == 422
    body = r.json()
    assert body["error_code"] == "HNPL_FEED_INVALID"
    assert any(expect in e for e in body["errors"]), body["errors"]
    assert state.cases == []


def test_gross_without_employer_ssf_is_caught_by_the_balance_check():
    """If HexaFlow's gross left out the 20% SSF contribution, the row no
    longer adds up and the accrual refuses it — nothing is guessed."""
    emp, problems = employee_from_feed(_with(GW_FEED, gross="280000.00"), 0)
    assert problems == []
    assert "doesn't add up" in npa.np_journal_lines(emp, internal=False)[1]


def test_forex_translation_from_the_feed_books_as_travel_allowance():
    emp, _ = employee_from_feed(_with(GW_FEED, gross="300300.00", net_salary="221300.00",
                                      pay_components=GW_FEED["pay_components"]
                                      + [_earn("FOREX_TRANSLATION", 300)]), 0)
    lines, problem = npa.np_journal_lines(emp, internal=False)
    assert problem is None
    assert ("csi_expense", "debit", 10300, "Travel Allowance") in lines


# ── Bank file ─────────────────────────────────────────────────────────────────
class _FeedBankDB:
    def __init__(self, master, profiles):
        self.master, self.profiles, self.updates, self.table = master, profiles, [], None
    def from_(self, t):
        self.table = t
        return self
    def select(self, *_a):
        return self
    def eq(self, *_a):
        return self
    def update(self, payload):
        self.updates.append(payload)
        return self
    def execute(self):
        data = {"nepal_employee_master": self.master,
                "consultant_finance_profiles": self.profiles}.get(self.table, [])
        return type("R", (), {"data": data})()


def test_bank_details_from_master_first_then_finance_profile():
    gw, _ = employee_from_feed(GW_FEED, 0)
    sbc, _ = employee_from_feed(SBC_FEED, 1)
    master = [{"employee_name": "Ram Example", "apex_employee_id": "HEX-902", "bank_name": "Nabil Bank",
               "bank_account_number": "0981001750000"}]
    profiles = [{"employee_id": "HEX-902", "bank_name": "NMB Bank", "bank_account_number": "111", "bank_code": ""},
                {"employee_id": "HEX-901", "bank_name": "Standard Chartered Bank Nepal Limited",
                 "bank_account_number": "01234567801", "bank_code": ""}]
    kase = {"id": "c-feed", "reference": "HEXA-CSI:2026-11:EOM:HNPL:run-1", "entity": "HNPL", "type": "CSI",
            "period": "202611-EOM", "payment_date": "2026-11-28", "check_data": {"flags": []},
            "parsed_data": {"source": "APEX_CSI_GENERATOR",
                            "entities": [{"sheetName": "GuardWare", "employees": [gw]},
                                         {"sheetName": "SBC and Co.", "employees": [sbc]}]}}
    db = _FeedBankDB(master, profiles)
    asyncio.run(bf.get_bank_file_generator("NP")(kase, db, "tester"))
    cd = db.updates[-1]["check_data"]
    assert cd["crosscheck"]["ok"], cd["crosscheck"]
    ws = openpyxl.load_workbook(io.BytesIO(base64.b64decode(cd["bankTxt"]["data"]))).worksheets[0]
    rows = {ws.cell(r, 2).value: ws.cell(r, 6).value for r in range(2, ws.max_row + 1)}
    assert rows == {"Ram Example": "0981001750000",      # master wins over the profile
                    "Sita Example": "01234567801"}       # no master row → profile, leading zero kept
