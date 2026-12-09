-- AP – PR: the requester's department (the Google Sheet tracker had it), 2026-12-09.
-- PR numbers move to the tracker's format <ENTITY>-<YYYY>-<MMDD>-<NNN> (app/services/ap_pr.next_reference);
-- reference stays text, unique.
alter table ap_purchase_requests add column if not exists department text;
