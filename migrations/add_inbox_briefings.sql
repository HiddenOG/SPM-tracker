-- The inbox agent's morning briefing: one per day, emailed to Godson (shadow
-- mode) and kept here for the platform's Inbox page.
-- Run in the Supabase SQL Editor.

create table if not exists inbox_briefings (
  day         date primary key,                  -- Lagos date it is for
  subject     text not null,
  content     jsonb not null,                    -- the agent's briefing: summary + sections of items
  html        text,                              -- as emailed
  sent_to     text,
  sent_at     timestamptz,
  error       text,
  created_at  timestamptz not null default now()
);

alter table inbox_briefings enable row level security;
