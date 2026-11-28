"""
inbox_cli.py - the inbox agent's hands. Each run of the agent (Claude Code,
started by inbox_agent_run.ps1) reads with these commands and writes back
with `apply`. Plain text out, so the agent reads it like a person would.

    python scripts/inbox_cli.py instructions       what Godson told you on WhatsApp, not yet handled
    python scripts/inbox_cli.py lessons            what you have been taught
    python scripts/inbox_cli.py new [--limit 20]   threads with unread email: card, open to-dos, new messages
    python scripts/inbox_cli.py thread <id>        every saved message in one thread
    python scripts/inbox_cli.py todos              every open to-do, oldest first
    python scripts/inbox_cli.py search <words>     saved emails whose subject or text has these words
    python scripts/inbox_cli.py order <PO>         a Chevron/NLNG order from the tracker
    python scripts/inbox_cli.py briefing           is today's briefing due + what to write it from
    python scripts/inbox_cli.py apply <file.json>  save what you decided (see APPLY below)

APPLY - one JSON object, every key optional:
  "threads":  [{"thread_id", "subject", "card", "parties", "links": {...}, "department", "state"}]
  "read":     ["gmail_id", ...]                      messages now taken into their thread card
  "verdicts": [{"gmail_id", "needs_reply": true|false, "department", "urgency": "high"|"normal"|"low",
               "reason"}]                            the judgement on each business email, and why
  "open":     [{"thread_id", "waiting_on": "us"|"them", "department", "who", "title",
               "detail", "since", "due_at", "ask": "text"}]
               "ask" (optional): ask Godson about it now - one WhatsApp message, its #code added for you
  "asks":     [{"id", "text"}]                       ask Godson about an existing open to-do
  "close":    [{"id", "status": "done"|"dismissed", "reason"}]
  "reminded": ["todo id", ...]                       to-dos you would have reminded a department about
  "handled":  [{"id", "reply"}]                      instructions you acted on; "reply" goes to Godson
  "lessons":  [{"lesson", "source"}]                 something you were taught, to remember for good
  "message":  "text"                                 anything else for Godson (rarely needed)
  "briefing": {...}                                  today's morning briefing, emailed to Godson
                                                     (shape: see scripts/inbox_briefing.py)
Asks are only sent 07:00-22:00 Lagos; outside those hours they are held back
(the to-do stays un-asked, so the next run in hours asks it).
"""
from __future__ import annotations

import json
import os
import random
import re
import statistics
import sys
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

from dotenv import load_dotenv
load_dotenv(os.path.join(ROOT, ".env"))

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

WAT = timezone(timedelta(hours=1))
MSG_CHARS = 4000
CONTEXT_MSGS = 4
ASK_FROM = int(os.environ.get("INBOX_ASK_FROM", "7"))     # Lagos hour, every day
ASK_UNTIL = int(os.environ.get("INBOX_ASK_UNTIL", "22"))
# Questions to Godson per run; the rest wait for the next run (a week's
# catch-up mustn't arrive as thirty messages at once).
MAX_ASKS = int(os.environ.get("INBOX_MAX_ASKS_PER_RUN", "6"))
_asked_this_run = 0
_CODE_LETTERS = "ABCDEFGHJKMNPQRSTUVWXYZ"


def _db():
    from db import get_client
    return get_client()


def _now():
    return datetime.now(timezone.utc)


def _t(v) -> datetime | None:
    if not v:
        return None
    d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _when(v) -> str:
    d = _t(v)
    return d.astimezone(WAT).strftime("%a %d %b %H:%M") if d else "?"


def _age(v) -> str:
    d = _t(v)
    if not d:
        return "?"
    h = (_now() - d).total_seconds() / 3600
    return f"{h / 24:.1f} days" if h >= 48 else f"{h:.0f} hours"


def ask_hours(now: datetime | None = None) -> bool:
    h = (now or _now()).astimezone(WAT).hour
    return ASK_FROM <= h < ASK_UNTIL


def _domain(addr: str) -> str:
    a = (addr or "").split("<")[-1].rstrip(">").strip().lower()
    return a.split("@", 1)[1] if "@" in a else ""


def reply_times(msgs: list) -> dict:
    """How long SPM took to answer each sending domain: for every incoming
    email, the time to SPM's next email in the same thread. {domain: [hours]}"""
    by_thread: dict = {}
    for m in msgs:
        by_thread.setdefault(m["thread_id"], []).append(m)
    out: dict = {}
    for rows in by_thread.values():
        rows.sort(key=lambda m: m["sent_at"])
        for i, m in enumerate(rows):
            if m["direction"] != "in" or m.get("automated"):
                continue
            nxt = next((r for r in rows[i + 1:] if r["direction"] == "out"), None)
            if nxt:
                out.setdefault(_domain(m.get("from_addr")), []).append(
                    (_t(nxt["sent_at"]) - _t(m["sent_at"])).total_seconds() / 3600)
    return out


