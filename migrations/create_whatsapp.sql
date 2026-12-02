-- WhatsApp agent: who is who, and every message it took in or sent.
-- Run in the Supabase SQL Editor.
--
-- scripts/whatsapp_agent.py answers only numbers found in users.whatsapp_number,
-- and answers each person as their own SPM account (so prices only go to the
-- roles that may see them). Numbers are stored as digits with the country
-- code and no plus: 2348012345678.

alter table users add column if not exists whatsapp_number text;
create unique index if not exists idx_users_whatsapp_number
  on users(whatsapp_number) where whatsapp_number is not null;

-- One row per message the agent dealt with: questions put to it (direction
-- 'in') and everything it said (direction 'out'). It is the agent's memory of
-- a chat - the last few exchanges go back with each new question - and the
-- record of what it told people. Messages in the group that were not meant
-- for the agent are not kept.
create table if not exists whatsapp_messages (
  id             uuid primary key default gen_random_uuid(),
  wa_message_id  text unique,                 -- WhatsApp's own id; a redelivered message is skipped
  chat_jid       text not null,               -- the group or private chat
  is_group       boolean not null default false,
  direction      text not null check (direction in ('in', 'out')),
  kind           text not null default 'chat', -- 'chat' = a question or its answer; 'alert' = sent unprompted
  alert_key      text unique,                 -- for alerts: what it was about, so it is never sent twice
  sender_number  text,
  user_id        uuid references users(id) on delete set null,
  user_name      text,
  body           text,
  created_at     timestamptz not null default now()
);

create index if not exists idx_whatsapp_messages_chat
  on whatsapp_messages(chat_jid, created_at desc);

-- Server-side only (service_role bypasses RLS); nothing for the public API.
alter table whatsapp_messages enable row level security;
