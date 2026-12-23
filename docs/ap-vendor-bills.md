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
3. **Approval** (email link → review page → Approve / Reject; a comment is needed to reject),
   along the route chosen on the form (`app/services/ap_route.py`):
   * **Reviewer → 1st Approver → Finance Approval.** The preparer picks the reviewer and the
     1st approver, from the lists admins keep in **AP → Approvers** (table `ap_approvers`, per
     entity or for all entities); one person can't be both. The link goes only to the reviewer
     picked. Finance Approval is fixed: the link goes to everyone on that list for the entity,
     the first to act decides and the other links are withdrawn. A route with no reviewer
     picked (recurring bills set up earlier) sends the Reviewer step the same way, to the
     whole reviewer list. To make someone available as a reviewer, add them to the list.
   * A bill against an approved PR's PO is raised by the entity's **Finance Executive**
     (the Finance Executive list in AP → Approvers; an admin may too). Within the PO →
     **Finance Approval only** (the spend was approved on the PR). Over the PO → the full route.
   * Nobody approves their own request or takes two steps on one; empty lists block
     submission with "ask an admin". A rejection at any step withdraws the other links.
   * Requests raised before routes existed (no `approval_route`) finish on the old flow:
     the entity reviewer, then the final approver above `AP_FINAL_APPROVAL_LIMIT`.
4. **Zoho**: Open Bill — Bill# = vendor invoice no., Ref# = AP reference
   (`AP-<ENTITY>-<YEAR>-<NNNN>`), notes carry the approval chain. If Zoho refuses,
   the request shows *Zoho bill failed* with the error and finance can **Retry**.
   A request never gets a second bill. The invoice is attached under a cleaned file name
   (Zoho refuses names with extra dots, e.g. `pvt.Ltd..pdf`); if attaching fails the page
   shows **Attach invoice to Zoho** for finance.
5. **Live pages**: bill / PR lists and pages poll a fingerprint (`/api/ap/live`) every 8 s
   and reload in place when it changes, so an approval from an email link shows without
   a manual refresh.

## Invoices by email
Invoices emailed to the procurement mailbox arrive as draft bills in **AP → Inbox**,
raised against the vendor's open PO when there is one. See `docs/ap-email-intake.md`.

## Roles
* `ap_preparer` — new invite role: sees only Vendor Bills, and only their own requests.
* admin / preparer / approver / reviewer can also raise; admin / preparer / approver (finance)
  can retry; bills against a PO are raised by the entity's Finance Executive (or an admin).
* Preparer or admin can cancel while it waits for approval (the email link stops working).
* **Admin delete** (dummy / trial records): deletes the Zoho bill or PO first; if Zoho
  refuses, nothing changes in APEX. The record stays with status *Deleted* and its audit
  trail, hidden from lists unless filtered. Refused for a paid bill or one in a payment
  batch, and for a PR with live bills against it (delete those first). Deleting a bill
  reopens a PR closed as fully billed and stops its recurring template.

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

## Tax, withholding tax and reporting tags
* Each line can carry a Zoho tax (input tax). Invoice total = lines + tax.
* Withholding tax (`AP_WHT_TYPES` by country) is a negative line on the bill to the
  WHT payable account, found by name. Due to vendor = invoice total − WHT.
* Reporting tags from the entity's Zoho go on every bill line.
* Approval limits use the invoice total in base currency; payments use Zoho's bill total.

## Resubmitting
A rejected or cancelled request can be raised again once ("Edit and resubmit"): the
form is prefilled, the old invoice file is reused unless a new one is attached, and
the two requests are linked.

## Staff claims — `/ap/claims/new`
Business spend an employee paid themselves to several vendors (flights, hotel,
transport for a client visit) is repaid as a **staff claim** (AP – Overheads →
*New staff claim*, or *Raise staff claim* on an approved PR). Personal claims of
local employees (medical, allowances) go through payroll, not here.

