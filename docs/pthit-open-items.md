# PTHIT (Indonesia) CSI — open items

Status as of 3 Nov 2026 (bank file updated 25 Nov 2026). The PTHIT CSI flow is built and was dry-run on the September 2026 pay file ("PTHIT CSI Template.xlsx") with Zoho and the database faked. Nothing has been posted to PTHIT's Zoho yet. Accounting follows "APEX Required Accounting Entries_PTHIT.xlsx". The rules are in `app/services/id_accounting.py`.

## To confirm with finance

Each item below is built one way today. Changing it is a small code change once finance answers.

| # | Question | What the system does today | Sep 2026 amount |
|---|----------|----------------------------|-----------------|
| 1 | Which account does **Non-Taxable Deduction** (column AE) credit? | Credits **KITAS(DP) Advance**. Finance's sheet lists two deduction accounts (Consultant Salary Advance, KITAS(DP) Advance) and the file has two deduction columns (Advance Deduction, Non-Taxable Deduction), so they were paired in order. The cell comments (excess hotel, penalty and lost laptop bag, excess Hanwha insurance) suggest this is probably wrong. | Rp 20.3M over 11 people |
| 2 | Where does a **negative net** go? These are rows where deductions exceed pay; the file sets Net to 0 and notes "deducted from Oct26 prorate salary". | Debits **Consultant Salary Advance**, the same account next month's Advance Deduction credits, so the recovery clears it. Step 2 flags these as `NET_CARRIED_FORWARD`. | Rp 55.4M over 3 Huawei people |
| 3 | Are **SUBEX consultants** booked as a normal accrual, or as the intercompany entry (DR Amount Due from Related Party_HSPL / CR Bank)? | Normal accrual: DR **Salary CTC - HSPL** (renamed in Zoho from "Salary CTC - Subex" on 6 Oct 2026), then the payment clears Accrued Salaries and Wages. The intercompany entries are not automated. | Rp 467.1M over 9 people (5 paid in USD) |
| 4 | Who are **Huawei's 4 ICs**? Finance books them consultant-wise on Salary CTC - Huawei IC, but the file has no marker for them. | All Huawei people book to Salary CTC - Huawei. Writing **IC** in the Status column (C) books that person separately. | — |
| 5 | Is "Applications" in finance's sheet the **Amdocs** client? | "Applications" and "Amdocs" both map to Salary CTC - Amdocs. Neither appears in the September file. | — |
| 6 | How should **Non-Taxable Addition** (column AD) be booked? Example: a penalty refunded from July. | Debits the client's Salary CTC account together with gross income. | Rp 13.5M over 4 people |
| 7 | **Payment journals:** is one journal per client, DR Accrued Salaries and Wages / CR Bank_Mandiri_IDR, right? Finance's sheet gives no payment entry outside intercompany. | Built that way. USD payees go in a USD journal against Bank_Mandiri_USD at the file's MoF rate. | Rp 11.89B over 387 payees |
| 8 | **Revenue accrual** for Huawei / Applications / Wipro / Ericsson: where does the billing amount come from? | Not posted, because the pay file has no billing columns. Step 3 records it as "not applicable". | — |
| 9 | Is **Novartis** a revenue-accrual client? It isn't on either list in finance's sheet. | No revenue accrual is posted for any client today (see 8), so this doesn't affect anything yet. | — |

## Bank Mandiri upload — to confirm

