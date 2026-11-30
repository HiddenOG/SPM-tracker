-- Who the inbox agent's items go to on WhatsApp. Run in the Supabase SQL Editor.
--
-- The cloud agent ends each item with a line like "For: Oghenero" (or
-- "For: Felix, Tosan"); scripts/agent_relay.py looks each name up here and
-- sends the item to that number. Kept apart from users because not everyone
-- the agent writes to has an SPM account (Madam Tosan, logistics).
-- Rows hold phone numbers, so they are added from a local script, never
-- written into a committed file.

create table if not exists agent_people (
  id               uuid primary key default gen_random_uuid(),
  name             text not null,                 -- as the agent writes it: 'Oghenero'
  aliases          text[] not null default '{}',  -- other ways it may be written: 'Ghenero', 'Madam Ghenero'
  whatsapp_number  text not null unique,          -- digits with country code: 2348...
  role             text,                          -- one line, for reference
  copy_all         boolean not null default false,-- gets a copy of every item (Godson, while trialling)
  active           boolean not null default true,
  created_at       timestamptz not null default now()
);

alter table agent_people enable row level security;