* **Against a PR:** a claim is always raised against an approved purchase request
  of the entity (approved with or without a PO). It counts against what is left on
  the PR like a bill against a PO: within it (plus `AP_PO_TOLERANCE_PCT`) it needs
  Finance Approval only, over it the full route. The PR's vendor and PO don't apply,
  and the claim must be in the PR's currency.
* **PRs for staff claims:** on the PR form, *How will this be paid?* →
  *Paid by employee: staff claim* (`payment_mode = 'claim'`). Such a PR has no
  vendor, needs no quotations (estimates are optional), and on approval stays
  *Approved — for staff claims*: no PO is issued (issuing one is refused) and the
  requester is emailed to pay and claim. Its page shows the approved budget, what
  has been claimed and what is left; finance closes it when the claims are done
  (*Close PR (no more claims)*). Needs `db/ap_pr_claims.sql` (one column); ordinary
  PRs work without it. Claims can still be raised against an ordinary approved PR.
* **Lines and receipts:** one line per receipt (date, who was paid, what for,
  expense account, amount) and the receipt files (PDF, JPG or PNG, several).
  APEX merges them into one PDF: a Hexa cover listing the lines, then each receipt
  (`app/services/claim_pdf.py`). That PDF is what approvers see and what is attached
  to the Zoho bill; up to 10 MB in all.
* **Repaid to:** the employee's contact in the entity's Zoho Books, with their bank
  details. Finance adds each claimant once as a vendor contact.
* **On approval:** a Zoho bill to the employee, one line per receipt, numbered
  `CLAIM-<date>-<code>`, not linked to any PO. It is paid in the AP payment batches
  with the vendor bills (shown as *Staff claim*).
* **Drafts:** *Save as draft* keeps a half-filled claim, receipts included. It is
  listed under My drafts on AP – Overheads (marked *Staff claim*) and opens in the
  claim form. Stored in `ap_drafts` as a bill draft with `fields.kind = 'claim'`.
* Stored as an AP request with `kind = 'claim'`: no database change.

## Drafts
Bills, staff claims and purchase requests can be saved half-filled with **Save as draft** (under
*Submit for approval*) and finished later. A draft keeps everything on the form,
attached invoice or quotations included, and appears under **My drafts** at the top
of AP – Overheads (bills) or AP – PR (purchase requests). Only the person who saved
it sees it. A draft has no reference number, isn't checked, and goes nowhere: it
is checked and sent for approval only when it is opened and submitted, and is
then removed. Saving again replaces the draft with what is on the form. An
invoice from the AP Inbox saved as a draft stays tied to its email. Table:
`db/ap_drafts.sql`.

## Advances
"Advance payment" on the new-request form: vendor, amount, quotation / PO number,
needed-by date and the quotation file. Approved like a bill (same limits), but no
Zoho bill is made; it is paid in a payment batch as a Zoho vendor payment with no bill,
which Zoho keeps as an unused payment. When the invoice comes, raise the bill and
apply the advance to it (below).

## Part payments, payment-date rate, credits
* On Unpaid & payments, "Pay now" takes part of a bill's balance. After the batch
  is paid the bill returns to the unpaid list for the rest.
* Confirming a batch paid asks for the rate on the payment date for each foreign
  currency in it; Zoho books the exchange gain or loss from it.
* On an Open Bill (finance, not in a batch): **Apply vendor credits or advances** lists
  the vendor's open credit notes and unused payments in Zoho and applies the amounts
  entered. Fully settled bills become Paid.

## Recurring bills — `/ap/recurring`
From an approved bill, "Repeat monthly": day of month, invoice number prefix
(invoice number becomes `<prefix>-YYYY-MM`), optional end date. From next month the
daily job raises the bill in the preparer's name with the same vendor, lines, tax,
tags and invoice file, re-checked against Zoho, and sends it for approval. If Zoho
refuses (vendor or account gone), the owner is emailed once that month. Stop a
template from the list.

