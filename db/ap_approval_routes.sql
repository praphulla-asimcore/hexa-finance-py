-- Approval routes for AP – Overheads and AP – PR (app/services/ap_route.py).
-- Admins keep the approver lists in APEX (AP → Approvers); the preparer picks
-- the Reviewer and the 1st Approver, then Finance Approval. A bill matched to
-- its PO needs Finance Approval only. Run after db/ap_bills.sql.

create table if not exists ap_approvers (
    id          uuid primary key default gen_random_uuid(),
    entity      text not null,              -- entity code (HSSB …), or '*' for every entity
    step        text not null,              -- reviewer | approver | finance
    name        text not null,
    email       text not null,
    active      boolean not null default true,
    created_by  text,
    removed_by  text,
    removed_at  timestamptz,
    created_at  timestamptz not null default now()
);
create unique index if not exists uq_ap_approvers_live on ap_approvers (entity, step, lower(email)) where active;

-- The route chosen when the request was raised:
--   {"steps": ["reviewer","approver","finance"], "reviewer": {name,email}, "approver": {name,email}}
--   {"steps": ["finance"]}                     (a bill matched to its PO)
-- null = raised before routes existed: the old reviewer / final approver flow.
alter table ap_requests add column if not exists approval_route jsonb;
alter table ap_requests add column if not exists first_approver_name text;
alter table ap_requests add column if not exists first_approved_at timestamptz;
alter table ap_purchase_requests add column if not exists approval_route jsonb;
alter table ap_purchase_requests add column if not exists first_approver_name text;
alter table ap_purchase_requests add column if not exists first_approved_at timestamptz;

-- Finance Approval starts with the current final approver for every entity;
-- admins change the lists in APEX.
insert into ap_approvers (entity, step, name, email, created_by)
select '*', 'finance', 'Praphulla Subedi', 'praphulla@hexamatics.com', 'setup'
where not exists (select 1 from ap_approvers where step = 'finance');
