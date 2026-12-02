-- Supabase security advisor: "Security Definer View" on two old views.
-- Run in the Supabase SQL Editor.
--
-- A view normally runs with its creator's rights, so it can show rows the
-- table's Row Level Security would hide from the public API. security_invoker
-- makes it run with the rights of whoever queries it instead - the same rules
-- as the tables underneath. Nothing in the code reads either view (checked
-- 2 Dec 2026), and the server uses the service_role key, which is unaffected.
-- Nothing is deleted.

alter view public.orders_pipeline set (security_invoker = on);
alter view public.scratch_flexitallic_po_totals set (security_invoker = on);
