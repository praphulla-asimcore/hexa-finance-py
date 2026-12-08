# AP — Vendor Bills

Overhead / vendor invoices are raised and approved in APEX; on final approval APEX
creates the invoice as an **Open Bill** in the entity's Zoho Books (Dr the expense
lines / Cr Accounts Payable) with the invoice file attached.

## Flow
1. **Raise** (`/ap/new`): entity → vendor (live Zoho vendor list) → invoice no. and dates,
   fund type, business purpose (≥ 30 chars), contract / registration form on file,
   bill lines (expense, COGS, fixed-asset or prepayment accounts only), invoice file
   (PDF/JPG/PNG ≤ 10 MB). A foreign-currency vendor needs the exchange rate to the
   entity's base currency.
2. **Duplicate check**: same entity + vendor + invoice number (ignoring spaces,
   dashes and case) can't be raised twice unless the earlier one was rejected or cancelled.
3. **Approval** (email link → review page → Approve / Reject; a comment is needed to reject):
   * the entity's reviewer approves every request;
   * the final approver is needed only when the bill, in base currency, is **above**
     `AP_FINAL_APPROVAL_LIMIT[entity]` (`app/config.py`);
   * no limit set, or no reviewer for the entity (HNPL, PTHIT) → final approver always.
4. **Zoho**: Open Bill — Bill# = vendor invoice no., Ref# = AP reference
   (`AP-<ENTITY>-<YEAR>-<NNNN>`), notes carry the approval chain. If Zoho refuses,
   the request shows *Zoho bill failed* with the error and finance can **Retry**.
   A request never gets a second bill.

## Roles
* `ap_preparer` — new invite role: sees only Vendor Bills, and only their own requests.
* admin / preparer / approver / reviewer can also raise; admin / preparer / approver can retry.
* Preparer or admin can cancel while it waits for approval (the email link stops working).

## Payments (Phase 2) — `/ap/payments`
* **Unpaid bills**: every Open Bill not yet paid, all entities, aged by due date
  (Not due / 1–30 / 31–60 / 61–90 / 90+), with a per-entity summary.
* **One batch per entity and payout date.** Pick bills, a payout date and (for a new
  batch) the Zoho bank account the money leaves from. Bills given a date that already
  has a batch awaiting approval join it: the files are rebuilt and the approver gets a
  fresh link (the old one stops working). Once a batch is approved it is closed — a
  bill for that date must take another date. Bills of the same vendor are one transfer.
* **Approval**: `AP_PAYMENT_APPROVER` (default: the director, as payroll) approves or
  rejects from an emailed review page. Rejecting unschedules the bills.
* **Bank file** (downloadable only after approval), same formats as payroll:
  MY Maybank RCGEN DP (.txt, shared running number), ID Mandiri MCM bulk (IDR),
  MM CB Bank bulk, NP HNPL bulk (SCB). PH and SG: no vendor bulk format → manual list.
  A payment workbook lists the upload rows and, on "Manual Payments", everything that
  can't go in the file with the reason (foreign currency, no bank details, no bank code,
  bad account number).
* **Confirm paid** (date the bank paid + optional bank reference) records one Zoho
  vendor payment per vendor applied to its bills, and marks the bills Paid. If Zoho
  refuses some, the batch shows *Paid — Zoho errors*; pressing again retries only those.
* **Vendor banks** (`/ap/vendor-banks`): read from the Zoho vendor (bank accounts or
  custom fields named Bank Name / Account Number / SWIFT …); anything saved in APEX
  overrides Zoho field by field. Changes are audit-logged (account masked).

## Invoice reading and audit PDFs (Phase 3)
* **Read invoice and prefill**: Claude (`claude-opus-5-5`) reads the attached invoice
  and fills vendor (matched to the Zoho list), invoice no., dates and lines. An aid only —
  the preparer checks every field and picks the accounts.
* **Invoice check on submit**: the entered total is compared with the invoice total
  (1% tolerance), plus currency and invoice number. The result (match / mismatch /
  unread) is stored and shown to the approvers and on the bill. It never blocks.
* Off unless `ANTHROPIC_API_KEY` is set.
* **Audit PDF** per bill and per payment batch: approvals, Zoho ids, payment, full trail.

## Go-live checklist (at the end)
* Run `db/ap_bills.sql` on the production database (ap_requests, ap_approval_tokens,
  ap_audit_log, ap_payment_batches, ap_vendor_banks).
* Level of authority: `AP_FINAL_APPROVAL_LIMIT` per entity, `REVIEWER_BY_ENTITY`,
  `AP_PAYMENT_APPROVER` (`app/config.py`).
* `ANTHROPIC_API_KEY` in Vercel to switch invoice reading on.
* Confirm with SCB that the HNPL bulk template takes vendor transfers.
* Vendors must exist (active) in the entity's Zoho; bank details in Zoho or Vendor banks.
