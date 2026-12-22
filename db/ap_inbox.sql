-- AP Inbox: vendor invoices that arrive in the procurement Gmail mailbox
-- (app/routers/ap_inbox.py, scripts/gmail_intake/Code.gs).
-- Each row is one attachment of one email. APEX reads it, matches the entity
-- and the Zoho vendor, and prepares a draft AP – Overheads bill that a person
-- checks and submits; nothing goes for approval or into Zoho on its own.
-- Run against the SAME database the app uses (DATABASE_URL), after ap_bills.sql.
create table if not exists ap_inbox_items (
    id                  uuid primary key default gen_random_uuid(),
    dedupe_key          text not null unique,       -- gmail message id + file fingerprint: one row per attachment, ever
    mailbox             text,
    gmail_message_id    text not null,
    gmail_thread_id     text,
    from_address        text,
    from_name           text,
    to_addresses        text,
    subject             text,
    snippet             text,
    received_at         timestamptz,
    document_name       text,
    document_mime       text,
    document_size       bigint,
    document_hash       text,
    document_data       text,                       -- base64; null when the file could not be forwarded
    -- received | reading | ready | attention | duplicate | raised | dismissed
    status              text not null default 'received',
    reason_code         text,                       -- why it needs attention (see app/services/ap_inbox.py REASONS)
    reason              text,
    attempts            int not null default 0,
    reading_started_at  timestamptz,
    last_error          text,
    invoice_read        jsonb,                      -- what Claude read off the document
    entity              text,
    vendor_id           text,
    vendor_name         text,
    invoice_number      text,
    currency            text,
    total_amount        numeric(18,2),
    suggestion          jsonb,                      -- the draft bill: prefill for /ap/new?inbox=<id>
    duplicate_of        text,                       -- AP reference or inbox item it repeats
    request_id          uuid references ap_requests (id) on delete set null,
    request_reference   text,
    notified_at         timestamptz,
    handled_by          text,
    handled_at          timestamptz,
    events              jsonb not null default '[]'::jsonb,   -- [{at, by, event, note}]
    created_at          timestamptz not null default now(),
    updated_at          timestamptz not null default now()
);
create index if not exists idx_ap_inbox_status on ap_inbox_items (status, created_at);
create index if not exists idx_ap_inbox_message on ap_inbox_items (gmail_message_id);

-- The Gmail script reports in on every run, so a script that has stopped
-- (authorisation revoked, quota, error) shows on the AP Inbox page and in the
-- daily AP job instead of invoices silently not arriving.
create table if not exists ap_inbox_heartbeat (
    mailbox             text primary key,
    last_seen           timestamptz not null default now(),
    last_error          text,
    last_error_at       timestamptz,
    emails_seen         int,
    stale_alerted_at    timestamptz
);
