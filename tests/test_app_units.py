"""20 unit tests for Hexa Finance's money-critical pure logic.

No DB, network, or browser — these exercise the functions that decide who gets
paid, how much, into which account, and in what bank-file format. They run with
`python -m pytest tests/test_app_units.py`.

Grouped: bank-file field formatting (1-11), the RCGEN2 .txt builder (12-15),
consultant matching incl. the wrong-account incident (16-18), and the
RCGEN2↔CSI cross-check (19-20).
"""
from app.services import bank_files as bf
from app.services.bank_crosscheck import crosscheck_csi_vs_xlsm


# Consultant DB used across matching/cross-check tests. HS149 → Nazarul.
AIRTABLE = [
    {"employeeNumber": "HS149", "employeeId": "", "name": "Muhammad Nazarul Akram Bin Mohd Ruslan",
     "bankName": "Maybank", "accountNo": "162674114843", "idNumber": "920202145593",
     "idType": "NRIC", "favouriteBeneficiaryCode": "F1"},
    {"employeeNumber": "HS164", "employeeId": "", "name": "Azran Bin Azizan",
     "bankName": "Maybank", "accountNo": "164481184558", "idNumber": "790302095017",
     "idType": "NRIC", "favouriteBeneficiaryCode": "F2"},
]


def _benef(emp_id, name, amount, account, fav):
    return {"seq": 100, "employeeId": emp_id, "employeeCode": emp_id, "favouriteBeneficiaryCode": fav,
            "name": name, "costCentre": "GCI", "amount": amount, "accountNumber": account,
            "bankName": "Maybank", "bankCode": "MBBEMYKL", "paymentMode": "IT", "email": "",
            "idNumber": "", "idType": "NRIC", "advicePrefix": "x", "entity": "HSSB", "matched": True}


# ── 1-11: bank-file field formatting ─────────────────────────────────────────
def test_01_bank_name_to_code_known_and_unknown():
    assert bf.bank_name_to_code("CIMB Bank") == "CIBBMYKL"
    assert bf.bank_name_to_code("Maybank") == "MBBEMYKL"
    assert bf.bank_name_to_code("Some Other Bank") == ""
    assert bf.bank_name_to_code("") == ""


def test_02_payment_mode_maybank_is_it_others_ig():
    assert bf._payment_mode("MBBEMYKL") == "IT"   # intrabank
    assert bf._payment_mode("PBBEMYKL") == "IG"   # IBG to another bank
    assert bf._payment_mode("") == "IG"


def test_03_strip_spaces_and_dashes():
    assert bf._strip_spaces_dashes("900101-01-5523") == "900101015523"
    assert bf._strip_spaces_dashes("1234 5678") == "12345678"
    assert bf._strip_spaces_dashes("") == ""


def test_04_split_name_short_keeps_full_in_name1():
    assert bf._split_name("Tan Gaik Lan") == ("Tan Gaik Lan", "")


def test_05_split_name_long_overflows_into_name2():
    full = "Shahrul Asmanizan Bin Zu Hanwa At Zul Anwar Bin Abdullah Rahman"
    name1, name2 = bf._split_name(full)
    assert len(name1) <= 40
    assert name2  # overflow exists
    assert (name1 + " " + name2) == full  # order preserved, nothing lost


def test_06_client_initials_multiword_vs_single():
    assert bf._client_initials("Global Convergence Inc") == "GCI"
    assert bf._client_initials("Nokia") == "Nokia"


def test_07_advice_detail_format():
    assert bf._advice_detail("Global Convergence Inc", "Muhammad Nazarul Akram", "0626") \
        == "GCI_Muhammad_Nazarul_0626"


def test_08_id_fields_nric_inferred_from_12_digits():
    assert bf._id_fields("920202-14-5593") == ("920202145593", "", "")  # → New IC field


def test_09_id_fields_passport_inferred_single_letter_prefix():
    assert bf._id_fields("E3727823") == ("", "", "E3727823")  # → Passport field


def test_10_id_fields_business_reg_for_two_letter_prefix():
    assert bf._id_fields("AB1234567") == ("", "AB1234567", "")  # → Business Reg field


def test_11_id_type_overrides_number_format_inference():
    # A passport-looking value typed as NRIC must land in the New IC field.
    assert bf._id_fields("E3727823", "NRIC") == ("E3727823", "", "")
    # And a numeric value typed as Passport must land in the Passport field.
    assert bf._id_fields("123456", "Passport") == ("", "", "123456")


def test_11b_business_registration_type_overrides_12_digit_nric_inference():
    # A new-format 12-digit SSM company number is otherwise indistinguishable
    # from a 12-digit NRIC — explicit type must force it into Business Reg.
    assert bf._id_fields("202001012345", "Business Registration") == ("", "202001012345", "")