def _usual(domain: str, times: dict) -> str:
    xs = times.get(domain) or []
    if len(xs) < 2:
        return f"SPM's usual reply time to {domain or 'this sender'}: not enough history yet"
    med = statistics.median(xs)
    return (f"SPM's usual reply time to {domain}: about {med:.0f}h" if med >= 1 else
            f"SPM's usual reply time to {domain}: under an hour") + f" ({len(xs)} replies seen)"


def _msg(m: dict, chars: int = MSG_CHARS) -> str:
    who = "SPM" if m["direction"] == "out" else (m.get("from_addr") or "?")
    files = f"\n  files: {', '.join(m['attachments'])}" if m.get("attachments") else ""
    body = (m.get("body") or "").strip()
    cut = f"\n  [... {len(body) - chars} more characters]" if len(body) > chars else ""
    return (f"- [{m['gmail_id']}] {_when(m['sent_at'])}  {'OUT' if m['direction'] == 'out' else 'IN'}  "
            f"from {who}  to {m.get('to_addrs') or '?'}"
            + (f"  cc {m['cc_addrs']}" if m.get("cc_addrs") else "")
            + f"\n  subject: {m.get('subject') or ''}{files}\n  " + body[:chars].replace("\n", "\n  ") + cut)


def _todo_line(t: dict) -> str:
    asked = f", asked Godson {t['ask_count']}x (last {_age(t['asked_at'])} ago)" if t.get("asked_at") else ", not asked yet"
    return (f"#{t.get('code') or '?'} ({t['id']}) waiting on {t['waiting_on'].upper()} "
            f"({t.get('department') or '?'}{', ' + t['who'] if t.get('who') else ''}) - {t['title']}\n"
            f"    since {_when(t['since'])} ({_age(t['since'])}), reminded {t['reminded_count']}x{asked}"
            f"{', due ' + _when(t['due_at']) if t.get('due_at') else ''}  thread {t['thread_id']}")


# ── reading ──────────────────────────────────────────────────────────────────

def cmd_instructions() -> None:
    db = _db()
    rows = (db.table("inbox_instructions").select("*").is_("handled_at", "null").order("created_at")
            .execute().data or [])
    if not rows:
        print("No new instructions from Godson.")
        return
    print(f"{len(rows)} instruction(s) from Godson, oldest first - act on each, then list it in 'handled':")
    for r in rows:
        todo = None
        if r.get("todo_id"):
            todo = (db.table("inbox_todos").select("*").eq("id", r["todo_id"]).limit(1).execute().data or [None])[0]
        print(f"\n- instruction {r['id']} at {_when(r['created_at'])}: \"{r['text']}\"")
        if todo:
            print("  about: " + _todo_line(todo))
        else:
            print("  (not tied to a to-do - a general instruction or question)")


def cmd_lessons() -> None:
    rows = (_db().table("inbox_lessons").select("*").eq("active", True).order("created_at")
            .execute().data or [])
    if not rows:
        print("No lessons yet.")
        return
    print(f"{len(rows)} lesson(s) you have been taught - they override the playbook where they differ:")
    for r in rows:
        print(f"- {r['lesson']}  ({r.get('source') or '?'}, {_when(r['created_at'])})")


