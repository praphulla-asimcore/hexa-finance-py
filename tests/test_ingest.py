"""Unit tests for the APEX CSI-Generator ingest endpoint (POST /api/apex/ingest).

No real DB or network: httpx (document download), psycopg.connect (the raw
storage transaction) and get_db (the duplicate-run_ref check + audit log) are all
mocked via monkeypatch. A tiny shared in-memory state lets the duplicate test see
the first run's reference on the second call. Run: python -m pytest tests/test_ingest.py
"""
import hashlib

import pytest
from fastapi.testclient import TestClient

from app.main import app
import app.routers.ingest as ingest

# Known document bytes + their real SHA-256 — the mock download always returns
# these, so a payload that declares this hash verifies, and any other hash fails.
KNOWN_PDF = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"
KNOWN_HASH = hashlib.sha256(KNOWN_PDF).hexdigest()
WRONG_HASH = "0" * 64

API_KEY = "test-key"


# ── fakes ────────────────────────────────────────────────────────────────────
class FakeDBState:
    """Shared across the fake PgClient and the fake psycopg cursor for one test,
    so an INSERTed payroll_cases reference is visible to the next dup-check."""
    def __init__(self):
        self.references: set = set()
        self.last_parsed = None      # parsed_data dict from the last payroll_cases INSERT
        self.last_status = None      # status from the last payroll_cases INSERT
        self.cases: list = []        # every inserted case: {reference, type, entity, period, parsed_data}


class _FakeResult:
    def __init__(self, data):
        self.data = data


class _FakeQuery:
    """Chainable stand-in for the PgClient shim query builder."""
    def __init__(self, table, state):
        self.table, self.state, self._eq, self._op = table, state, {}, "select"

    def select(self, *a, **k): self._op = "select"; return self
    def insert(self, *a, **k): self._op = "insert"; return self
    def eq(self, col, val): self._eq[col] = val; return self
    def limit(self, n): return self

    def execute(self):
        if self._op == "select" and self.table == "payroll_cases":
            # Duplicate-run_ref check.
            if "reference" in self._eq:
                ref = self._eq.get("reference")
                if ref is not None and ref in self.state.references:
                    return _FakeResult([{"id": "existing"}])
                return _FakeResult([])
            # Existing-consultants-for-this-period check (Step 2b).
            if "type" in self._eq:
                rows = [
                    {"reference": c["reference"], "parsed_data": c["parsed_data"]}
                    for c in self.state.cases
                    if all(c.get(k) == v for k, v in self._eq.items())
                ]
                return _FakeResult(rows)
            return _FakeResult([])
        return _FakeResult([])      # inserts (audit log) / everything else


class FakePgClient:
    def __init__(self, state): self.state = state
    def from_(self, table): return _FakeQuery(table, self.state)


class FakeResponse:
    def __init__(self, content): self.content = content
    def raise_for_status(self): pass


class FakeAsyncClient:
    """Async-context-manager stand-in for httpx.AsyncClient; every download
    returns the known PDF bytes."""
    def __init__(self, *a, **k): pass
    async def __aenter__(self): return self
    async def __aexit__(self, *a): return False
    async def get(self, url): return FakeResponse(KNOWN_PDF)


class FakeCursor:
    def __init__(self, state):
        self.state, self._fetch, self._doc_n = state, None, 0

    def __enter__(self): return self
    def __exit__(self, *a): return False

    def execute(self, sql, params=None):
        s = str(sql)
        if "count(*)" in s:
            self._fetch = {"c": 0}                       # seq_no base
        elif "INSERT INTO consultant_documents" in s:
            self._doc_n += 1
            self._fetch = {"id": f"doc-{self._doc_n}"}
        elif "INSERT INTO payroll_cases" in s:
            if params:
                self.state.references.add(params[0])     # run_ref → reference
                self.state.last_status = params[6]       # status
                pd = params[7]                            # parsed_data (Jsonb)
                self.state.last_parsed = getattr(pd, "obj", pd)
                self.state.cases.append({
                    "reference": params[0], "type": params[1],
                    "entity": params[2], "period": params[4],
                    "parsed_data": self.state.last_parsed,
                })
            self._fetch = {"id": "case-0001"}
        else:
            self._fetch = None                           # UPDATE …

    def fetchone(self): return self._fetch


