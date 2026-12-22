-- Read-only database login for the finance agents (Hexa Finance Command).
--
-- Run once against the APEX database (the same one as DATABASE_URL) in the
-- Neon SQL Editor, logged in as the database owner. Safe to run again: it
-- re-applies the grants, so run it again after adding tables or columns.
--
-- Create the role here, in SQL, not from the Neon Console's Roles page: Neon
-- makes every Console-created role a member of neon_superuser, which is not
-- read-only.
--
-- Before running: replace CHANGE_ME_TO_A_LONG_RANDOM_PASSWORD below with a
-- new random password (Neon needs at least 60 bits of entropy, e.g. the
-- output of `openssl rand -base64 30`). Don't commit the real password.
--
-- What the agents can read
--   * Every table listed in readable_tables below, except the columns in
--     hidden_columns.
--   * Nothing is writable: no INSERT/UPDATE/DELETE grants, and every session
--     of this role starts read-only.
--
-- What they never see
--   * Approval-link tokens (payroll_approval_tokens, ap_approval_tokens,
--     ap_pr_approval_tokens): a token is enough to approve a payment.
--   * users.password_hash and users.invite_token.
--   * Bank upload files, bank receipts and payment workbooks (base64 files
--     holding account numbers), and payee bank details on payment batches.
--   * Statutory filing files (EPF/SOCSO etc. hold IC numbers).
--   * The personal-data tables: consultant_master, consultant_directory,
--     consultant_finance_profiles, consultant_bank_overrides, ap_vendor_banks,
--     nepal_employee_master (bank accounts, IC/passport numbers, salaries).
--     To grant them later, add them to readable_tables, after a decision on
--     whether the agents may hold that data.

do $$
declare
    pw text := 'CHANGE_ME_TO_A_LONG_RANDOM_PASSWORD';
begin
    if pw like 'CHANGE_ME%' then
        raise exception 'Set a real password in this script before running it.';
    end if;
    if exists (select 1 from pg_roles where rolname = 'finance_agents_ro') then
        execute format('alter role finance_agents_ro with login password %L', pw);
    else
        execute format('create role finance_agents_ro with login password %L '
                       'nosuperuser nocreatedb nocreaterole noinherit', pw);
    end if;
end $$;

alter role finance_agents_ro set default_transaction_read_only = on;
alter role finance_agents_ro set statement_timeout = '60s';
alter role finance_agents_ro set idle_in_transaction_session_timeout = '60s';

do $$ begin execute format('grant connect on database %I to finance_agents_ro', current_database()); end $$;
grant usage on schema public to finance_agents_ro;
revoke create on schema public from finance_agents_ro;

do $$
declare
    readable_tables text[] := array[
        'payroll_cases', 'payroll_audit_log',
        'journal_posts', 'statutory_submissions', 'app_counters',
        'ap_requests', 'ap_purchase_requests', 'ap_payment_batches',
        'ap_recurring', 'ap_approvers', 'ap_audit_log',
        'client_document_profiles', 'consultant_documents', 'consultant_sighting',
        'users'
    ];
    -- table.column pairs left out of the grant
    hidden_columns text[] := array[
        'users.password_hash', 'users.invite_token',
        'payroll_cases.bank_file_data', 'payroll_cases.bank_receipt_data',
        'ap_payment_batches.upload_data', 'ap_payment_batches.workbook_data',
        'ap_payment_batches.payees',
        'statutory_submissions.submission_file'
    ];
    t text;
    cols text;
begin
    foreach t in array readable_tables loop
        if to_regclass('public.' || t) is null then
            raise notice 'Skipping %: no such table', t;
            continue;
        end if;
        -- start from nothing so a column hidden later is really taken away
        select string_agg(quote_ident(column_name), ', ')
          into cols
          from information_schema.columns
         where table_schema = 'public' and table_name = t;
        execute format('revoke all on public.%I from finance_agents_ro', t);
        execute format('revoke all (%s) on public.%I from finance_agents_ro', cols, t);
        select string_agg(quote_ident(column_name), ', ' order by ordinal_position)
          into cols
          from information_schema.columns
         where table_schema = 'public' and table_name = t
           and (t || '.' || column_name) <> all (hidden_columns);
        execute format('grant select (%s) on public.%I to finance_agents_ro', cols, t);
    end loop;
end $$;

-- Check: should list only SELECT, and no token tables.
-- select table_name, column_name from information_schema.column_privileges
--  where grantee = 'finance_agents_ro' order by 1, 2;