def cmd_new(limit: int = 20) -> None:
    db = _db()
    # Newsletters and notifications: taken as read without a card.
    auto = (db.table("inbox_messages").select("gmail_id").is_("read_by_agent_at", "null")
            .eq("automated", True).limit(1000).execute().data or [])
    if auto:
        ids = [a["gmail_id"] for a in auto]
        for i in range(0, len(ids), 200):
            db.table("inbox_messages").update({"read_by_agent_at": _now().isoformat()}) \
                .in_("gmail_id", ids[i:i + 200]).execute()
        print(f"({len(auto)} automated emails - newsletters, notifications - set aside.)\n")
    unread = (db.table("inbox_messages").select("*").is_("read_by_agent_at", "null")
              .order("sent_at").limit(500).execute().data or [])
    if not unread:
        print("No unread email. Nothing new since the last run.")
        return
    since = (_now() - timedelta(days=90)).isoformat()
    history = (db.table("inbox_messages").select("thread_id,sent_at,direction,from_addr,automated")
               .gte("sent_at", since).limit(20000).execute().data or [])
    times = reply_times(history)
    threads: dict = {}
    for m in unread:
        threads.setdefault(m["thread_id"], []).append(m)
    order = sorted(threads, key=lambda t: threads[t][0]["sent_at"])
    print(f"{len(unread)} unread email(s) in {len(threads)} thread(s); showing {min(limit, len(order))} "
          f"thread(s), oldest first. Now: {_when(_now())} Lagos.\n")
    for tid in order[:limit]:
        new = threads[tid]
        card = (db.table("inbox_threads").select("*").eq("thread_id", tid).limit(1).execute().data or [None])[0]
        todos = (db.table("inbox_todos").select("*").eq("thread_id", tid).eq("status", "open")
                 .execute().data or [])
        print("=" * 78)
        print(f"THREAD {tid}   subject: {new[-1].get('subject') or ''}")
        if card:
            print(f"YOUR CARD (updated {_when(card.get('card_updated_at'))}): state={card.get('state')}  "
                  f"department={card.get('department')}  links={json.dumps(card.get('links') or {})}")
            print(f"  parties: {card.get('parties') or ''}\n  {card.get('card') or ''}")
        else:
            earlier = (db.table("inbox_messages").select("*").eq("thread_id", tid)
                       .lt("sent_at", new[0]["sent_at"]).order("sent_at", desc=True)
                       .limit(CONTEXT_MSGS).execute().data or [])
            print("NO CARD YET - a new thread to you." + (f" Earlier saved messages ({len(earlier)} most recent):"
                                                          if earlier else ""))
            for m in reversed(earlier):
                print(_msg(m, 800))
        for t in todos:
            print("OPEN TO-DO " + _todo_line(t))
        senders = {_domain(m.get("from_addr")) for m in new if m["direction"] == "in"}
        for d in sorted(s for s in senders if s):
            print(_usual(d, times))
        print("NEW:")
        for m in new:
            print(_msg(m))
        print()
    if len(order) > limit:
        print(f"... {len(order) - limit} more thread(s) with unread email - the next run takes them.")


def cmd_thread(tid: str) -> None:
    rows = (_db().table("inbox_messages").select("*").eq("thread_id", tid).order("sent_at")
            .execute().data or [])
    print(f"{len(rows)} saved message(s) in thread {tid}:")
    for m in rows:
        print(_msg(m, 2500))


def cmd_todos() -> None:
    rows = (_db().table("inbox_todos").select("*").eq("status", "open").order("since")
            .execute().data or [])
    print(f"Now: {_when(_now())} Lagos. Asking Godson is {'OPEN' if ask_hours() else 'CLOSED (quiet hours)'}.")
    if not rows:
        print("No open to-dos.")
        return
    print(f"{len(rows)} open to-do(s), oldest first:")
    for t in rows:
        print("- " + _todo_line(t))


def cmd_search(words: str) -> None:
    w = words.replace(",", " ").replace("%", "")
    rows = (_db().table("inbox_messages").select("*").or_(f"subject.ilike.%{w}%,body.ilike.%{w}%")
            .order("sent_at", desc=True).limit(10).execute().data or [])
    print(f"{len(rows)} saved email(s) mention '{words}' (newest first, max 10):")
    for m in rows:
        print(f"  thread {m['thread_id']}")
        print(_msg(m, 600))


def cmd_briefing() -> None:
    """Whether today's briefing is due, and everything it should be written from."""
    import inbox_briefing as B
    db = _db()
    print(B.status(db))
    print(f"Now: {_when(_now())} Lagos.\n")
    todos = (db.table("inbox_todos").select("*").eq("status", "open").order("since").execute().data or [])
    cards = {c["thread_id"]: c for c in (db.table("inbox_threads").select("*").execute().data or [])}
    print(f"OPEN TO-DOS ({len(todos)}), each with its thread card:")
    for t in todos:
        c = cards.get(t["thread_id"]) or {}
        print("- " + _todo_line(t))
        if t.get("detail"):
            print(f"    detail: {t['detail']}")
        print(f"    card ({c.get('state')}, {c.get('department')}): {c.get('card') or '(no card)'}")
        print(f"    parties: {c.get('parties') or ''}")
    since = (_now() - timedelta(hours=30)).isoformat()
    closed = (db.table("inbox_todos").select("*").neq("status", "open").gte("closed_at", since)
              .execute().data or [])
    print(f"\nCLOSED IN THE LAST DAY ({len(closed)}):")
    for t in closed:
        print(f"- #{t.get('code')} {t['title']} -> {t['status']}: {t.get('closed_reason') or ''}")
    recent = [c for c in cards.values() if c.get("card_updated_at") and c["card_updated_at"] >= since
              and c.get("state") in ("fyi", "done", "waiting_on_them", "in_progress")]
    print(f"\nOTHER THREADS UPDATED IN THE LAST DAY - for 'waiting on others' and FYI (wins, losses, shipped) ({len(recent)}):")
    for c in recent:
        print(f"- [{c.get('state')}] thread {c['thread_id']} {c.get('subject') or ''}: {c.get('card') or ''}")