class FakeConn:
    def __init__(self, state):
        self.state = state
        self.prepare_threshold = None
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def cursor(self): return FakeCursor(self.state)


# ── fixtures ─────────────────────────────────────────────────────────────────
@pytest.fixture
def state():
    return FakeDBState()


@pytest.fixture
def client(monkeypatch, state):
    monkeypatch.setattr(ingest, "APEX_INGEST_API_KEY", API_KEY)
    monkeypatch.setattr(ingest, "DATABASE_URL", "postgresql://test")
    monkeypatch.setattr(ingest, "get_db", lambda: FakePgClient(state))
    monkeypatch.setattr(ingest.psycopg, "connect", lambda *a, **k: FakeConn(state))
    monkeypatch.setattr(ingest.httpx, "AsyncClient", FakeAsyncClient)
    return TestClient(app)


def make_payload(run_ref="RUN-001"):
    """Two consultants, three documents, all hashes correct."""
    return {
        "run_ref": run_ref, "entity": "HSSB", "period_month": "2026-05",
        "generated_by": "CSI Generator", "generated_at": "2026-05-31T00:00:00Z",
        "consultants": [
            {"consultant_id": "C1", "name": "Ahmad",
             "gross": 8000.00, "basic": 7000.00, "claims": 500.00,
             "net_salary": 6800.00, "epf_employer": 1040.00, "mtd": 450.00,
             "cost_centre": "CIMB Bank Berhad", "category": "Local",
             "documents": [
                {"type": "TIMESHEET", "filename": "ts1.pdf",
                 "file_url": "https://x/ts1", "file_hash": KNOWN_HASH},
                {"type": "PO", "filename": "po1.pdf",
                 "file_url": "https://x/po1", "file_hash": KNOWN_HASH},
            ]},
            {"consultant_id": "C2", "name": "Siti", "documents": [
                {"type": "TIMESHEET", "filename": "ts2.pdf",
                 "file_url": "https://x/ts2", "file_hash": KNOWN_HASH},
            ]},
        ],
    }


def _hdr(key=API_KEY):
    return {"x-api-key": key}


# ── tests ────────────────────────────────────────────────────────────────────
def test_valid_payload_returns_201(client):
    r = client.post("/api/apex/ingest", json=make_payload(), headers=_hdr())
    assert r.status_code == 201
    body = r.json()
    assert body["case_id"]
    assert body["run_ref"] == "RUN-001"
    assert body["status"] == "documents_pending_review"
    assert body["consultant_count"] == 2
    assert body["document_count"] == 3


def test_hash_mismatch_returns_400_tampered(client):
    payload = make_payload()
    payload["consultants"][0]["documents"][0]["file_hash"] = WRONG_HASH
    r = client.post("/api/apex/ingest", json=payload, headers=_hdr())
    assert r.status_code == 400
    assert r.json()["error_code"] == "DOCUMENT_TAMPERED"


def test_duplicate_run_ref_second_call_returns_409(client):
    payload = make_payload("RUN-DUP")
    first = client.post("/api/apex/ingest", json=payload, headers=_hdr())
    assert first.status_code == 201
    second = client.post("/api/apex/ingest", json=payload, headers=_hdr())
    assert second.status_code == 409
    assert second.json()["error_code"] == "DUPLICATE_RUN_REF"


def test_missing_required_field_returns_422(client):
    payload = make_payload()
    del payload["consultants"][0]["consultant_id"]
    r = client.post("/api/apex/ingest", json=payload, headers=_hdr())
    assert r.status_code == 422
    assert r.json()["error_code"] == "VALIDATION_ERROR"


def test_invalid_api_key_returns_401(client):
    r = client.post("/api/apex/ingest", json=make_payload(), headers=_hdr("wrong-key"))
    assert r.status_code == 401
    assert r.json()["error_code"] == "UNAUTHORIZED"


# ── HexaFlow Pack 3 Phase 1 payload (documents: [], Decimal-string money) ──────

HEXAFLOW_RUN_ID = "11111111-1111-4111-8111-111111111111"