## Daily job — `/api/jobs/ap-daily` (Vercel Cron, 01:17 UTC)
* Approval links (bills and payments) still pending after 2 days are emailed again,
  then every 2 days.
* Approved payment batches past their payout date: the maker is reminded every 2 days.
* Recurring bills due today are raised.
Protected by `CRON_SECRET` like the ARIA sync.

## Dashboard
Finance roles see a Vendor bills card: awaiting approval, unpaid (and not scheduled),
overdue, payments to approve and approved batches past their payout date.

## Go-live checklist (at the end)
* Run `db/ap_bills.sql` on the production database (ap_requests, ap_approval_tokens,
  ap_audit_log, ap_payment_batches, ap_vendor_banks, ap_recurring), then
  `db/ap_approval_routes.sql` (ap_approvers, route columns), and `db/ap_drafts.sql`
  (drafts; without it *Save as draft* says so and everything else works).
* Fill in AP → Approvers: Finance Executives, reviewers and 1st approvers per entity
  (nothing can be submitted without them), and the finance approvers.
* Level of authority: `AP_FINAL_APPROVAL_LIMIT` per entity, `REVIEWER_BY_ENTITY`,
  `AP_PAYMENT_APPROVER` (`app/config.py`).
* `ANTHROPIC_API_KEY` in Vercel to switch invoice reading on.
* Confirm with SCB that the HNPL bulk template takes vendor transfers.
* Vendors must exist (active) in the entity's Zoho; bank details in Zoho or Vendor banks.
* Withholding tax rates and WHT payable account names (`AP_WHT_TYPES`) confirmed with tax.
* Not yet tried against a live Zoho org (built from the API's known shapes): negative
  WHT bill lines, `/settings/taxes`, reporting tags on lines, `/vendorcredits`,
  `/vendorpayments` unused balance, `/bills/{id}/credits`, vendor payments with an
  unapplied part (advances), and bank details on Zoho vendor contacts.
* PH and SG: no vendor bulk-payment format on file — payments are listed for manual
  payment until the bank templates are provided.
* Malaysia RCGEN with a company registration number: test upload to Maybank.

## Purchase requests (PR → PO → bill)

For new purchases, approval comes **before** buying (AP – PR in the sidebar, `/ap/pr`).

1. **Raise a PR**: entity, what is being bought, needed-by date, fund type, justification,
   items (account, description, quantity, unit price, tax), quotations (several files).
   The vendor is optional; without one the requester chooses the currency.
2. **Approval**: the Reviewer and 1st Approver the requester picks, then Finance
   Approval (the same route and lists as bills).
   Quotations required by amount: `AP_PR_QUOTE_BANDS`; fewer needs a single-source reason.
3. **Purchase Order in Zoho**: on final approval APEX creates the PO (Ref# = PR reference),
   marks it issued (Open) and attaches the quotations. No vendor on the PR → finance chooses
   one (same currency) and presses *Issue purchase order*. A refused PO can be retried.
4. **Bill against the PO**: on the bill form pick the PO (lines prefill). APEX checks the
   invoice total against what is left on the PO (`AP_PO_TOLERANCE_PCT`, default 5%).
   The entity's Finance Executive raises it. Matched → Finance Approval only; over → the full route (reviewer and
   1st approver picked on the form) with the overrun shown. The Zoho bill is linked to the PO (`purchaseorder_ids`).
5. **Closing**: the PR closes itself when bills in Zoho cover the PO; finance can close it
   early (delivered short) with a reason.

Bills above `AP_PR_REQUIRED_ABOVE[entity]` must be raised against a PO (off until set).
All three settings are placeholders until the GLOA is applied (`app/config.py`).
Tables: `ap_purchase_requests`, `ap_pr_approval_tokens`, plus PO columns on `ap_requests`
and `pr_id` on `ap_audit_log` — at the end of `db/ap_bills.sql` (safe to re-run).
