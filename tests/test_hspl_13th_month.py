"""HSPL 13th month (AWS): the monthly provision, the payout at contract end,
and the December 2026 manual-booking cut-over (Finance and Lohan, 2026-12-21).
Pure logic plus _auto_book_accruals up to the first Zoho call."""
import asyncio

import pytest

from app.config import ORGS
from app.routers import payroll_cases as pc

HSPL = ORGS["HSPL"]["id"]
AWS_ID = "2725179000099999999"   # stand-in until Finance confirms the real ID


@pytest.fixture
def aws_account(monkeypatch):
    cc = {**pc._CSI_ACCOUNTS[HSPL]["cc"], "aws": AWS_ID}
    monkeypatch.setitem(pc._CSI_ACCOUNTS, HSPL, {**pc._CSI_ACCOUNTS[HSPL], "cc": cc})
    return pc._CSI_ACCOUNTS[HSPL]


def _sums(lines):
    out = {}
    for l in lines:
        key = (l["account_id"], l["debit_or_credit"])
        out[key] = round(out.get(key, 0) + l["amount"], 2)
    return out


def _balanced(lines):
    dr = sum(l["amount"] for l in lines if l["debit_or_credit"] == "debit")
    cr = sum(l["amount"] for l in lines if l["debit_or_credit"] == "credit")
    return round(dr, 2) == round(cr, 2)


# A monthly row (Janice, November) and her payout month.
MONTH = {"employeeId": "HEX-0054", "name": "Janice", "netSalary": 3798.50,
         "epfEmployee": 950.0, "epfEmployer": 807.5, "hrdf": 11.25, "shg": 1.5, "awsAccrual": 459.19}
PAYOUT = {**MONTH, "netSalary": 7558.50, "epfEmployee": 1890.0, "epfEmployer": 1606.5,
          "awsPayout": {"wage": 4700.0, "employerCpf": 799.0, "sdl": 0.0, "provisionBalance": 5499.0}}


def _lines(emp, accts):
    comps = pc._csi_components(emp)
    return pc._accrual_lines(comps, accts["cc"], accts["payable"], accts["statutory"], {},
                             aws=pc._aws_payout(emp, comps))


def test_monthly_aws_debits_13th_month_and_credits_accrued_salary(aws_account):
    lines, unmapped = _lines(MONTH, aws_account)
    assert unmapped == [] and _balanced(lines)
    s = _sums(lines)
    assert s[(AWS_ID, "debit")] == 459.19
    assert s[(aws_account["payable"], "credit")] == round(3798.50 + 459.19, 2)


def test_payout_matching_provision_clears_accrued_salary(aws_account):
    lines, unmapped = _lines(PAYOUT, aws_account)
    assert unmapped == [] and _balanced(lines)
    s = _sums(lines)
    cc, pay = aws_account["cc"], aws_account["payable"]
    # credits are whole: the bank pays full net, CPF is remitted in full
    assert s[(pay, "credit")] == round(7558.50 + 459.19, 2)
    assert s[(aws_account["statutory"]["epf"], "credit")] == 1890.0 + 1606.5
    # the payout (wage + employer CPF) comes out of Accrued Consultant Salary, not cost
    assert s[(pay, "debit")] == 5499.0
    assert s[(cc["basic"], "debit")] == round(7558.50 - 4700, 2)
    assert s[(cc["epf"], "debit")] == round(1890 + 1606.5 - 799, 2)
    assert s[(AWS_ID, "debit")] == 459.19          # this month's provision only
    assert pc._aws_differences([PAYOUT]) == {}


def test_leftover_is_reversed_to_13th_month_not_income(aws_account):
    emp = {**PAYOUT, "awsPayout": {**PAYOUT["awsPayout"], "provisionBalance": 5510.28}}
    lines, _ = _lines(emp, aws_account)
    assert _balanced(lines)
    s = _sums(lines)
    assert s[(aws_account["payable"], "debit")] == round(5499.0 + 11.28, 2)
    assert s[(AWS_ID, "credit")] == 11.28
    d = pc._aws_differences([emp])["HEX-0054"]
    assert (d["leftover"], d["shortfall"]) == (11.28, 0)