def make_hexaflow_payload(run_ref=f"HEXA-CSI:2026-06:EOM:HSSB:{HEXAFLOW_RUN_ID}"):
    """Mirror of csi_apex_sync_routes.build_apex_payload output (Phase 1):
    consultant rows carry documents: [] and money is Decimal-derived strings."""
    return {
        "run_ref": run_ref,
        "apex_run_ref": run_ref,
        "hexaflow_csi_run_id": HEXAFLOW_RUN_ID,
        "period_month": "2026-06",
        "cycle_code": "EOM",
        "entity": "HSSB",
        "generated_by": "ishika",
        "generated_at": "2026-06-12T08:00:00+00:00",
        "totals": {
            "invoice_total": "3000.00", "net_salary_total": "1400.00",
            "epf_total": "518.00", "socso_total": "66.55", "eis_total": "23.80",
            "pcb_total": "170.00", "gp_total": "600.00",
        },
        "consultants": [
            {"consultant_id": "E1", "name": "Alice", "cost_centre": "AcmeCo",
             "gross": "600.00", "basic": "550.00", "claims": "20.00",
             "net_salary": "500.00", "ctc_hexa": "800.00", "ctc_client": "900.00",
             "epf_employee": "55.00", "epf_employer": "130.00",
             "socso_employee": "5.00", "socso_employer": "17.00",
             "eis_employee": "4.00", "eis_employer": "4.00",
             "mtd": "50.00", "hrdf": "10.00", "total_billing": "1000.00",
             "documents": []},
            {"consultant_id": "E2", "name": "Bob", "cost_centre": "BetaCo",
             "gross": "1100.00", "basic": "1000.00", "claims": "40.00",
             "net_salary": "900.00", "ctc_hexa": "1600.00", "ctc_client": "1800.00",
             "epf_employee": "99.00", "epf_employer": "234.00",
             "socso_employee": "9.90", "socso_employer": "34.65",
             "eis_employee": "7.90", "eis_employer": "7.90",
             "mtd": "120.00", "hrdf": "20.00", "total_billing": "2000.00",
             "documents": []},
        ],
    }


def test_hexaflow_phase1_payload_accepted(client, state):
    r = client.post("/api/apex/ingest", json=make_hexaflow_payload(), headers=_hdr())
    assert r.status_code == 201
    body = r.json()
    assert body["status"] == "documents_pending_review"
    assert body["consultant_count"] == 2
    assert body["document_count"] == 0          # Phase 1: no documents yet
    # HexaFlow metadata persisted into parsed_data.
    assert state.last_parsed["hexaflow_csi_run_id"] == HEXAFLOW_RUN_ID
    assert state.last_parsed["cycle_code"] == "EOM"
    assert state.last_parsed["apex_run_ref"].endswith(HEXAFLOW_RUN_ID)
    assert state.last_parsed["totals"]["invoice_total"] == "3000.00"
    assert state.last_status == "documents_pending_review"


def test_empty_consultant_documents_accepted(client):
    payload = make_payload()
    for c in payload["consultants"]:
        c["documents"] = []
    r = client.post("/api/apex/ingest", json=payload, headers=_hdr())
    assert r.status_code == 201
    assert r.json()["document_count"] == 0


def test_decimal_string_money_parsed(client, state):
    """Decimal-string money survives ingest (parsed_data carries numeric floats)."""
    client.post("/api/apex/ingest", json=make_hexaflow_payload(), headers=_hdr())
    emp = state.last_parsed["entities"][0]["employees"][0]
    assert emp["grossSalary"] == 600.00
    assert emp["totalBilling"] == 1000.00


def test_client_type_and_lindung_ingested(client, state):
    payload = make_hexaflow_payload()
    payload["consultants"][0]["client_type"] = "apc"
    payload["consultants"][0]["socso_lindung"] = "12.50"
    client.post("/api/apex/ingest", json=payload, headers=_hdr())
    alice, bob = state.last_parsed["entities"][0]["employees"]
    assert alice["clientType"] == "APC" and alice["socsoLindung"] == 12.50 and alice["socsoLindungSent"]
    # omitted → unset, not CC; Lindung 0 but flagged as not sent, so the
    # Malaysian accrual refuses rather than book COGS short of it
    assert bob["clientType"] == "" and bob["socsoLindung"] == 0.0 and not bob["socsoLindungSent"]


