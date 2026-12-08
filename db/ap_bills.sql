-- AP (vendor bills) module: overhead / vendor invoices approved in APEX and
-- created as Open Bills in Zoho Books (app/routers/ap.py, app/services/ap.py).
-- Kept apart from payroll_cases so AP can never touch a payroll run.

create table if not exists ap_requests (
    id                      uuid primary key default gen_random_uuid(),
    reference               text not null unique,       -- AP-HSSB-2026-0001
    entity                  text not null,
    entity_name             text,
    zoho_org_id             text not null,
    status                  text not null,              -- pending_review | pending_final | bill_failed | bill_created | advance_approved | paid | rejected | cancelled

    vendor_id               text not null,              -- Zoho contact_id
    vendor_name             text not null,
    currency                text not null,              -- the vendor's Zoho currency
    exchange_rate           numeric(18,8),              -- to the entity's base currency; null = same currency
    invoice_number          text not null,
    invoice_number_key      text not null,              -- normalised, for the duplicate check
    invoice_date            date not null,
    due_date                date not null,
    fund_type               text not null,              -- eor | operational | project | ipo | statutory
    business_purpose        text not null,
    contract_on_file        text,                       -- yes | no | na
    vendor_registration     text,                       -- yes | no | not_required
    lines                   jsonb not null,             -- [{account_id, account_name, description, amount}]
    subtotal                numeric(16,2),              -- lines before tax
    tax_total               numeric(16,2),              -- input tax (Zoho taxes on the lines)
    gross_amount            numeric(16,2),              -- subtotal + tax = the invoice total
    wht_code                text,                       -- withholding tax (config.AP_WHT_TYPES)
    wht_label               text,
    wht_rate                numeric(6,3),
    wht_amount              numeric(16,2),
    wht_account_id          text,
    wht_account_name        text,
    tags                    jsonb,                      -- Zoho reporting tags on every line
    total_amount            numeric(16,2) not null,     -- due to the vendor: gross − WHT (vendor's currency)
    total_base              numeric(16,2) not null,     -- gross in the entity's base currency (approval limits)
    needs_final             boolean not null,           -- amount-based: final approver required?

    document_data           text,                       -- base64
    document_name           text,
    document_mime           text,
    document_hash           text,
    invoice_read            jsonb,                      -- Phase 3: what Claude read from the invoice
    amount_check            jsonb,                      -- {status: match | mismatch | unread, message, readTotal}

    prepared_by_id          text,
    prepared_by_email       text,
    prepared_by_name        text,
    reviewer_name           text,
    reviewed_at             timestamptz,
    final_approver_name     text,
    approved_at             timestamptz,
    rejected_at             timestamptz,
    rejection_reason        text,
    resubmitted_from        uuid,                       -- the rejected / cancelled request this replaces
    resubmitted_as          uuid,

    zoho_bill_id            text,
    zoho_bill_number        text,
    zoho_bill_error         text,
    zoho_bill_total         numeric(16,2),              -- Zoho's bill total (payments use it)
    zoho_bill_at            timestamptz,

    -- Phase 2: payment
    payment_batch_id        uuid,                       -- ap_payment_batches.id while scheduled / paid
    payment_batch_ref       text,
    paid_at                 date,
    zoho_payment_id         text,

    recurring_id            uuid,

    kind                    text not null default 'bill',   -- bill | advance (vendor payment with no bill)
    amount_paid             numeric(16,2) not null default 0, -- paid, or settled with credits / advances
    scheduled_amount        numeric(16,2),              -- part payment in the current batch (null = the balance)                       -- ap_recurring.id when raised by a template

    created_at              timestamptz not null default now()
);
create index if not exists idx_ap_requests_entity on ap_requests (entity, created_at);
create index if not exists idx_ap_requests_status on ap_requests (status);
create index if not exists idx_ap_requests_dup on ap_requests (entity, vendor_id, invoice_number_key);

create table if not exists ap_approval_tokens (
    id              uuid primary key default gen_random_uuid(),
    request_id      uuid references ap_requests (id) on delete cascade,     -- a bill approval
    batch_id        uuid,                                                    -- or a payment approval
    token           text not null unique,
    approver_email  text,
    approver_name   text,
    approver_role   text,                               -- reviewer | final | payment
    status          text not null default 'pending',    -- pending | approved | rejected | superseded
    action_at       timestamptz,
    reminded_at     timestamptz,                        -- last reminder from the daily job
    created_at      timestamptz not null default now()
);
create index if not exists idx_ap_tokens_request on ap_approval_tokens (request_id);

-- Append-only, like payroll_audit_log.
create table if not exists ap_audit_log (
    id              uuid primary key default gen_random_uuid(),
    request_id      uuid references ap_requests (id) on delete cascade,
    batch_id        uuid,
    event_type      text not null,
    performed_by    text,
    user_id         text,
    ip_address      text,
    metadata        jsonb,
    created_at      timestamptz not null default now()
);
create index if not exists idx_ap_audit_request on ap_audit_log (request_id, created_at);
create index if not exists idx_ap_audit_batch on ap_audit_log (batch_id, created_at);

-- Phase 2: one payment batch per entity and payout date.
create table if not exists ap_payment_batches (
    id                      uuid primary key default gen_random_uuid(),
    reference               text not null unique,       -- APPAY-HSSB-2026-0001
    entity                  text not null,
    zoho_org_id             text not null,
    payout_date             date not null,
    status                  text not null,              -- pending_approval | approved | paid | paid_zoho_errors | rejected | cancelled
    currency                text not null,              -- entity base currency
    paid_through_id         text not null,              -- Zoho bank account the money leaves from
    paid_through_name       text,
    total_amount            numeric(16,2),              -- base-currency bills only
    payees                  jsonb,                      -- [{vendorId, vendorName, currency, amount, bills[], bank, reason}]
    upload_name             text,
    upload_format           text,
    upload_data             text,                       -- base64
    run_number              bigint,                     -- RCGEN running number (MY)
    workbook_name           text,
    workbook_data           text,                       -- base64
    created_by_name         text,
    created_by_email        text,
    approved_by             text,
    approved_at             timestamptz,
    rejected_reason         text,
    paid_at                 date,
    bank_reference          text,
    zoho_results            jsonb,                      -- [{vendorId, ok, paymentId | error}]
    reminded_at             timestamptz,                -- last "past payout date" reminder
    fx_rates                jsonb,                      -- {CCY: rate on the payment date} for foreign payees
    created_at              timestamptz not null default now()
);
create index if not exists idx_ap_batches_entity_date on ap_payment_batches (entity, payout_date);
-- At most one live batch per entity and payout date.
create unique index if not exists uq_ap_batches_live on ap_payment_batches (entity, payout_date)
    where status in ('pending_approval', 'approved', 'paid_zoho_errors');

-- Phase 2: APEX overrides of vendor bank details (over what Zoho holds).
create table if not exists ap_vendor_banks (
    id                  uuid primary key default gen_random_uuid(),
    entity              text not null,
    vendor_id           text not null,
    vendor_name         text,
    bank_name           text,
    account_number      text,
    account_name        text,
    bank_code           text,                           -- SWIFT / Mandiri / IPS code
    branch_code         text,
    registration_no     text,                           -- company registration (RCGEN Business Reg No)
    favourite_code      text,                           -- Maybank CMS favourite beneficiary code
    email               text,
    updated_by          text,
    updated_at          timestamptz not null default now(),
    unique (entity, vendor_id)
);

-- Recurring bills: a monthly template made from an approved bill.
create table if not exists ap_recurring (
    id                  uuid primary key default gen_random_uuid(),
    entity              text not null,
    source_request_id   uuid not null references ap_requests (id),
    source_reference    text,
    vendor_id           text not null,
    vendor_name         text,
    currency            text,
    total_amount        numeric(16,2),
    day_of_month        int not null check (day_of_month between 1 and 31),
    invoice_prefix      text not null,                  -- invoice number <prefix>-YYYY-MM
    start_period        text not null,                  -- YYYY-MM
    end_date            date,
    active              boolean not null default true,
    last_period         text,                           -- last YYYY-MM raised
    last_request_id     uuid,
    last_error          text,
    last_error_period   text,
    created_by_id       text,                           -- raised requests are prepared in this name
    created_by_email    text,
    created_by_name     text,
    set_up_by           text,
    deactivated_by      text,
    deactivated_at      timestamptz,
    created_at          timestamptz not null default now()
);
create index if not exists idx_ap_recurring_active on ap_recurring (active);

-- Purchase requests: approval to spend before buying; on approval APEX
-- creates the Purchase Order in Zoho, and the vendor's bill is raised against it.
create table if not exists ap_purchase_requests (
    id                      uuid primary key default gen_random_uuid(),
    reference               text not null unique,       -- PR-HSSB-2026-0001
    entity                  text not null,
    entity_name             text,
    zoho_org_id             text not null,
    status                  text not null,              -- pending_review | pending_final | approved | po_failed | po_issued | closed | rejected | cancelled
    title                   text not null,              -- what is being bought
    business_purpose        text not null,
    fund_type               text not null,
    needed_by               date not null,
    vendor_id               text,                       -- Zoho contact_id; null until finance chooses one
    vendor_name             text,
    currency                text not null,
    exchange_rate           numeric(18,8),
    lines                   jsonb not null,             -- [{account_id, account_name, description, quantity, rate, amount, tax_*}]
    tags                    jsonb,
    subtotal                numeric(16,2),
    tax_total               numeric(16,2),
    total_amount            numeric(16,2) not null,     -- PR currency, incl. tax
    total_base              numeric(16,2) not null,     -- entity base currency (approval limits)
    needs_final             boolean not null,
    quotes_required         int not null default 0,
    single_source_reason    text,
    documents               jsonb,                      -- quotations [{name, mime, hash, size, data (base64)}]

    prepared_by_id          text,
    prepared_by_email       text,
    prepared_by_name        text,
    reviewer_name           text,
    reviewed_at             timestamptz,
    final_approver_name     text,
    approved_at             timestamptz,
    rejected_at             timestamptz,
    rejection_reason        text,

    zoho_po_id              text,
    zoho_po_number          text,
    zoho_po_error           text,
    po_issued_at            timestamptz,
    po_issued_by            text,
    closed_at               timestamptz,
    closed_by               text,
    close_reason            text,
    created_at              timestamptz not null default now()
);
create index if not exists idx_ap_pr_entity on ap_purchase_requests (entity, created_at);
create index if not exists idx_ap_pr_status on ap_purchase_requests (status);

create table if not exists ap_pr_approval_tokens (
    id              uuid primary key default gen_random_uuid(),
    pr_id           uuid not null references ap_purchase_requests (id) on delete cascade,
    token           text not null unique,
    approver_email  text,
    approver_name   text,
    approver_role   text,                               -- reviewer | final
    status          text not null default 'pending',    -- pending | approved | rejected | superseded
    action_at       timestamptz,
    reminded_at     timestamptz,
    created_at      timestamptz not null default now()
);
create index if not exists idx_ap_pr_tokens_pr on ap_pr_approval_tokens (pr_id);

-- Bills raised against a PO, and the PR audit trail.
alter table ap_requests add column if not exists pr_id uuid references ap_purchase_requests (id);
alter table ap_requests add column if not exists pr_reference text;
alter table ap_requests add column if not exists zoho_po_id text;
alter table ap_requests add column if not exists po_match jsonb;        -- {status: matched | over, remaining, overBy, message}
create index if not exists idx_ap_requests_pr on ap_requests (pr_id);
alter table ap_audit_log add column if not exists pr_id uuid references ap_purchase_requests (id) on delete cascade;
create index if not exists idx_ap_audit_pr on ap_audit_log (pr_id, created_at);
