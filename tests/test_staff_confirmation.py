"""Internal payroll: confirm each person is paid this month (2026-12-30).
Not paid → out of the bank file only; remarks reach reviewer and approver."""
import asyncio

from app.routers import payroll_cases as pc
from app.services import bank_files as bf
from app.services import email as em


def _kase(conf=None):
    emps = [{"employeeId": "1", "name": "Staff One", "netSalary": 1000.0,
             "bankName": "Maybank", "bankAccount": "514123200001", "costCentre": "HSSB"},
            {"employeeId": "2", "name": "Staff Two", "netSalary": 2000.0,
             "bankName": "Maybank", "bankAccount": "514123200002", "costCentre": "HSSB"}]
    return {"id": "c1", "type": "PAYROLL", "entity": "HSSB", "reference": "PAY-HSSB-2026-12-001",
            "status": "uploaded", "payment_date": "2026-12-31",
            "parsed_data": {"entities": [{"sheetName": "HSSB", "employees": emps}],
                            **({"staffConfirmations": conf} if conf is not None else {})},
            "check_data": {}}


def test_progress_needs_everyone_marked():
    k = _kase({"1": {"status": "paid", "remarks": ""}})
    rows = pc._staff_rows(k)
    assert [r["status"] for r in rows] == ["paid", ""]
    assert not pc._staff_progress(rows)["complete"]
    k = _kase({"1": {"status": "paid"}, "2": {"status": "missing", "remarks": "On unpaid leave"}})
    p = pc._staff_progress(pc._staff_rows(k))
    assert p["complete"] and (p["paid"], p["missing"]) == (1, 1)


def test_summary_lists_not_paid_and_every_remark():
    k = _kase({"1": {"status": "paid", "remarks": "Joined 15th, prorated", "by": "A"},
               "2": {"status": "missing", "remarks": "Resigned", "by": "A"}})
    s = pc._staff_summary(k)
    assert [(r["employeeId"], r["status"], r["remarks"]) for r in s["rows"]] == [
        ("1", "paid", "Joined 15th, prorated"), ("2", "missing", "Resigned")]


def test_not_paid_left_out_of_bank_file_only(monkeypatch):
    k = _kase({"1": {"status": "paid"}, "2": {"status": "missing", "remarks": "Resigned"}})
    bk = pc._bank_kase(k)
    assert [e["employeeId"] for e in bk["parsed_data"]["entities"][0]["employees"]] == ["1"]
    assert len(k["parsed_data"]["entities"][0]["employees"]) == 2      # case itself (accrual) unchanged
    assert pc._bank_kase({**k, "type": "CSI"})["parsed_data"]["entities"][0]["employees"].__len__() == 2

    monkeypatch.setattr(bf, "next_rcgen_run_number", lambda db, *a, **kw: 5000)

    class _DB:
        def __init__(self): self.updates = []
        def from_(self, _t): return self
        def update(self, p): self.updates.append(p); return self
        def eq(self, *_a): return self
        def execute(self): return type("R", (), {"data": []})()
    db = _DB()
    asyncio.run(bf.generate_and_store_bank_files_payroll(bk, db, "t"))
    cd = db.updates[-1]["check_data"]
    assert cd["paymentApproval"]["payableCount"] == 1 and cd["paymentApproval"]["payableTotal"] == 1000.0


def test_approval_email_shows_not_paid_and_remarks(monkeypatch):
    sent = {}
    monkeypatch.setattr(em, "_send", lambda to, subj, body: sent.update(body=body))
    k = _kase()
    k["check_data"] = {"consultantCount": 2, "statutory": {}, "flags": [], "flagCount": 0,
                       "staffConfirmations": {"paid": 1, "missing": 1, "total": 2, "rows": [
                           {"employeeId": "2", "name": "Staff Two", "status": "missing",
                            "remarks": "Resigned <effective 20th>", "by": "Preparer"}]}}
    em.email_check_approval("x@y", "Ali", "First Reviewer", k, "a", "r")
    body = sent["body"]
    assert "1 paid · 1 not paid this month" in body
    assert "Not Paid This Month" in body and "Approved for Payment (1)" in body
    assert "Resigned &lt;effective 20th&gt;" in body                   # escaped