def test_provided_documents_still_hash_checked(client):
    """A HexaFlow-shaped payload that DOES include a document is still verified;
    a wrong hash is rejected as tampered (document validation unchanged)."""
    payload = make_hexaflow_payload(run_ref="HEXA-CSI:doc-check")
    payload["consultants"][0]["documents"] = [
        {"type": "TIMESHEET", "filename": "ts.pdf",
         "file_url": "https://x/ts", "file_hash": WRONG_HASH},
    ]
    r = client.post("/api/apex/ingest", json=payload, headers=_hdr())
    assert r.status_code == 400
    assert r.json()["error_code"] == "DOCUMENT_TAMPERED"


def test_hexaflow_invalid_period_month_rejected(client):
    payload = make_hexaflow_payload(run_ref="HEXA-CSI:bad-month")
    payload["period_month"] = "June 2026"        # not YYYY-MM
    r = client.post("/api/apex/ingest", json=payload, headers=_hdr())
    assert r.status_code == 422
    assert any("period_month" in e for e in r.json()["errors"])


def test_hexaflow_duplicate_run_ref_returns_409(client):
    payload = make_hexaflow_payload(run_ref="HEXA-CSI:dup")
    assert client.post("/api/apex/ingest", json=payload, headers=_hdr()).status_code == 201
    second = client.post("/api/apex/ingest", json=payload, headers=_hdr())
    assert second.status_code == 409
    assert second.json()["error_code"] == "DUPLICATE_RUN_REF"


def test_totals_whitelisted(client, state):
    """Only the whitelisted totals keys are persisted (the seven MY ones plus
    PTHIT's three); stray keys dropped."""
    payload = make_hexaflow_payload(run_ref="HEXA-CSI:totals-wl")
    payload["totals"]["api_key"] = "leak-me-not"
    payload["totals"]["unexpected_key"] = "x"
    client.post("/api/apex/ingest", json=payload, headers=_hdr())
    stored = state.last_parsed["totals"]
    assert set(stored.keys()) == {
        "invoice_total", "net_salary_total", "epf_total", "socso_total",
        "eis_total", "pcb_total", "gp_total",
        "pph21_total", "tax_on_billing_total", "invoice_total_incl_tax",
    }
    assert stored["invoice_total"] == "3000.00"


def test_totals_missing_is_safe(client, state):
    payload = make_hexaflow_payload(run_ref="HEXA-CSI:no-totals")
    del payload["totals"]
    r = client.post("/api/apex/ingest", json=payload, headers=_hdr())
    assert r.status_code == 201
    assert state.last_parsed["totals"] is None


# ── HexaFlow Consultant Finance Profile pull (Pack 5) trigger wiring ──────────

def test_finance_profile_pull_triggered_for_hexaflow_run(client, state, monkeypatch):
    """A HexaFlow-originated run (hexaflow_csi_run_id present) must trigger the
    pull, with the freshly-created case id and the extracted run_id."""
    calls = []

    async def fake_pull(db, case_id, run_id):
        calls.append((case_id, run_id))
        return {"status": "succeeded"}

    monkeypatch.setattr(ingest, "pull_finance_profiles", fake_pull)
    r = client.post("/api/apex/ingest", json=make_hexaflow_payload(), headers=_hdr())
    assert r.status_code == 201
    assert len(calls) == 1
    assert calls[0] == (r.json()["case_id"], HEXAFLOW_RUN_ID)


def test_finance_profile_pull_not_triggered_without_run_id(client, monkeypatch):
    """A plain CSI-Generator payload (no hexaflow_csi_run_id) must not trigger it."""
    calls = []

    async def fake_pull(db, case_id, run_id):
        calls.append((case_id, run_id))
        return {"status": "succeeded"}

    monkeypatch.setattr(ingest, "pull_finance_profiles", fake_pull)
    r = client.post("/api/apex/ingest", json=make_payload(), headers=_hdr())
    assert r.status_code == 201
    assert calls == []


