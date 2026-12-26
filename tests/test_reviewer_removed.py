"""A case sent for check approval before its entity's reviewer step was removed
(HNPL, 2026-10-28; PTHIT until 2026-12-25) moves on to the final approver instead of waiting forever
on the old reviewer's link."""
import asyncio

from app.config import APPROVERS
from app.routers import payroll_cases as pc


class _Q:
    def __init__(self, db, table):
        self.db, self.table, self.filters, self.op, self.payload = db, table, [], "select", None

    def select(self, *_a, **_k):
        return self

    def update(self, payload):
        self.op, self.payload = "update", payload
        return self

    def insert(self, payload):
        self.op, self.payload = "insert", payload
        return self

    def eq(self, col, val):
        self.filters.append((col, val))
        return self

    def order(self, *_a, **_k):
        return self

    def single(self):
        return self

    def execute(self):
        rows = self.db.tables.setdefault(self.table, [])
        if self.op == "insert":
            rows.append(dict(self.payload))
            return type("R", (), {"data": [dict(self.payload)]})()
        hit = [r for r in rows if all(r.get(c) == v for c, v in self.filters)]
        if self.op == "update":
            for r in hit:
                r.update(self.payload)
        return type("R", (), {"data": [dict(r) for r in hit]})()


class _DB:
    def __init__(self, **tables):
        self.tables = tables

    def from_(self, table):
        return _Q(self, table)


def _parked(entity):
    kase = {"id": "c1", "reference": f"CSI-{entity}-202611-001", "entity": entity, "type": "CSI",
            "period": "202611", "status": "check_approval_sent", "check_data": {}}
    tok = {"case_id": "c1", "step": 3, "approver_role": "reviewer", "approver_name": "Ikhram Merican",
           "approver_email": "ikhram.merican@hexamatics.com", "token": "old", "status": "pending"}
    return kase, _DB(payroll_cases=[dict(kase)], payroll_approval_tokens=[tok], payroll_audit_log=[])


def _mute(monkeypatch):
    sent = []
    monkeypatch.setattr(pc, "email_check_approval", lambda to, *a, **k: sent.append(to))
    # The skip-a-removed-reviewer mechanism, as before 26 Dec 2026 (since then
    # Ali reviews CSI and Payroll for every entity via CASE_REVIEWER).
    monkeypatch.setattr(pc, "CASE_REVIEWER", None)
    return sent


def test_parked_case_moves_to_final_approver(monkeypatch):
    sent = _mute(monkeypatch)
    kase, db = _parked("HNPL")
    out = asyncio.run(pc._skip_removed_reviewer(db, kase, "tester"))
    assert out["status"] == db.tables["payroll_cases"][0]["status"] == "check_reviewer_approved"
    toks = {t["token"]: t for t in db.tables["payroll_approval_tokens"]}
    assert toks["old"]["status"] == "superseded"
    new = [t for t in toks.values() if t["token"] != "old"]
    assert len(new) == 1 and new[0]["approver_role"] == "final" and new[0]["status"] == "pending"
    assert new[0]["approver_email"] == APPROVERS["final"]["email"]
    assert sent == [APPROVERS["final"]["email"]]
    assert "CHECK_REVIEWER_STEP_REMOVED" in [l.get("event_type") for l in db.tables["payroll_audit_log"]]

    # Second call (poller, Resend, old link) is a no-op: no extra token or email.
    asyncio.run(pc._skip_removed_reviewer(db, kase, "tester"))
    assert len(db.tables["payroll_approval_tokens"]) == 2 and len(sent) == 1


def test_entities_that_keep_a_reviewer_are_untouched(monkeypatch):
    sent = _mute(monkeypatch)
    kase, db = _parked("HSSB")
    assert asyncio.run(pc._skip_removed_reviewer(db, kase, "tester")) is kase
    assert db.tables["payroll_cases"][0]["status"] == "check_approval_sent"
    assert db.tables["payroll_approval_tokens"][0]["status"] == "pending" and not sent


def test_old_reviewer_link_cannot_approve(monkeypatch):
    sent = _mute(monkeypatch)
    kase, db = _parked("HNPL")
    db.tables["payroll_approval_tokens"][0]["payroll_cases"] = kase
    monkeypatch.setattr(pc, "get_db", lambda: db)
    resp = asyncio.run(pc.email_approve("old", "approve"))
    assert b"reviewer step for HNPL has been removed" in resp.body
    assert db.tables["payroll_cases"][0]["status"] == "check_reviewer_approved"
    assert "check_reviewer_name" not in db.tables["payroll_cases"][0]
    assert sent == [APPROVERS["final"]["email"]]
