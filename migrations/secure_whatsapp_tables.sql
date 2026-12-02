-- Lock down the WhatsApp tables. Run in the Supabase SQL Editor.
--
-- The WhatsApp library (neonize / whatsmeow) creates its own whatsmeow_*
-- tables in the public schema the first time the agent logs in, with Row
-- Level Security off. They hold the office number's WhatsApp login keys, so
-- through the Supabase API anyone with the project's anon key could read
-- them. whatsapp_messages (the agent's chat log) was also created without RLS.
--
-- RLS on with no policies = the API's anon and logged-in roles see nothing.
-- The agent is not affected: it connects as the postgres user (owner of the
-- whatsmeow tables, which bypasses RLS) and the scripts use the service_role
-- key (which also bypasses it). Safe to run again; also picks up any
-- whatsmeow table a library upgrade adds later.

do $$
declare t text;
begin
  for t in
    select tablename from pg_tables
    where schemaname = 'public'
      and (tablename like 'whatsmeow\_%' or tablename = 'whatsapp_messages')
  loop
    execute format('alter table public.%I enable row level security', t);
    execute format('revoke all on public.%I from anon, authenticated', t);
  end loop;
end $$;

-- Check: every row should say true.
select tablename, rowsecurity
from pg_tables
where schemaname = 'public'
  and (tablename like 'whatsmeow\_%' or tablename = 'whatsapp_messages')
order by tablename;