def test_finance_profile_pull_crash_does_not_fail_ingest(client, monkeypatch):
    """The pull is best-effort: even if it raises outright, the ingest response
    must still be the normal 201 (the case was already committed)."""
    async def crashing_pull(db, case_id, run_id):
        raise RuntimeError("HexaFlow is unreachable")

    monkeypatch.setattr(ingest, "pull_finance_profiles", crashing_pull)
    r = client.post("/api/apex/ingest", json=make_hexaflow_payload(), headers=_hdr())
    assert r.status_code == 201
    assert r.json()["status"] == "documents_pending_review"


# ── Step 2b: exclude consultants already covered by an existing case for
# the same entity+period (a new run_ref alone doesn't catch this) ────────────

def test_second_run_excludes_consultant_already_ingested_this_period(client):
    """C1 ingested in run 1; run 2 (new run_ref) resends C1 plus a genuinely
    new C3 for the same HSSB/2026-05 period — C1 must be dropped, C3 kept."""
    first = client.post("/api/apex/ingest", json=make_payload("RUN-A"), headers=_hdr())
    assert first.status_code == 201
    first_ref = first.json()["run_ref"]

    payload = make_payload("RUN-B")
    payload["consultants"].append({"consultant_id": "C3", "name": "Wei", "documents": []})
    second = client.post("/api/apex/ingest", json=payload, headers=_hdr())
    assert second.status_code == 201
    body = second.json()
    assert body["consultant_count"] == 1   # only C3 — C1 and C2 already covered by run 1
    excluded_ids = {d["consultant_id"] for d in body["excluded_duplicate_consultants"]}
    assert excluded_ids == {"C1", "C2"}
    assert all(d["existing_case_reference"] == first_ref for d in body["excluded_duplicate_consultants"])


def test_all_consultants_already_ingested_returns_409(client):
    """Every consultant in the new run already has a case for this period ⇒
    reject rather than create an empty case."""
    assert client.post("/api/apex/ingest", json=make_payload("RUN-C"), headers=_hdr()).status_code == 201
    second = client.post("/api/apex/ingest", json=make_payload("RUN-D"), headers=_hdr())
    assert second.status_code == 409
    assert second.json()["error_code"] == "ALL_CONSULTANTS_ALREADY_INGESTED"
    assert {d["consultant_id"] for d in second.json()["duplicates"]} == {"C1", "C2"}


def test_duplicate_check_scoped_to_entity_and_period(client):
    """Same consultant_id, different period_month ⇒ not a duplicate; a normal
    new month's run must ingest every consultant."""
    assert client.post("/api/apex/ingest", json=make_payload("RUN-E"), headers=_hdr()).status_code == 201
    next_month = make_payload("RUN-F")
    next_month["period_month"] = "2026-06"
    r = client.post("/api/apex/ingest", json=next_month, headers=_hdr())
    assert r.status_code == 201
    assert r.json()["consultant_count"] == 2
    assert r.json()["excluded_duplicate_consultants"] == []


def test_no_secret_fields_persisted(client, state):
    """A stray secret-looking field in the body must never reach parsed_data —
    ingest only persists whitelisted fields (top-, consultant-, totals-level)."""
    payload = make_hexaflow_payload(run_ref="HEXA-CSI:no-secret")
    payload["api_key"] = "leak-me-not"                      # top-level
    payload["consultants"][0]["api_key"] = "leak-me-not"   # consultant-level
    payload["totals"]["token"] = "leak-me-not"             # totals-level
    payload["totals"]["secret"] = "leak-me-not"
    client.post("/api/apex/ingest", json=payload, headers=_hdr())
    serialized = repr(state.last_parsed)
    assert "leak-me-not" not in serialized
    assert API_KEY not in serialized


# ── statutory[] lines for MY / PH / SG / MM (feed_statutory) ─────────────────
def make_hspl_payload(statutory, run_ref="HEXA-CSI:2026-12:EOM:HSPL:test"):
    return {
        "run_ref": run_ref, "entity": "HSPL", "period_month": "2026-12",
        "generated_by": "lohan", "generated_at": "2026-12-20T00:00:00Z",
        "consultants": [
            {"consultant_id": "HEX-0054", "name": "Janice", "cost_centre": "Nokia",
             "gross": "4750.00", "basic": "4700.00", "net_salary": "3798.50",
             "ctc_hexa": "6073.94", "client_type": "CC", "statutory": statutory,
             "documents": []},
        ],
    }