# ── 12-15: RCGEN2 .txt builder ───────────────────────────────────────────────
def test_12_rcgen_token_is_deterministic():
    a = bf._rcgen_token("RCgen.txt", 1000, 12345)
    b = bf._rcgen_token("RCgen.txt", 1000, 12345)
    assert a == b and a  # stable and non-empty


def test_13_build_dp_txt_has_header_body_advice_trailer():
    fn, txt = bf.build_dp_txt(
        [_benef("HS164", "Azran Bin Azizan", 7268.20, "164481184558", "F2")],
        "04062026", "0626", 1000, ["a@b.com"])
    lines = [l for l in txt.split("\r\n") if l]
    assert fn.startswith("RCgen_Payment_DP_") and fn.endswith(".txt")
    assert lines[0].startswith("00|")          # header
    assert any(l.startswith("01|") for l in lines)   # body
    assert any(l.startswith("02|PA|") for l in lines)  # advice (email present)
    assert lines[-1].startswith("99|")         # trailer


def test_14_build_dp_txt_skips_zero_amount_and_missing_account():
    benef = [
        _benef("A", "Pay Me", 100.0, "111", "F1"),
        _benef("B", "Zero Pay", 0.0, "222", "F2"),      # amount 0 → skipped
        _benef("C", "No Account", 50.0, "", "F3"),       # no account → skipped
    ]
    _, txt = bf.build_dp_txt(benef, "04062026", "0626", 1000, [])
    bodies = [l for l in txt.split("\r\n") if l.startswith("01|")]
    assert len(bodies) == 1  # only the one valid payee


def test_15_build_dp_txt_trailer_count_and_total_match_bodies():
    benef = [
        _benef("A", "Alpha", 100.00, "111", "F1"),
        _benef("B", "Beta", 250.50, "222", "F2"),
    ]
    _, txt = bf.build_dp_txt(benef, "04062026", "0626", 1000, [])
    trailer = [l for l in txt.split("\r\n") if l.startswith("99|")][0].split("|")
    assert trailer[1] == "2"            # count
    assert trailer[2] == "350.50"       # summed amount


# ── 16-18: consultant matching (the wrong-account incident) ──────────────────
def test_16_mistyped_employee_id_does_not_match_wrong_person():
    azeean = {"employeeId": "HS149", "name": "Azeean Norain Nadzwani Binti Nazarudin"}
    assert bf.match_consultant(azeean, AIRTABLE) is None


def test_17_correct_id_with_nickname_still_matches():
    # CSI short name + correct ID corroborate the same person.
    assert bf.match_consultant({"employeeId": "HS164", "name": "Azran"}, AIRTABLE)["employeeNumber"] == "HS164"
    # An unrelated name with no ID never matches (no loose substring matching).
    assert bf.match_consultant({"employeeId": "", "name": "Lim"}, AIRTABLE) is None


def test_18_id_conflict_reports_the_real_owner():
    azeean = {"employeeId": "HS149", "name": "Azeean Norain Nadzwani Binti Nazarudin"}
    conflict = bf.id_conflict(azeean, AIRTABLE)
    assert conflict is not None
    assert conflict["name"] == "Muhammad Nazarul Akram Bin Mohd Ruslan"


# ── 19-20: RCGEN2 ↔ CSI cross-check ──────────────────────────────────────────
def test_19_crosscheck_detects_the_wrong_payee():
    xlsm = bf._fill_rcms_template(
        [_benef("HS149", "Muhammad Nazarul Akram Bin Mohd Ruslan", 2825.95, "162674114843", "F1")],
        "04062026", "0626", ["a@b.com"])
    entities = [{"sheetName": "HSSB", "employees": [
        {"name": "Azeean Norain Nadzwani Binti Nazarudin", "employeeId": "HS149", "netSalary": 2825.95},
    ]}]
    res = crosscheck_csi_vs_xlsm(xlsm, entities, AIRTABLE, excluded=[])
    assert res["ok"] is False
    assert any(i["code"] == "IDENTITY_MISMATCH" for i in res["issues"])


def test_20_crosscheck_passes_a_clean_file():
    xlsm = bf._fill_rcms_template(
        [_benef("HS164", "Azran Bin Azizan", 7268.20, "164481184558", "F2")],
        "04062026", "0626", ["a@b.com"])
    entities = [{"sheetName": "HSSB", "employees": [
        {"name": "Azran Bin Azizan", "employeeId": "HS164", "netSalary": 7268.20},
    ]}]
    res = crosscheck_csi_vs_xlsm(xlsm, entities, AIRTABLE, excluded=[])
    assert res["ok"] is True
    assert res["summary"] == "RCGEN2 matches with CSI"


