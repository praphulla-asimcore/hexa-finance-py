"""Step 2 of an ingested CSI case: the whole CSI as a table, tick and sight."""
from test_ap import _FakeDB, _Q, _client
from app.routers import payroll_cases as pc


class _SQ(_Q):
    def single(self):
        self._single = True
        return self

    def in_(self, *_a):
        return self

    def execute(self):
        r = super().execute()
        if getattr(self, "_single", False):
            r.data = r.data[0] if r.data else None
        return r


class _DB(_FakeDB):
    def from_(self, t):
        return _SQ(self, t)


def _emp(i, net):
    return {"employeeId": f"C{i}", "name": f"Consultant {i}", "costCentre": "ACME", "clientType": "CC",
            "category": "Local", "grossSalary": net + 500, "netSalary": net, "ctcHexa": net + 900,
            "bankAccountNumber": "123"}


def _setup(monkeypatch):
    db = _DB()
    db.tables["payroll_cases"] = [{
        "id": "k1", "reference": "CSI-HSSB-202612", "type": "CSI", "entity": "HSSB", "entity_name": "HSSB",
        "period": "202612", "status": "documents_pending_review",
        "parsed_data": {"entities": [{"sheetName": "HSSB", "employees": [_emp(1, 4000), _emp(2, 6000), _emp(3, 5000)]}]},
    }]
    monkeypatch.setattr(pc, "get_db", lambda: db)
    built = []
    monkeypatch.setattr(pc, "_build_check_data", lambda ents, **kw: built.append(ents) or {"ctcTotal": 1, "grossPayrollTotal": 1, "netSalaryTotal": 1, "consultantCount": 3, "flagCount": 0})
    return db, built


def test_table_lists_every_consultant_with_amounts_and_totals(monkeypatch):
    _setup(monkeypatch)
    t = pc._csi_table(pc.get_db().tables["payroll_cases"][0], {"C2": {"status": "sighted", "sighted_by": "A"}}, [])
    assert [r["id"] for r in t["rows"]] == ["C1", "C2", "C3"]
    assert t["totals"]["net"] == 15000 and t["totals"]["count"] == 3 and t["totals"]["sighted"] == 1
    assert t["rows"][1]["status"] == "sighted"


def test_sight_ticked_then_case_moves_on_when_all_marked(monkeypatch):
    db, built = _setup(monkeypatch)
    c = _client("preparer")
    r = c.post("/cases/k1/sight-selected", data={"consultant_ids": ["C1", "C3"], "status": "sighted"})
    assert r.status_code == 200
    marks = {s["employee_id"]: s["status"] for s in db.tables["consultant_sighting"]}
    assert marks == {"C1": "sighted", "C3": "sighted"}
    assert db.tables["payroll_cases"][0]["status"] == "documents_pending_review" and not built

    c.post("/cases/k1/sight-selected", data={"consultant_ids": ["C2"], "status": "missing"})
    assert db.tables["payroll_cases"][0]["status"] == "uploaded" and built
    events = [a.get("event_type") for a in db.tables.get("payroll_audit_log", [])]
    assert "SIGHT_SELECTED" in events and "SIGHTING_COMPLETE" in events


def test_unknown_ids_and_bad_status_are_ignored(monkeypatch):
    db, _ = _setup(monkeypatch)
    c = _client("preparer")
    c.post("/cases/k1/sight-selected", data={"consultant_ids": ["NOPE"], "status": "sighted"})
    assert not db.tables.get("consultant_sighting")
    r = c.post("/cases/k1/sight-selected", data={"consultant_ids": ["C1"], "status": "approved"})
    assert "Unknown sighting status" in r.text and not db.tables.get("consultant_sighting")


def test_step2_renders_the_table(monkeypatch):
    _setup(monkeypatch)
    r = _client("preparer").get("/cases/k1", headers={"HX-Request": "true"})
    assert r.status_code == 200
    assert "csi-sight-form" in r.text and "Consultant 3" in r.text and "15,000.00" in r.text


def test_rows_sharing_an_employee_id_do_not_stall_sighting(monkeypatch):
    """A PTHIT pay file keyed on the KTP repeated one KTP on several people
    (Dec 2026): sighting is stored per ID, so counting rows never completed."""
    db, built = _setup(monkeypatch)
    twin = dict(_emp(1, 3000), name="Someone Else")          # same Employee ID as Consultant 1
    blank = dict(_emp(9, 1000), employeeId="")                # no ID: cannot be sighted at all
    db.tables["payroll_cases"][0]["parsed_data"]["entities"][0]["employees"] += [twin, blank]
    assert pc._sightable_total(db.tables["payroll_cases"][0]["parsed_data"]["entities"]) == 3
    c = _client("preparer")
    c.post("/cases/k1/sight-selected", data={"consultant_ids": ["C1", "C2", "C3"], "status": "sighted"})
    assert db.tables["payroll_cases"][0]["status"] == "uploaded" and built
