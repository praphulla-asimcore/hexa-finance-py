# PTHIT (Indonesia) CSI — open items

Status as of 3 Nov 2026 (bank file updated 25 Nov 2026; accounting updated 8 Dec 2026 to finance's **final** "APEX Required Accounting Entries_PTHIT_2.xlsx"). The PTHIT CSI flow is built and was dry-run on the September 2026 pay file ("PTHIT CSI Template.xlsx") with Zoho and the database faked. Nothing has been posted to PTHIT's Zoho yet. Accounting follows the final "APEX Required Accounting Entries_PTHIT_2.xlsx". The rules are in `app/services/id_accounting.py`.

## Journals per consultant (25 Dec 2026)

PTHIT now books like HSSB: **one accrual journal and one payment journal per consultant**, with the consultant as the Zoho contact and the client as the Customer tag. Finance's sheet first asked for one journal per client; the accounts and amounts are unchanged, only the grouping. Revenue accrual stays one journal per client, and remittance one per scheme.

A PTHIT run can have a few hundred consultants, more than one request can post (300 s) and more than Zoho's 100 requests a minute. Each journal is recorded in the case's audit log (`ZOHO_ID_JOURNAL`) the moment Zoho accepts it. Posting stops after 240 s, and **Retry** (Step 3 for the accrual, Step 7 for the payment) posts only what is not recorded yet, so no journal is posted twice. A Zoho "too many requests" answer is waited out (20 s) and retried.

## To confirm with finance

Each item below is built one way today. Changing it is a small code change once finance answers.

| # | Question | What the system does today | Sep 2026 amount |
|---|----------|----------------------------|-----------------|
| 1 | ~~Which account does **Non-Taxable Deduction** (column AE) credit?~~ **Answered (finance, 25 Dec 2026):** by its kind, from finance's list; a deduction with no kind stops the accrual. In the pay file the kind goes in a **Non-Taxable Deduction Type** column or in Remarks as `Kind: amount`. HexaFlow pushes are unchanged (a blank type still goes to KITAS(DP) Advance). Previously: | Credits **KITAS(DP) Advance**. Finance's sheet lists two deduction accounts (Consultant Salary Advance, KITAS(DP) Advance) and the file has two deduction columns (Advance Deduction, Non-Taxable Deduction), so they were paired in order. The cell comments (excess hotel, penalty and lost laptop bag, excess Hanwha insurance) suggest this is probably wrong. | Rp 20.3M over 11 people |
| 2 | ~~Where does a **negative net** go?~~ **Answered (final sheet and posted journal #2669, 8 Dec):** DR **Other Receivables** / CR **Salary CTC - <client>** on its own line, as "adjustable unpaid leave, refundable from resources". The sheet says "Consultant Salaries", the parent account; #2669 books it to Salary CTC - Huawei. | Built as #2669. To keep the journal balanced with both lines, Salary CTC - <client> also carries the negative net, so the cost (Salary CTC − the Consultant Salaries credit) stays the row's CTC. Step 2 still flags these as `NET_CARRIED_FORWARD`. Note: if next month's file recovers the amount through Advance Deduction, that credits Consultant Salary Advance, not Other Receivable. Finance should clear Other Receivable against it. | Rp 55.4M over 3 Huawei people |
| 3 | ~~Are **SUBEX consultants** booked as a normal accrual?~~ **Answered (final sheet):** HSPL / Subex-BSS is a normal client-wise cost accrual on Salary CTC - HSPL, and is invoiced before month end, so it gets no revenue accrual. | Normal accrual: DR **Salary CTC - HSPL** (renamed in Zoho from "Salary CTC - Subex" on 6 Oct 2026), then the payment clears Accrued Salaries and Wages. The intercompany entries are not automated. | Rp 467.1M over 9 people (5 paid in USD) |
| 4 | Who are **Huawei's 4 ICs**? Finance books them consultant-wise on Salary CTC - Huawei IC, but the file has no marker for them. | All Huawei people book to Salary CTC - Huawei. Writing **IC** in the Status column (C) books that person separately. | — |
| 5 | Is "Applications" in finance's sheet the **Amdocs** client? | "Applications" and "Amdocs" both map to Salary CTC - Amdocs. Neither appears in the September file. | — |
| 6 | How should **Non-Taxable Addition** (column AD) be booked? Example: a penalty refunded from July. | Debits the client's Salary CTC account together with gross income. | Rp 13.5M over 4 people |
| 7 | **Payment journals:** ~~one journal per client~~ now one per consultant (25 Dec 2026), DR Accrued Salaries and Wages / CR Bank_Mandiri_IDR. Previously asked: is one journal per client right? Finance's sheet gives no payment entry outside intercompany. | Built that way. USD payees go in a USD journal against Bank_Mandiri_USD at the file's MoF rate. | Rp 11.89B over 387 payees |
| 8 | ~~**Revenue accrual**~~ **Answered (final sheet):** Huawei / Applications / Wipro / Ericsson are accrued client-wise, DR **Accrued Sales \| SOFP** / CR **Revenue - <client>**. xFusion, Subex-BSS, QualityKiosk, Multiplier and HSPL are invoiced before month end and are not accrued. | Built that way from the consultants' billing (`total_billing` in the HexaFlow feed; Huawei ICs bill under Huawei). From Dec 2026 the pay file carries a **Total Billing** column. Anyone whose revenue is accrued from billing (a Huawei leaver, Ericsson, Wipro / Novartis) who has none stops the revenue accrual (finance, 25 Dec 2026); Step 2 flags Ericsson / Novartis rows as MISSING_BILLING. The accounts are looked up by name in PTHIT's Zoho. If one is missing (e.g. "Revenue - Wipro"), nothing is posted and the error names the account. | — |
| 9 | Is **Novartis** (or Link Net, Sky Systems) a revenue-accrual client? They are on neither revenue list in the final sheet. | Not accrued. Their billing is listed in the Step 3 revenue note so finance can see it. | — |

## Bank Mandiri upload — to confirm

| # | Question | What the system does today |
|---|----------|----------------------------|
| B1 | **Online limit:** is there a per-transfer cap on Online? In Sep, 11 other-bank payees are over Rp 50M (largest Rp 243.5M). Should large amounts go BI FAST (up to Rp 250M), SKN or RTGS instead? | Every other-bank payee goes **Online**, as on finance's sample. |
| B2 | ~~**Bank codes**~~ — answered 25 Nov: Mandiri's "List of Bank Codes" sheet (in "PTHIT_Bank Details.xlsx", updated 4 Oct 2024) is now in `app/services/id_bank_codes.py`. | Exact name match against that list (138 banks) plus a few short forms. "Bank Mandiri Taspen" (SIHBIDJ1) is not treated as Mandiri, and shariah units get their own codes. A bank name that doesn't match exactly, or matches more than one code, goes on the manual list. |
| B3 | **USD debit account:** the full Bank_Mandiri_USD account number (Zoho shows only xxxx3658). | USD payees (5 in Sep) stay on the manual list. Once the number is set (`MANDIRI_USD_DEBIT_ACCOUNT`), a second USD file can be added. |
| B4 | **Mandiri accounts not 13 digits:** 29 in Sep. 25 of them are 12 digits starting "700", most likely a lost leading 0 ("0700…"). | **Answered (finance, 25 Dec 2026):** always a lost leading 0. APEX puts the 0 back (12 digits starting 700 only), shows it in Step 2 as BANK_ACCOUNT_CORRECTED and in the payment workbook's Note column, and pays them in the bulk file. Any other wrong length still goes on the manual list. |

## Not automated — finance to decide whether it should be

- ~~Huawei prior-month set-off~~ — **built 8 Dec** as journal #2669: HexaFlow sends `prior_accrual_setoff {accrual_month, eoc, leave_encashment}` per person. The amounts debit **Accrued liabilities - Huawei EOC** and **Accrued liabilities - Huawei Leave Compensation**, and the Salary CTC - Huawei debit is reduced by the same. Huawei only; a set-off above the person's cost is refused. Waiting on Lohan to send the field. An uploaded pay file has no set-off column.
- **THR (Already paid)** (column AG): no account in finance's entries. A row with a value here is refused and blocks the accrual until the account is decided. It is zero in September.
- **Negative "Resigned Annualized PPh21"** for two people who resigned without notice (−Rp 30.2M and −Rp 1.2M): this is not part of their pay, so it is not booked. Zoho has "Other Payables - FY 2025- Resigned Employees (PPh 21 annualisation)" if finance wants it booked.
- **Intercompany entries** with HSPL (final sheet, "Intercompany Accounting entries"): HSPL consultants' salaries paid by PTHIT (DR Amount Due from Related Party_HSPL / CR Bank), amounts received from HSPL (DR Bank_Mandiri_USD + Bank Charges / CR Amount Due to Related Company - HSPL), and HSPL invoices settled (DR Amount Due to Related Company - HSPL / CR Accounts Receivable). These follow bank receipts and invoices, not the pay run, so they stay manual.

## To fix in the September pay file (shown as Step 2 flags)

- **Duplicate KTP/Passport number:** two different people (xFusion) carry the same number (`DUPLICATE_EMPLOYEE`).
- **Bank Mandiri account not 13 digits:** 29 payees (see B4). The 25 that start "700" are now fixed automatically; the rest stay on the manual list.
- **Account number with a letter in it:** one Huawei payee, e.g. `…5376S` (`BANK_DETAILS_CHECK`). The person is still on the payment list, with a warning.
- **No bank details:** one Multiplier payee, whose Bank Transfer cell holds only the name (`MISSING_BANK_ACCOUNT`). They are left off the payment list and the payment journal until fixed.
- **Negative net:** three Huawei people, booked to Other Receivable (see item 2, `NET_CARRIED_FORWARD`). One of them also has a negative Gross Income (`NEGATIVE_VALUE`).

## To do (development)

- [ ] **First live run:** post one PTHIT case and check the journals in Zoho, especially the **USD payment journal** (currency_id + exchange_rate). It hasn't been accepted by live Zoho yet.
- [x] **Bank Mandiri bulk upload file** (25 Nov): built from finance's "PTHIT Bulk Template.xlsx" (Mandiri MCM bulk transfer), stored with its sample payees removed at `app/services/assets/mandiri_mcm_bulk_template.xlsx`. IDR payees only, debited from 1240007373641 (Bank_Mandiri_IDR). Mandiri holders go In-House; other banks go Online with their bank code. Anyone else goes on the Manual Payments sheet with the reason. Sep 2026 dry run: 352 records / Rp 10.71B; 35 manual.
- [x] **Kopra template** (25 Dec 2026): Kopra refused the file ("Invalid File Structure") because the stored template had been re-saved, losing its other sheets, column W and the Transfer Method picklist. It is now Mandiri's own Kopra "New Format Payroll" template (`app/services/assets/mandiri_kopra_payroll_template.xlsx`, sample rows emptied), filled by writing the cells into its XML so nothing else changes. Step 4 now checks the file's structure against the template (MANDIRI_STRUCTURE).
- [x] Apply finance's final sheet (8 Dec): negative net → Other Receivable / Consultant Salaries; revenue accrual for Huawei / Applications / Wipro / Ericsson; "Subex-BSS" and "Sky Systems" client names recognised.
- [x] (8 Dec, from the PTHIT APEX chat of 7 Dec) **Two accrual dates:** on a 25th payout, Link Net, Applications (Amdocs) and the Huawei ICs are dated the month's last day; every other client (Huawei employees, Subex, xFusion, Ericsson, Novartis, Multiplier, QualityKiosk, Mercans) the 25th. Revenue is dated like its client's cost.
- [x] (8 Dec) **USD payees accrued in USD** (Subex today), at the payroll's MoF (KMK) rate, in their own journal per client, so the USD payment clears Accrued Salaries and Wages exactly. Lines are IDR ÷ rate to the cent. BPJS caps are fixed in IDR, so a USD-booked BPJS line can differ from the IDR remittance by a few tens of rupiah per person. Finance should clear that small residual at remittance.
- [x] (8 Dec) **Mercans** books to "Salary CTC - Mercans", found by name in Zoho; the account must exist. It is on neither revenue list, so its revenue is not accrued.
- [x] HexaFlow (Lohan, 8 Dec): Ritesh Karan added as the 5th Huawei IC; Subex in USD in the payroll.
- [ ] Waiting on HexaFlow: send `prior_accrual_setoff` (APEX side built), and the type of each Non-Taxable Deduction.
- [ ] Items still open: 4 (marking Huawei ICs), 6 (Non-Taxable Addition), 7 (payment journals).
- [ ] Pin the IDs of Other Receivable, Consultant Salaries, Accrued Sales | SOFP and the Revenue - <client> accounts in `id_accounting.py` after the first live run. They are looked up by name until then.
- [ ] PTHIT **internal payroll** (PAYROLL cases) is not built; only CSI is.
- [ ] Statutory **filing files** for the agency portals (DJP e-Bupot for PPh 21, BPJS SIPP / EDABU): today the schedules are only contribution lists.
- [ ] If APEX/HexaFlow ever pushes PTHIT runs by API instead of Excel upload, the ingest needs PTHIT's fields (PPh 21 and BPJS split). Today such a run would be refused at accrual, not mis-booked.

## Before each upload (arranger)

- Save the file in Excel before uploading. Every figure is a formula, and the system reads Excel's saved values.
- Keep the layout: one sheet per pay currency with "(IDR)" or "(USD)" in the name; the "MoF Ex. Rate" cell on the USD sheet; the "Total Amount" row closing the USD block.
- Mark Huawei ICs with **IC** in the Status column.
- Fill **Total Billing** for revenue-accrual clients (Huawei leavers, Ericsson, Wipro / Novartis).
- Give every Non-Taxable Deduction its kind: in a **Non-Taxable Deduction Type** column (`Travel`, or `Travel: 400,000; Laptop rental: 250,000`), or in Remarks as `Travel: 650,000`. Kinds: KITAS, KITAS advance, KITAS Hanwha claim, family WP, Bluebird, BPJS family, travel / Garuda, laptop rental, laptop repair / other receivable, salary overpayment, other.