| # | Question | What the system does today |
|---|----------|----------------------------|
| B1 | **Online limit:** is there a per-transfer cap on Online? In Sep, 11 other-bank payees are over Rp 50M (largest Rp 243.5M). Should large amounts go BI FAST (up to Rp 250M), SKN or RTGS instead? | Every other-bank payee goes **Online**, as on finance's sample. |
| B2 | ~~**Bank codes**~~ — answered 25 Nov: Mandiri's "List of Bank Codes" sheet (in "PTHIT_Bank Details.xlsx", updated 4 Oct 2024) is now in `app/services/id_bank_codes.py`. | Exact name match against that list (138 banks) plus a few short forms. "Bank Mandiri Taspen" (SIHBIDJ1) is not treated as Mandiri, and shariah units get their own codes. A bank name that doesn't match exactly, or matches more than one code, goes on the manual list. |
| B3 | **USD debit account:** the full Bank_Mandiri_USD account number (Zoho shows only xxxx3658). | USD payees (5 in Sep) stay on the manual list. Once the number is set (`MANDIRI_USD_DEBIT_ACCOUNT`), a second USD file can be added. |
| B4 | **Mandiri accounts not 13 digits:** 29 in Sep. 25 of them are 12 digits starting "700", most likely a lost leading 0 ("0700…"). | Not fixed up. They go on the manual list until the account is corrected in the pay file. |

## Not automated — finance to decide whether it should be

- **Huawei "Accrued Salaries and Wages (Accrued in previous month)"** (DR and CR lines in finance's sheet): the file doesn't show which amounts were accrued the month before.
- **THR (Already paid)** (column AG): no account in finance's entries. A row with a value here is refused and blocks the accrual until the account is decided. It is zero in September.
- **Negative "Resigned Annualized PPh21"** for two people who resigned without notice (−Rp 30.2M and −Rp 1.2M): this is not part of their pay, so it is not booked. Zoho has "Other Payables - FY 2025- Resigned Employees (PPh 21 annualisation)" if finance wants it booked.
- **Intercompany entries** with HSPL (amounts received from HSPL, paying HSPL invoices): see item 3.

## To fix in the September pay file (shown as Step 2 flags)

- **Duplicate KTP/Passport number:** two different people (xFusion) carry the same number (`DUPLICATE_EMPLOYEE`).
- **Bank Mandiri account not 13 digits:** 29 payees (see B4). They're on the manual list, not in the upload file.
- **Account number with a letter in it:** one Huawei payee, e.g. `…5376S` (`BANK_DETAILS_CHECK`). The person is still on the payment list, with a warning.
- **No bank details:** one Multiplier payee, whose Bank Transfer cell holds only the name (`MISSING_BANK_ACCOUNT`). They are left off the payment list and the payment journal until fixed.
- **Negative net:** three Huawei people, see item 2 (`NET_CARRIED_FORWARD`). One of them also has a negative Gross Income (`NEGATIVE_VALUE`).

## To do (development)

- [ ] **First live run:** post one PTHIT case and check the journals in Zoho, especially the **USD payment journal** (currency_id + exchange_rate). It hasn't been accepted by live Zoho yet.
- [x] **Bank Mandiri bulk upload file** (25 Nov): built from finance's "PTHIT Bulk Template.xlsx" (Mandiri MCM bulk transfer), stored with its sample payees removed at `app/services/assets/mandiri_mcm_bulk_template.xlsx`. IDR payees only, debited from 1240007373641 (Bank_Mandiri_IDR). Mandiri holders go In-House; other banks go Online with their bank code. Anyone else goes on the Manual Payments sheet with the reason. Sep 2026 dry run: 352 records / Rp 10.71B; 35 manual.
- [ ] Apply finance's answers to items 1–9.
- [ ] PTHIT **internal payroll** (PAYROLL cases) is not built; only CSI is.
- [ ] Statutory **filing files** for the agency portals (DJP e-Bupot for PPh 21, BPJS SIPP / EDABU): today the schedules are only contribution lists.
- [ ] If APEX/HexaFlow ever pushes PTHIT runs by API instead of Excel upload, the ingest needs PTHIT's fields (PPh 21 and BPJS split). Today such a run would be refused at accrual, not mis-booked.

## Before each upload (arranger)

- Save the file in Excel before uploading. Every figure is a formula, and the system reads Excel's saved values.
- Keep the layout: one sheet per pay currency with "(IDR)" or "(USD)" in the name; the "MoF Ex. Rate" cell on the USD sheet; the "Total Amount" row closing the USD block.
- Mark Huawei ICs with **IC** in the Status column.
