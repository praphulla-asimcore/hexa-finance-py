# AP Inbox — vendor invoices from the procurement mailbox

Vendor invoices emailed to the procurement mailbox arrive in APEX on their own
as draft **AP – Overheads** bills. Two ways in, use one:

```
IMAP mailbox (DreamHost) ◀──every 5 minutes── APEX /api/jobs/ap-inbox  (Vercel cron)
  APEX logs in, stores the new emails' attachments, then reads them
  (app/services/imap_intake.py). Nothing to install in the mailbox.

Gmail mailbox ──every minute──▶ APEX /api/ap/inbox/ingest    (one call per attachment)
  scripts/gmail_intake/Code.gs   APEX /api/ap/inbox/process   (reads one invoice per call)
                                 APEX /api/ap/inbox/heartbeat (the script reports in)
```

## What happens to an email

1. **Stored once.** Every attachment of every email (inline logos and signatures
   skipped) is stored with the email's sender, subject and time. The same
   attachment sent again is ignored (email message id + file fingerprint).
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
| Attachment too large (over 3 MB from Gmail; over 10 MB, or an email over 30 MB, from IMAP) | Download it from the email and raise the bill by hand. |
| Not a PDF / JPG / PNG | Open the email. If it is an invoice, raise the bill by hand; otherwise dismiss. |
| Could not be read | *Read again*, or *Prepare bill* and fill it in. |
| Not a vendor invoice | Usually a statement, quotation or reminder: dismiss it. |
| Entity unclear | *Prepare bill* and choose the entity (and add an alias if it will recur). |
| Vendor not in Zoho | Add the vendor in Zoho, then *Read again*. |
| Zoho unavailable | Retried automatically; *Read again* once Zoho is back. |

Dismissing needs a reason. Admins and finance can reopen a dismissed or
*Already in APEX* item.

## Watching that it keeps working

* Every mailbox check is recorded. The AP Inbox page shows when the mailbox was
  last checked and the last error (e.g. "Mailbox not reached: login refused"
  after the mailbox password changed). After `AP_INBOX_STALE_MINUTES` (30)
  without a check the banner turns red. With IMAP, *Check mailbox now* on the
  page runs a check straight away.
* The daily AP job (`/api/jobs/ap-daily`) reads anything left waiting. If a
  mailbox has stopped reporting, it emails `AP_INBOX_FALLBACK` (else the final
  approver).
* IMAP: each email handled is tagged with the IMAP keyword `$ApexSent` (not a
  folder, and not shown in most mail apps). It is never marked read, moved or
  deleted, so the procurement team's mailbox looks the same. An email that
  could not be read stays untagged and is tried again on the next check.
* Gmail: an email the script could not send stays unmarked and is tried again
  on the next run. One APEX refused for good gets the Gmail label
  `APEX/Failed`. Emails fully sent get `APEX/Sent`.

## Setup (once)

1. **Database.** Run `db/ap_inbox.sql` on the APEX database (after `ap_bills.sql`).
2. **Vercel environment variables** (project `hexa-finance-py`, Production), then redeploy:
   * `AP_INBOX_FALLBACK` (optional): comma-separated emails for unclear invoices
     and alerts. Default: the final approver.
   * `ANTHROPIC_API_KEY` must already be set (invoice reading).
   * `CRON_SECRET` (recommended): Vercel sends it to the cron jobs, which refuse
     calls without it.
   * Then the variables for **one** of the two ways in (step 4 or 5).
3. **Who is emailed.** Check AP → Approvers has a Finance Executive for each
   entity, or fill in `AP_INBOX_NOTIFY` in app/config.py.
4. **IMAP mailbox (DreamHost and other mail hosts).** On Vercel, Production:
   * `AP_INBOX_IMAP_USER`: the full mailbox address, e.g. `procurement@yourdomain.com.my`.
   * `AP_INBOX_IMAP_PASSWORD`: that mailbox's password. Mark it *Sensitive*.
   * `AP_INBOX_IMAP_HOST` (optional): default `imap.dreamhost.com`.
   * `AP_INBOX_IMAP_PORT` (optional): default `993` (SSL).
   * `AP_INBOX_IMAP_FOLDER` (optional): default `INBOX`.
   * `AP_INBOX_IMAP_DAYS` (optional): how far back the first check looks, default 3.

   Redeploy. Within 5 minutes the AP Inbox page shows "Mailbox … checked 0 min
   ago" (or press *Check mailbox now*). If the mailbox password is ever
   changed, change it on Vercel too, or the banner turns red after 30 minutes.
5. **Or a Gmail mailbox:** set `AP_INBOX_API_KEY` on Vercel to a long random
   value (e.g. `openssl rand -hex 32`), then, signed in **as the procurement mailbox**:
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

* Gmail: files over 3 MB can't pass through (Vercel's request limit) and are
  flagged. IMAP: files up to 10 MB are read.
* IMAP: up to 25 emails per check; a bigger backlog clears over the next checks.
* Reading is very good but not perfect, especially on scans and handwriting.
  That is why a person confirms every draft.
* Several invoices in one PDF are read as one. Split them and raise each one
  with *Prepare bill*.
