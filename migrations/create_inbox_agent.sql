-- The inbox agent: the "employee" that lives in specialpiping@gmail.com.
-- Run in the Supabase SQL Editor.
--
-- Three layers, all rebuildable from Gmail:
--   inbox_messages  every email, in and out, saved as it arrives (inbox_feed.py)
--   inbox_threads   the agent's own card for each conversation: what it is,
--                   who is involved, where it stands, who owes whom what
--   inbox_todos     what someone is waiting on - opened and closed by the agent
-- plus whatsapp_outbox, how anything (the agent's runs included) asks the
-- WhatsApp agent to send a message.

create table if not exists inbox_messages (
  gmail_id        text primary key,              -- Gmail's message id, decimal (as gmail_api gives it)
  thread_id       text not null,
  sent_at         timestamptz not null,           -- Gmail's internal date
  direction       text not null check (direction in ('in', 'out')),
  from_addr       text,
  to_addrs        text,
  cc_addrs        text,
  subject         text,
  body            text,                           -- the message's own words, quoted history removed
  history_trimmed boolean not null default false, -- quoted earlier messages were cut off
  attachments     jsonb not null default '[]',    -- file names
  labels          text[],
  automated       boolean not null default false, -- noreply, notifications, newsletters
  read_by_agent_at timestamptz,                   -- the agent has taken it into its thread card
  verdict         jsonb,                          -- the agent's judgement and why:
                                                  -- {needs_reply, department, urgency, reason}
  created_at      timestamptz not null default now()
);
create index if not exists idx_inbox_messages_thread on inbox_messages(thread_id, sent_at);
create index if not exists idx_inbox_messages_unread on inbox_messages(sent_at) where read_by_agent_at is null;

create table if not exists inbox_threads (
  thread_id        text primary key,
  subject          text,
  card             text,                          -- the agent's running summary
  parties          text,                          -- who is in it: companies and people
  links            jsonb not null default '{}',   -- PO / SO / quote / bid numbers it is about
  department       text,                          -- who at SPM it belongs to
  state            text,                          -- the agent's word for where it stands
  last_message_at  timestamptz,
  card_updated_at  timestamptz,
  created_at       timestamptz not null default now()
);

create table if not exists inbox_todos (
  id               uuid primary key default gen_random_uuid(),
  code             text unique,                   -- short handle shown on WhatsApp, e.g. A7
  asked_at         timestamptz,                   -- last time Godson was asked about it
  ask_count        int not null default 0,
  thread_id        text references inbox_threads(thread_id) on delete cascade,
  waiting_on       text not null check (waiting_on in ('us', 'them')),
  department       text,                          -- procurement, warehouse, accounts, admin
  who              text,                          -- the outside party, or the SPM person if known
  title            text not null,                 -- one line: what is needed
  detail           text,
  since            timestamptz not null,          -- when the wait began (the email's date)
  due_at           timestamptz,
  status           text not null default 'open' check (status in ('open', 'done', 'dismissed')),
  closed_at        timestamptz,
  closed_reason    text,
  reminded_count   int not null default 0,
  last_reminded_at timestamptz,
  created_at       timestamptz not null default now()
);
create index if not exists idx_inbox_todos_open on inbox_todos(status, since) where status = 'open';

-- What Godson told the agent on WhatsApp: a reply to one of its questions
-- (or a message starting with its #code). The next run acts on each and says
-- what it did.
create table if not exists inbox_instructions (
  id           uuid primary key default gen_random_uuid(),
  todo_id      uuid references inbox_todos(id) on delete set null,
  code         text,
  text         text not null,
  from_number  text,
  created_at   timestamptz not null default now(),
  handled_at   timestamptz,
  result       text
);
create index if not exists idx_inbox_instructions_open on inbox_instructions(created_at) where handled_at is null;

-- What the agent has been taught ("Wood always confirms by phone - no reply
-- needed"). Read at the start of every run, next to the playbook.
create table if not exists inbox_lessons (
  id          uuid primary key default gen_random_uuid(),
  lesson      text not null,
  source      text,                               -- e.g. 'Godson on #A7'
  active      boolean not null default true,
  created_at  timestamptz not null default now()
);

create table if not exists whatsapp_outbox (
  id            uuid primary key default gen_random_uuid(),
  to_chat       text not null,                    -- a number (2348...) or a group id (...@g.us)
  body          text not null,
  source        text,                             -- what asked for it, e.g. 'inbox-agent'
  todo_id       uuid references inbox_todos(id) on delete set null,  -- the item this message is about
  wa_message_id text,                             -- WhatsApp's id once sent: a reply to it finds the item
  created_at    timestamptz not null default now(),
  sent_at       timestamptz,
  error         text
);
create index if not exists idx_whatsapp_outbox_unsent on whatsapp_outbox(created_at) where sent_at is null;
create index if not exists idx_whatsapp_outbox_wa on whatsapp_outbox(wa_message_id);

alter table inbox_messages  enable row level security;
alter table inbox_threads   enable row level security;
alter table inbox_todos     enable row level security;
alter table whatsapp_outbox enable row level security;
alter table inbox_instructions enable row level security;
alter table inbox_lessons   enable row level security;
