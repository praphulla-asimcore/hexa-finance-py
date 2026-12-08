# AP — Vendor Bills (Phase 1)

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

## Go-live checklist
* Run `db/ap_bills.sql` on the production database.
* Set the per-entity limits in `AP_FINAL_APPROVAL_LIMIT`.
* Vendors must exist (active) in the entity's Zoho.

## Next phases
* **Phase 2** — payment batches per entity / bank, payment approval, bulk bank file
  (same generators as payroll), vendor bank details (Zoho + APEX overrides), vendor
  payment booked in Zoho against the bills.
* **Phase 3** — invoice reading (prefill), unpaid bills view across entities, audit PDF.