# ── 21: accrual journal date by cycle (period = wage month) ───────────────────
def test_21_accrual_date_posts_at_end_of_period_month_for_next_month_cycles():
    from app.routers.payroll_cases import _compute_journal_date as jd
    # 7th/15th are paid the following month, but wages belong to the period
    # month, so the accrual posts at the end of the period month — not prior.
    assert jd("202605-7th")  == "2026-05-31"
    assert jd("202605-15th") == "2026-05-31"
    # Same-month cycles are unchanged.
    assert jd("202605-25th") == "2026-05-25"
    assert jd("202605-EOM")  == "2026-05-31"
    # January period must stay in January (no wrap to the prior year).
    assert jd("202601-7th")  == "2026-01-31"


# ── Malaysia, 29 Dec 2026: Staff Payroll, at most RM 250,000 per bulk file ───
def test_my_payroll_split_into_files_of_at_most_250k_without_splitting_a_payee():
    bens = [_benef(f"E{i}", f"Person {i}", amt, f"16448118{i:04d}", "F") for i, amt in
            enumerate([120_000, 100_000, 60_000, 250_000, 0, 1_000])]
    bens[4]["accountNumber"] = ""                     # unpaid → never in a file
    parts = bf.split_by_file_cap(bens)
    assert [round(sum(b["amount"] for b in p)) for p in parts] == [220_000, 60_000, 250_000, 1_000]
    assert all(sum(b["amount"] for b in p) <= bf.MY_BULK_FILE_CAP for p in parts)


def test_my_staff_payroll_txt_uses_the_staff_payroll_product():
    b = [_benef("HS164", "Azran Bin Azizan", 7268.20, "164481184558", "F2")]
    fn, txt = bf.build_dp_txt(b, "04062026", "0626", 1000, ["a@b.com", "c@d.com"], staff_payroll=True)
    assert fn.startswith("RCgen_Payment_SP_")
    body = next(l for l in txt.split("\r\n") if l.startswith("01|")).split("|")
    advice = next(l for l in txt.split("\r\n") if l.startswith("02|")).split("|")
    assert body[2] == "Staff Payroll" and body[11] == "7268.20"
    assert advice[20:39] == [""] * 19                 # Staff Payroll: no Email 2-20
    _fn, dp = bf.build_dp_txt(b, "04062026", "0626", 1000, ["a@b.com"])
    assert next(l for l in dp.split("\r\n") if l.startswith("01|")).split("|")[2] == "Domestic Payments (MY)"


def test_my_parts_are_staff_payroll_workbooks_that_add_up():
    import base64, io, openpyxl
    from app.services.bank_crosscheck import read_xlsm_payment_rows

    class _NoCounter:
        def rpc(self, *a, **k): raise RuntimeError("no counter")
        def from_(self, *a, **k): raise RuntimeError("no counter")
    bens = [_benef(f"E{i}", f"Person {i}", 90_000.55, f"16448118{i:04d}", "F") for i in range(5)]
    parts, issues = bf.build_my_staff_payroll_parts(_NoCounter(), bens, "04062026", "0626", [], "CSI-X")
    assert not issues and [p["count"] for p in parts] == [2, 2, 1]
    assert round(sum(p["total"] for p in parts), 2) == round(5 * 90_000.55, 2)
    assert parts[0]["xlsmName"] == "RCMS_Payment_SP_CSI-X_04062026_1of3.xlsm"
    wb = openpyxl.load_workbook(io.BytesIO(base64.b64decode(parts[0]["xlsm"])))
    assert wb["Staff Payroll"]["G2"].value == "Staff Payroll"
    assert wb["Staff Payroll"].cell(5, 5).value == 90_000.55
    assert wb["Domestic Payments"].max_row <= 4 or wb["Domestic Payments"].cell(5, 5).value is None
    rows = read_xlsm_payment_rows(base64.b64decode(parts[1]["xlsm"]))
    assert [r["amount"] for r in rows] == [90_000.55, 90_000.55]


def test_my_payee_alone_over_250k_is_flagged():
    class _NoCounter:
        def rpc(self, *a, **k): raise RuntimeError("no counter")
        def from_(self, *a, **k): raise RuntimeError("no counter")
    parts, issues = bf.build_my_staff_payroll_parts(
        _NoCounter(), [_benef("E1", "Big Pay", 260_000, "164481180001", "F")], "04062026", "0626", [], "X")
    assert [i["code"] for i in issues] == ["OVER_FILE_CAP"]