def cmd_order(po: str) -> None:
    import mcp_server as M
    print(M.order_detail(po))


# ── writing ──────────────────────────────────────────────────────────────────

def shadow_to() -> str:
    return os.environ.get("INBOX_SHADOW_TO", "").strip()


def new_code(db) -> str:
    for _ in range(50):
        code = random.choice(_CODE_LETTERS) + str(random.randint(1, 99))
        if not db.table("inbox_todos").select("id").eq("code", code).limit(1).execute().data:
            return code
    return random.choice(_CODE_LETTERS) + str(random.randint(100, 999))


def _queue(db, body: str, todo_id: str | None = None) -> bool:
    to = shadow_to()
    if not to:
        return False
    db.table("whatsapp_outbox").insert({"to_chat": to, "body": body, "source": "inbox-agent",
                                        "todo_id": todo_id}).execute()
    return True


_MONEY = re.compile(r"(?:[$£€₦]|\b(?:USD|GBP|EUR|NGN|N)\s?)\s?\d[\d,]*(?:\.\d+)?(?:\s?(?:k|m|million))?", re.I)
_OPTIONS = {"us": "Reply *1* remind the department · *2* draft a reply · *3* no reply needed - or tell me what to do",
            "them": "Reply *1* draft a chase for me · *2* remind procurement to chase · *3* leave it - or tell me what to do"}


def scrub_money(text: str) -> str:
    """Prices and amounts stay out of WhatsApp (an unofficial number)."""
    return _MONEY.sub("(amount - see the email)", text)


def with_options(text: str, waiting_on: str) -> str:
    """Every question ends with what Godson can reply, if the agent left it off."""
    if re.search(r"\breply\b.*\*?1\*?", text, re.I | re.S):
        return text
    return text.rstrip() + "\n" + _OPTIONS.get(waiting_on, _OPTIONS["us"])


def _ask(db, todo: dict, text: str) -> bool:
    """One WhatsApp message to Godson about one to-do, its #code in front."""
    global _asked_this_run
    if not ask_hours():
        return False
    # Counted across the last hour in the outbox, not per call: a run applies
    # several times, and counting per call let 32 questions out in one go.
    hour_ago = (_now() - timedelta(hours=1)).isoformat()
    recent = (db.table("whatsapp_outbox").select("id", count="exact").eq("source", "inbox-agent")
              .not_.is_("todo_id", "null").gte("created_at", hour_ago).limit(1).execute().count or 0)
    if recent >= MAX_ASKS:
        return False
    _asked_this_run += 1
    body = f"#{todo['code']} · " + with_options(scrub_money(text.strip()), todo.get("waiting_on"))
    if not _queue(db, body, todo["id"]):
        return False
    db.table("inbox_todos").update({"asked_at": _now().isoformat(),
                                    "ask_count": (todo.get("ask_count") or 0) + 1}).eq("id", todo["id"]).execute()
    return True