def test_sg_statutory_as_hexaflow_sends_it(client, state):
    # Lohan, 2026-12-18: CPF, SHG, SDL, AWS for every consultant; flat fields 0.00.
    p = make_hspl_payload([
        {"code": "CPF", "employee": "950.00", "employer": "807.50"},
        {"code": "SHG", "employee": "1.50", "employer": "0.00"},
        {"code": "SDL", "employee": "0.00", "employer": "11.25"},
        {"code": "AWS", "employee": "0.00", "employer": "459.90"},
    ])
    p["consultants"][0].update({"epf_employee": "0.00", "epf_employer": "0.00", "hrdf": "0.00"})
    r = client.post("/api/apex/ingest", json=p, headers=_hdr())
    assert r.status_code == 201, r.json()
    emp = state.last_parsed["entities"][0]["employees"][0]
    assert (emp["epfEmployee"], emp["epfEmployer"], emp["hrdf"], emp["shg"]) == (950.0, 807.5, 11.25, 1.5)
    # gross − net is exactly the employee CPF + SHG
    assert round(4750 - 3798.5 - emp["epfEmployee"] - emp["shg"], 2) == 0
    # the 13th-month provision is not statutory: it is its own accrual line
    assert emp["awsAccrual"] == 459.9
    from app.routers import payroll_cases as pc
    assert dict(pc._csi_components(emp))["aws"] == 459.9
    assert "aws" not in pc._STATUTORY_COMPONENTS
    assert "awsPayout" not in emp


def _hspl_with_payout(payout):
    p = make_hspl_payload([
        {"code": "CPF", "employee": "950.00", "employer": "807.50"},
        {"code": "AWS", "employee": "0.00", "employer": "459.19"},
    ])
    p["consultants"][0]["aws_payout"] = payout
    return p


def test_sg_aws_payout_is_read(client, state):
    r = client.post("/api/apex/ingest", headers=_hdr(), json=_hspl_with_payout(
        {"wage": "4,700.00", "employer_cpf": "799.00", "sdl": "0.00", "provision_balance": "5510.28"}))
    assert r.status_code == 201, r.json()
    emp = state.last_parsed["entities"][0]["employees"][0]
    assert emp["awsPayout"] == {"wage": 4700.0, "employerCpf": 799.0, "sdl": 0.0, "provisionBalance": 5510.28}


@pytest.mark.parametrize("payout,needle", [
    ({"wage": "-1", "employer_cpf": "0", "sdl": "0", "provision_balance": "10"}, "negative wage"),
    ({"wage": "100", "employer_cpf": "0", "sdl": "0"}, "missing provision_balance"),
    ({"wage": "9999", "employer_cpf": "0", "sdl": "0", "provision_balance": "10"}, "more than gross"),
    ("4700", "must be an object"),
])
def test_sg_aws_payout_refusals(client, state, payout, needle):
    r = client.post("/api/apex/ingest", headers=_hdr(), json=_hspl_with_payout(payout))
    assert r.status_code == 422
    assert any(needle in e for e in r.json()["errors"]), r.json()


def test_aws_payout_only_for_singapore():
    from app.services import feed_statutory as fs
    out, problems = fs.aws_payout({"aws_payout": {"wage": "1"}}, "MM", "c")
    assert out is None and "only for Singapore" in problems[0]
    assert fs.aws_payout({}, "SG", "c") == (None, [])


def test_sg_aws_zero_is_accepted(client, state):
    r = client.post("/api/apex/ingest", headers=_hdr(), json=make_hspl_payload([
        {"code": "CPF", "employee": "950", "employer": "807.5"},
        {"code": "AWS", "employee": "0.00", "employer": "0.00"},
    ]))
    assert r.status_code == 201, r.json()