def test_shortfall_is_cost_of_the_month(aws_account):
    emp = {**PAYOUT, "awsPayout": {**PAYOUT["awsPayout"], "provisionBalance": 5000.0}}
    lines, _ = _lines(emp, aws_account)
    assert _balanced(lines)
    s = _sums(lines)
    assert s[(aws_account["payable"], "debit")] == 5000.0          # all the provision there is
    assert s[(AWS_ID, "debit")] == round(459.19 + 499.0, 2)        # provision + shortfall
    assert pc._aws_differences([emp])["HEX-0054"]["shortfall"] == 499.0


def test_payout_only_month_takes_employee_cpf_off_the_cpf_line(aws_account):
    # Left before the month: the run pays only the 13th month.
    emp = {"employeeId": "X", "name": "X", "netSalary": 3760.0, "epfEmployee": 940.0, "epfEmployer": 799.0,
           "awsPayout": {"wage": 4700.0, "employerCpf": 799.0, "sdl": 0.0, "provisionBalance": 5499.0}}
    lines, _ = _lines(emp, aws_account)
    assert _balanced(lines)
    s = _sums(lines)
    cc = aws_account["cc"]
    assert (cc["basic"], "debit") not in s and (cc["epf"], "debit") not in s   # no new cost at all
    assert s[(aws_account["payable"], "debit")] == 5499.0
    assert s[(aws_account["payable"], "credit")] == 3760.0


def test_payout_inconsistent_with_cpf_line_is_a_problem():
    emp = {**PAYOUT, "awsPayout": {**PAYOUT["awsPayout"], "employerCpf": 5000.0}}
    assert "CPF" in pc._aws_payout(emp, pc._csi_components(emp))["problem"]


# ── _auto_book_accruals ────────────────────────────────────────────────────────

async def _boom(*_a, **_k):
    raise AssertionError("must not reach Zoho")


class _LogDB:
    """payroll_audit_log reads only."""
    def __init__(self, logs):
        self.logs = logs
    def from_(self, _t):
        return self
    def select(self, *_a):
        return self
    def eq(self, *_a):
        return self
    def execute(self):
        return type("R", (), {"data": self.logs})()


def _case(period, emp):
    return {"id": "c-00000001", "type": "CSI", "entity": "HSPL", "period": period, "reference": "R",
            "parsed_data": {"entities": [{"sheetName": "HSPL", "employees": [
                {"costCentre": "Nokia", "clientType": "CC", "socsoLindungSent": False, **emp}]}]}}


@pytest.mark.parametrize("period", ["2026-11", "2026-12", "202612-EOM"])
def test_hspl_2026_is_booked_manually(monkeypatch, period):
    monkeypatch.setattr(pc, "fetch_reporting_tags", _boom)
    res = asyncio.run(pc._auto_book_accruals(_case(period, PAYOUT), None))
    assert res["success"] and res["manual"] and res["journal_ids"] == []


def test_hspl_2027_refuses_without_the_13th_month_account(monkeypatch):
    monkeypatch.setattr(pc, "fetch_reporting_tags", _boom)
    res = asyncio.run(pc._auto_book_accruals(_case("2027-01", MONTH), None))
    assert not res["success"] and "cc.aws (13th Month Salary)" in res["error"]


def test_difference_waits_for_finance_review(monkeypatch, aws_account):
    monkeypatch.setattr(pc, "fetch_reporting_tags", _boom)
    emp = {**PAYOUT, "awsPayout": {**PAYOUT["awsPayout"], "provisionBalance": 5510.28}}
    res = asyncio.run(pc._auto_book_accruals(_case("2027-07", emp), _LogDB([])))
    assert not res["success"] and "Finance must review" in res["error"]
    diffs = res["aws_review"]
    # reviewed → goes on to Zoho (here: the stub)
    ok = _LogDB([{"event_type": "AWS_DIFF_APPROVED", "metadata": {"differences": diffs}}])
    res = asyncio.run(pc._auto_book_accruals(_case("2027-07", emp), ok))
    assert "must not reach Zoho" in res["error"]
    # a review of other figures doesn't count
    stale = {"HEX-0054": {**diffs["HEX-0054"], "leftover": 1.0}}
    res = asyncio.run(pc._auto_book_accruals(_case("2027-07", emp), _LogDB(
        [{"event_type": "AWS_DIFF_APPROVED", "metadata": {"differences": stale}}])))
    assert "Finance must review" in res["error"]


def test_other_entities_unaffected():
    emp = {"netSalary": 100.0}
    assert dict(pc._csi_components(emp))["aws"] == 0
    assert pc._aws_payout(emp, pc._csi_components(emp)) is None