def cmd_apply(path: str) -> None:
    with open(path, encoding="utf-8") as f:
        plan = json.load(f)
    db = _db()
    now = _now().isoformat()
    done, notes = [], []

    for t in plan.get("threads") or []:
        if not t.get("thread_id"):
            continue
        last = (db.table("inbox_messages").select("sent_at").eq("thread_id", t["thread_id"])
                .order("sent_at", desc=True).limit(1).execute().data or [{}])[0].get("sent_at")
        row = {k: t.get(k) for k in ("thread_id", "subject", "card", "parties", "department", "state")}
        row.update({"links": t.get("links") or {}, "card_updated_at": now, "last_message_at": last})
        db.table("inbox_threads").upsert(row, on_conflict="thread_id").execute()
    done.append(f"{len(plan.get('threads') or [])} card(s) saved")

    ids = [str(i) for i in plan.get("read") or []]
    for i in range(0, len(ids), 200):
        db.table("inbox_messages").update({"read_by_agent_at": now}).in_("gmail_id", ids[i:i + 200]).execute()
    done.append(f"{len(ids)} email(s) read")

    verdicts = [v for v in plan.get("verdicts") or [] if v.get("gmail_id")]
    for v in verdicts:
        db.table("inbox_messages").update({"verdict": {k: v.get(k) for k in
                                                       ("needs_reply", "department", "urgency", "reason")}}) \
            .eq("gmail_id", str(v["gmail_id"])).execute()
    done.append(f"{len(verdicts)} judgement(s) logged")

    opened = asked = held = 0
    for o in plan.get("open") or []:
        if not (o.get("thread_id") and o.get("title") and o.get("waiting_on") in ("us", "them")):
            notes.append(f"skipped a to-do missing thread_id/title/waiting_on: {o.get('title')}")
            continue
        if not db.table("inbox_threads").select("thread_id").eq("thread_id", o["thread_id"]).limit(1).execute().data:
            db.table("inbox_threads").insert({"thread_id": o["thread_id"]}).execute()
        row = db.table("inbox_todos").insert({
            "code": new_code(db), "thread_id": o["thread_id"], "waiting_on": o["waiting_on"],
            "department": o.get("department"), "who": o.get("who"), "title": o["title"],
            "detail": o.get("detail"), "since": o.get("since") or now, "due_at": o.get("due_at")}).execute().data[0]
        opened += 1
        if o.get("ask"):
            if _ask(db, row, o["ask"]):
                asked += 1
            else:
                held += 1
    done.append(f"{opened} to-do(s) opened")

    for a in plan.get("asks") or []:
        todo = (db.table("inbox_todos").select("*").eq("id", a.get("id")).limit(1).execute().data or [None])[0]
        if todo and a.get("text"):
            if _ask(db, todo, a["text"]):
                asked += 1
            else:
                held += 1
    done.append(f"{asked} question(s) sent to Godson" +
                (f", {held} held (quiet hours or the {MAX_ASKS}-per-run limit) - ask them on a later run"
                 if held else ""))

    for c in plan.get("close") or []:
        if c.get("id"):
            db.table("inbox_todos").update({"status": c.get("status") if c.get("status") in ("done", "dismissed") else "done",
                                            "closed_at": now, "closed_reason": c.get("reason")}).eq("id", c["id"]).execute()
    done.append(f"{len(plan.get('close') or [])} to-do(s) closed")

    for tid in plan.get("reminded") or []:
        row = (db.table("inbox_todos").select("reminded_count").eq("id", tid).limit(1).execute().data or [None])[0]
        if row is not None:
            db.table("inbox_todos").update({"reminded_count": (row["reminded_count"] or 0) + 1,
                                            "last_reminded_at": now}).eq("id", tid).execute()

    for h in plan.get("handled") or []:
        if not h.get("id"):
            continue
        db.table("inbox_instructions").update({"handled_at": now, "result": h.get("reply")}).eq("id", h["id"]).execute()
        if h.get("reply"):
            _queue(db, h["reply"])                    # an answer to Godson: any hour
    done.append(f"{len(plan.get('handled') or [])} instruction(s) handled")

    for les in plan.get("lessons") or []:
        if les.get("lesson"):
            db.table("inbox_lessons").insert({"lesson": les["lesson"], "source": les.get("source")}).execute()
    if plan.get("lessons"):
        done.append(f"{len(plan['lessons'])} lesson(s) saved")

    msg = (plan.get("message") or "").strip()
    if msg and _queue(db, msg):
        done.append("message queued")

    if plan.get("briefing"):
        import inbox_briefing as B
        done.append(B.save_and_send(db, plan["briefing"]))
    if not shadow_to():
        notes.append("INBOX_SHADOW_TO is not set - nothing can be sent to Godson")
    print("Applied: " + "; ".join(done) + "." + ("\nNotes: " + "; ".join(notes) if notes else ""))


if __name__ == "__main__":
    a = sys.argv[1:]
    if not a:
        print(__doc__)
    elif a[0] == "instructions":
        cmd_instructions()
    elif a[0] == "lessons":
        cmd_lessons()
    elif a[0] == "new":
        cmd_new(int(a[a.index("--limit") + 1]) if "--limit" in a else 20)
    elif a[0] == "thread" and len(a) > 1:
        cmd_thread(a[1])
    elif a[0] == "todos":
        cmd_todos()
    elif a[0] == "search" and len(a) > 1:
        cmd_search(" ".join(a[1:]))
    elif a[0] == "order" and len(a) > 1:
        cmd_order(a[1])
    elif a[0] == "briefing":
        cmd_briefing()
    elif a[0] == "apply" and len(a) > 1:
        cmd_apply(a[1])
    else:
        print(__doc__)