def test_mm_statutory_as_hexaflow_sends_it(client, state):
    # SSB, INCOME_TAX, SSB_EE_ER; income tax ALSO in the flat mtd — booked once.
    p = make_hspl_payload([
        {"code": "SSB", "employee": "0.00", "employer": "9000.00"},
        {"code": "INCOME_TAX", "employee": "0.00", "employer": "30409.00"},
        {"code": "SSB_EE_ER", "employee": "0.00", "employer": "6000.00"},
    ], run_ref="HEXA-CSI:2026-12:EOM:HMCL:test")
    p["entity"] = "HMCL"
    p["consultants"][0]["mtd"] = "30409.00"
    assert client.post("/api/apex/ingest", json=p, headers=_hdr()).status_code == 201
    emp = state.last_parsed["entities"][0]["employees"][0]
    assert (emp["socsoEmployee"], emp["socsoEmployer"], emp["mtd"]) == (0.0, 15000.0, 30409.0)


def test_mm_line_names_also_accepted(client, state):
    p = make_hspl_payload([{"code": "SSB_ER", "employer": "9000"}, {"code": "PIT_ER", "employer": "100"}],
                          run_ref="HEXA-CSI:2026-12:EOM:HMCL:lines")
    p["entity"] = "HMCL"
    assert client.post("/api/apex/ingest", json=p, headers=_hdr()).status_code == 201
    emp = state.last_parsed["entities"][0]["employees"][0]
    assert (emp["socsoEmployer"], emp["mtd"]) == (9000.0, 100.0)


def test_unknown_statutory_code_refuses_the_run(client, state):
    r = client.post("/api/apex/ingest", headers=_hdr(),
                    json=make_hspl_payload([{"code": "EPF", "employee": "1", "employer": "1"}]))
    assert r.status_code == 422 and r.json()["error_code"] == "STATUTORY_FEED_INVALID"
    assert "unknown SG code 'EPF'" in r.json()["errors"][0]
    assert state.last_parsed is None


def test_sg_run_without_any_statutory_is_refused(client, state):
    # The Oct/Nov HSPL shape: CTC above gross, every statutory figure 0.
    r = client.post("/api/apex/ingest", headers=_hdr(), json=make_hspl_payload(None))
    assert r.status_code == 422 and "no statutory figures" in r.json()["errors"][0]


def test_aws_alone_does_not_count_as_statutory(client, state):
    r = client.post("/api/apex/ingest", headers=_hdr(),
                    json=make_hspl_payload([{"code": "AWS", "employer": "459.90"}]))
    assert r.status_code == 422 and "no statutory figures" in r.json()["errors"][0]


def test_malaysian_statutory_list_is_not_read(client, state):
    # MY keeps its flat fields; a statutory[] (any codes) neither refuses nor double-counts.
    p = make_hexaflow_payload()
    p["consultants"][0]["statutory"] = [{"code": "SOCSO_EIS", "employee": "9", "employer": "21"}]
    assert client.post("/api/apex/ingest", json=p, headers=_hdr()).status_code == 201
    alice = state.last_parsed["entities"][0]["employees"][0]
    assert (alice["epfEmployer"], alice["socsoEmployer"]) == (130.0, 17.0)


