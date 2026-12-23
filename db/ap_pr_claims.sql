-- Purchase requests for staff claims: the employee pays the vendors and is
-- repaid by a staff claim raised against the PR, so no purchase order is issued.
-- Run once in the Neon SQL Editor (safe to run again).

alter table ap_purchase_requests add column if not exists payment_mode text;   -- null or 'po': vendor invoice against a PO; 'claim': staff claims
