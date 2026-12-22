# AP Inbox — vendor invoices from the procurement mailbox

Vendor invoices emailed to the procurement Gmail mailbox arrive in APEX on their
own, within about a minute, as draft **AP – Overheads** bills.

```
Gmail (procurement)  ──every minute──▶  APEX /api/ap/inbox/ingest   (one call per attachment)
  scripts/gmail_intake/Code.gs          APEX /api/ap/inbox/process  (reads one invoice per call)
                                        APEX /api/ap/inbox/heartbeat (the script reports in)
```

## What happens to an email

1. **Stored once.** Every attachment of every email (inline logos and signatures
   skipped) is stored with the email's sender, subject and time. The same
   attachment sent again is ignored (Gmail message id + file fingerprint).
2. **Read.** Claude reads the invoice: vendor, buyer, invoice number, dates,
   currency, amounts, lines. A failed read is retried on the next two runs.
3. **Matched.**
   * **Entity**: the company the invoice is billed to, matched to APEX's entities.
     Unclear (e.g. just "Hexamatics") → *Needs attention*. Names that differ from
     the legal name go in `AP_INBOX_ENTITY_ALIASES` (app/config.py).
   * **Vendor**: matched by name against the entity's live Zoho vendor list.
   * **Duplicate**: an invoice already raised in APEX (same entity, vendor and
     invoice number) goes to *Already in APEX* and nobody is emailed.
4. **Draft bill.** Lines come from the invoice. Accounts, tax code, fund type,
   business purpose, compliance answers, withholding tax and tags are copied
   from the vendor's last bill, and the page lists what was copied.
   * **Purchase order**: if the vendor has an open PO in the entity (an approved
     PR), the draft is raised against it, with the PO's accounts and tax codes
     and the PR's title as business purpose. The PO number printed on the
     invoice decides which PO; without one, the vendor's only open PO is used.
     With several open POs and none quoted, APEX doesn't guess: the note asks
     for the PO to be chosen.
   * Within what is left on the PO (plus the tolerance), the bill needs Finance
     Approval only: the inbox row and the email say "against PO …, X left".
     More than is left → flagged, and it takes the full route. This is how a
     PR covering several months is billed month by month; the PR closes when
     the bills in Zoho cover it.
   * Bills against a PO are submitted by the entity's Finance Executive (or an
     admin), as on the form.
5. **Notified.** The entity's Finance Executives (AP → Approvers), or the people
   in `AP_INBOX_NOTIFY`, get an email. *Check and submit* opens the bill form
   filled in, with the invoice beside it.
6. **A person submits.** They check the draft, confirm the business purpose,
   pick the 1st approver and submit. The normal route runs (Reviewer → 1st
   Approver → Finance Approval; Finance Approval only for a bill within its PO). Only then is the Open Bill created in Zoho. The
   bill's audit trail records the email it came from.

Nothing is submitted for approval or posted to Zoho automatically.

## Needs attention

| Reason | What to do |
|---|---|
| Attachment too large (over 3 MB from Gmail) | Download it from the email and raise the bill by hand. |
| Not a PDF / JPG / PNG | Open the email. If it is an invoice, raise the bill by hand; otherwise dismiss. |
| Could not be read | *Read again*, or *Prepare bill* and fill it in. |
| Not a vendor invoice | Usually a statement, quotation or reminder: dismiss it. |
| Entity unclear | *Prepare bill* and choose the entity (and add an alias if it will recur). |
| Vendor not in Zoho | Add the vendor in Zoho, then *Read again*. |
| Zoho unavailable | Retried automatically; *Read again* once Zoho is back. |

Dismissing needs a reason. Admins and finance can reopen a dismissed or
*Already in APEX* item.

## Watching that it keeps working

* The Gmail script reports in on every run. The AP Inbox page shows when the
  mailbox was last checked and the script's last error. After
  `AP_INBOX_STALE_MINUTES` (30) with no report the banner turns red.
* The daily AP job (`/api/jobs/ap-daily`) reads anything left waiting. If a
  mailbox has stopped reporting, it emails `AP_INBOX_FALLBACK` (else the final
  approver).
* An email the script could not send stays unmarked and is tried again on the
  next run. One APEX refused for good gets the Gmail label `APEX/Failed`.
  Emails fully sent get `APEX/Sent`.

## Setup (once)

1. **Database.** Run `db/ap_inbox.sql` on the APEX database (after `ap_bills.sql`).
2. **Vercel environment variables** (project `hexa-finance-py`, Production), then redeploy:
   * `AP_INBOX_API_KEY`: a long random value, e.g. `openssl rand -hex 32`.
   * `AP_INBOX_FALLBACK` (optional): comma-separated emails for unclear invoices
     and alerts. Default: the final approver.
   * `ANTHROPIC_API_KEY` must already be set (invoice reading).
3. **Who is emailed.** Check AP → Approvers has a Finance Executive for each
   entity, or fill in `AP_INBOX_NOTIFY` in app/config.py.
4. **Gmail script.** Signed in **as the procurement mailbox**:
   1. Go to <https://script.google.com> → *New project*, name it "APEX AP Inbox".
   2. Replace `Code.gs` with `scripts/gmail_intake/Code.gs` from this repository.
   3. *Project Settings* → *Script properties*:
      * `APEX_URL` = `https://apex.hexamatics.finance`
      * `APEX_INBOX_KEY` = the same value as `AP_INBOX_API_KEY`
      * `GMAIL_QUERY` (optional) narrows what is picked up, e.g.
        `-from:newsletter@` or `to:procurement@hexamatics.com`.
   4. Select `installTrigger` and press *Run*. Approve the Gmail and external
      request permissions it asks for (Google shows "unverified app" for a
      script you wrote yourself: *Advanced* → *Go to APEX AP Inbox*).
   5. Within a minute the AP Inbox page shows "Mailbox … checked 0 min ago".
      The first run picks up the last 3 days of emails.

If the mailbox is on Google Workspace, an admin may need to allow Apps Script
for that user.

## Limits

* Files over 3 MB can't pass through (Vercel's request limit) and are flagged.
* Reading is very good but not perfect, especially on scans and handwriting.
  That is why a person confirms every draft.
* Several invoices in one PDF are read as one. Split them and raise each one
  with *Prepare bill*.