def test_hci_run_as_hexaflow_sends_it(client, state):
    # HCI's first HexaFlow run (2026-12-30): seven lines, all must be read.
    p = make_hspl_payload([
        {"code": "SSS", "employee": "1000.00", "employer": "2030.00"},
        {"code": "PHILHEALTH", "employee": "1250.00", "employer": "1250.00"},
        {"code": "PAGIBIG", "employee": "200.00", "employer": "200.00"},
        {"code": "WITHHOLDING_TAX", "employee": "4500.00", "employer": "0.00"},
        {"code": "THIRTEENTH_MONTH", "employee": "0.00", "employer": "4166.67"},
        {"code": "LEAVE_ACCRUAL", "employee": "0.00", "employer": "1923.08"},
        {"code": "HMO", "employee": "0.00", "employer": "1500.00"},
    ], run_ref="HEXA-CSI:2026-12:EOM:HCI:test")
    p["entity"] = "HCI"
    r = client.post("/api/apex/ingest", json=p, headers=_hdr())
    assert r.status_code == 201, r.json()
    emp = state.last_parsed["entities"][0]["employees"][0]
    assert (emp["socsoEmployee"], emp["socsoEmployer"], emp["mtd"]) == (1000.0, 2030.0, 4500.0)
    assert (emp["awsAccrual"], emp["leaveAccrual"], emp["hmoEmployer"]) == (4166.67, 1923.08, 1500.0)

    from app.config import ORGS
    from app.routers import payroll_cases as pc
    comps = dict(pc._csi_components(emp))
    assert (comps["aws"], comps["leave"], comps["hmo"]) == (4166.67, 1923.08, 1500.0)
    accts = pc._CSI_ACCOUNTS[ORGS["HCI"]["id"]]
    lines, unmapped = pc._accrual_lines(pc._csi_components(emp), accts["cc"], accts["payable"],
                                        accts["statutory"], {})
    assert not unmapped
    got = {}
    for l in lines:
        got[(l["account_id"], l["debit_or_credit"])] = round(got.get((l["account_id"], l["debit_or_credit"]), 0) + l["amount"], 2)
    assert got[("2981447000002634720", "debit")] == 4166.67          # 13th Month Salary
    assert got[("2981447000004015734", "debit")] == 1923.08          # CC - Leave Encashment
    assert got[("2981447000004015774", "debit")] == 1500.0           # Insurance Expense - Consultant - CC
    assert got[("2981447000001748185", "credit")] == 1500.0          # HMO Payable
    assert got[("2981447000001597039", "credit")] == 4500.0          # PIT Payable
    dr = sum(l["amount"] for l in lines if l["debit_or_credit"] == "debit")
    cr = sum(l["amount"] for l in lines if l["debit_or_credit"] == "credit")
    assert round(dr, 2) == round(cr, 2)


def test_margin_uses_billing_less_ctc_client_when_no_fee_is_sent():
    # HexaFlow sends billing and CTC Client but no mgmt fee → the margin read 0.0%.
    from app.routers import payroll_cases as pc
    emps = [{"employeeId": "A", "name": "A", "grossSalary": 10000.0, "netSalary": 8000.0,
             "totalBilling": 12000.00, "ctcClient": 10000.00, "mgmtFee": 0},
            {"employeeId": "B", "name": "B", "grossSalary": 5000.0, "netSalary": 4000.0,
             "totalBilling": 6000.00, "ctcClient": 5000.00, "mgmtFee": 0}]
    cd = pc._build_check_data([{"sheetName": "HCSSB", "employees": emps}])
    assert cd["totalMgmtFee"] == cd["totalGP"] == 3000.0
    assert cd["gpMarginPct"] == round(3000 / 18000 * 100, 2)
    assert cd["markupPct"] == 20.0
    assert cd["mgmtFeeDerivedCount"] == 2
    # a fee that IS given is used as is
    emps[0]["mgmtFee"] = 1500.0
    cd = pc._build_check_data([{"sheetName": "HCSSB", "employees": emps}])
    assert cd["totalMgmtFee"] == 2500.0 and cd["mgmtFeeDerivedCount"] == 1


def test_resend_refreshes_only_the_margin_figures():
    from app.routers import payroll_cases as pc

    class _DB:
        def __init__(self): self.updates = []
        def from_(self, _t): return self
        def update(self, p): self.updates.append(p); return self
        def eq(self, *_a): return self
        def execute(self): return None
    emps = [{"employeeId": "A", "name": "A", "totalBilling": 12000.0, "ctcClient": 10000.0, "mgmtFee": 0}]
    kase = {"id": "c1", "type": "CSI", "entity": "HCSSB",
            "parsed_data": {"entities": [{"sheetName": "HCSSB", "employees": emps}]},
            "check_data": {"gpMarginPct": 0.0, "markupPct": 0.0, "totalMgmtFee": None, "flagCount": 0,
                           "flags": [], "netSalaryTotal": 8000.0}}
    db = _DB()
    out = pc._refresh_margin_figures(db, kase)
    cd = out["check_data"]
    assert (cd["gpMarginPct"], cd["markupPct"], cd["totalMgmtFee"]) == (16.67, 20.0, 2000.0)
    assert cd["netSalaryTotal"] == 8000.0 and cd["flagCount"] == 0     # nothing else touched
    assert db.updates == [{"check_data": cd}]
