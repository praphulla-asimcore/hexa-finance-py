-- Drafts of vendor bills and purchase requests (AP → Bills / Purchase requests).
-- A draft is only its owner's half-filled form: no reference number, not in
-- any list but its owner's, not sent for approval. Submitting it runs the
-- normal checks and approval route, then removes the draft.
-- Run once on the APEX database, after ap_bills.sql.

create table if not exists ap_drafts (
    id          uuid primary key default gen_random_uuid(),
    kind        text not null check (kind in ('bill', 'pr')),
    owner_id    text not null,                 -- users.id of the person who saved it
    owner_email text not null,
    entity      text,
    label       text not null default '',      -- what the list shows, e.g. vendor and invoice number
    fields      jsonb not null default '{}',   -- the form as it was: field → value, lines and tags as lists
    documents   jsonb not null default '[]',   -- [{name, mime, size, data (base64)}]
    created_at  timestamptz not null default now(),
    updated_at  timestamptz not null default now()
);
create index if not exists idx_ap_drafts_owner on ap_drafts (owner_id, kind);
