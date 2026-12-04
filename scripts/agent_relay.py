"""
agent_relay.py - carries the cloud inbox agent's reports to WhatsApp, and
Godson's answers back to it.

The brain for now is the scheduled agent on claude.ai. It emails its reports
from specialpiping@gmail.com with subjects starting "[SPM Inbox Agent]"; the
inbox feed saves them (as automated mail, never business mail). This module:

  relay_pending()   finds reports not yet relayed, takes the plain-text part
                    from Gmail, splits it on lines that are exactly "-----",
                    and queues each piece as its own WhatsApp message to
                    Godson, in order. "[SPM Inbox Agent] URGENT ..." goes at
                    once; other reports wait for 07:00-22:00 Lagos.
  send_feedback()   emails one of Godson's WhatsApp answers to
                    specialpiping+agent@gmail.com, subject
                    "[SPM Inbox Agent] Feedback #<code>", for the agent's next
                    check to read. Sent with the Gmail app password (no extra
                    Gmail permission needed).

A report is relayed once: its pieces are queued in whatsapp_outbox with
source "relay:<gmail id>", and a report with any such row is never queued again.
"""
from __future__ import annotations

import os
import re
import smtplib
import sys
from datetime import datetime, timedelta, timezone
from email.mime.text import MIMEText

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

WAT = timezone(timedelta(hours=1))
PREFIX = "[SPM Inbox Agent]"
FEEDBACK_TO = os.environ.get("INBOX_FEEDBACK_TO", "specialpiping+agent@gmail.com")
HOURS = (int(os.environ.get("INBOX_ASK_FROM", "7")), int(os.environ.get("INBOX_ASK_UNTIL", "22")))
LOOKBACK_DAYS = 2
_SPLIT = re.compile(r"^\s*-{5}\s*$", re.M)
_CODE = re.compile(r"#(\w{1,8})\b")


def enabled() -> bool:
    return os.environ.get("INBOX_RELAY") == "1"


def is_report(subject: str) -> bool:
    s = (subject or "").strip()
    return s.startswith(PREFIX) and not s[len(PREFIX):].strip().lower().startswith("feedback")


def is_urgent(subject: str) -> bool:
    return (subject or "").strip()[len(PREFIX):].strip().upper().startswith("URGENT")


def pieces(text: str) -> list[str]:
    """A report's plain text cut into WhatsApp messages on '-----' lines."""
    return [p.strip() for p in _SPLIT.split(text or "") if p.strip()]


def code_in(text: str) -> str:
    """The first #code in a message ('#114', '#A7'), without the '#'."""
    m = _CODE.search(text or "")
    return m.group(1) if m else ""


_FOR = re.compile(r"^\s*[*_]*\s*for\s*[*_]*\s*:\s*[*_]*\s*(.+?)\s*[*_]*\s*$", re.I | re.M)


def is_group_brief(subject: str) -> bool:
    return "GROUP BRIEF" in (subject or "").upper()


def for_names(piece: str) -> list[str]:
    """Who an item is for, from its 'For: Oghenero, Felix' line."""
    m = _FOR.search(piece or "")
    if not m:
        return []
    return [n.strip(" .*_") for n in re.split(r",|&|/|\band\b", m.group(1), flags=re.I) if n.strip(" .*_")]


def _norm(s: str) -> str:
    s = re.sub(r"\b(mr|mrs|miss|madam|ms|engr|dr)\.?\s+", "", (s or "").lower())
    return " ".join(s.split())


def match_people(names: list[str], people: list[dict]) -> list[dict]:
    """The people rows those names mean: full name, first name or an alias,
    ignoring Mr/Madam/Miss and case."""
    out = []
    for n in names:
        key = _norm(n)
        for p in people:
            cands = {_norm(p["name"])} | {_norm(a) for a in (p.get("aliases") or [])}
            firsts = {c.split()[0] for c in cands if c}
            if (key in cands or key.split()[0] in firsts) and p not in out:
                out.append(p)
                break
    return out


def people() -> list[dict]:
    from db import get_client
    try:
        return get_client().table("agent_people").select("*").eq("active", True).execute().data or []
    except Exception:
        return []                                      # table not created yet


_ROUTING_LINE = re.compile(r"^\s*[*_]*\s*(for|responsible by role|handling in thread)\s*[*_]*\s*:.*$\n?",
                           re.I | re.M)


_ITEM_CODE = re.compile(r"(?<![\w/])#\d{1,4}\b[ \t]*")
_OPTIONS_LINE = re.compile(r"^\s*[*_]*\s*reply\s+1\b.*$\n?", re.I | re.M)


def readable(text: str) -> str:
    """What people see: no '#130' item codes and no 'Reply 1 remind · 2 draft'
    line - the relay remembers which item a message is, so replies still work."""
    out = _OPTIONS_LINE.sub("", _ITEM_CODE.sub("", text or ""))
    out = re.sub(r"·\s*·", "·", out)
    out = re.sub(r"[ \t]*\((?:see|ref|re|also)?[ \t]*\)", "", out, flags=re.I)   # "(see #117)" left empty
    out = re.sub(r"\n{3,}", "\n\n", out).strip()
    return spaced(out)


def is_open_list(text: str) -> bool:
    """A person's list of open items: 'Morning Felix - you still have these
    open:' from the agent, or the relay's own '📋 Your open items'."""
    first = (text or "").lstrip().split("\n", 1)[0]
    return (first.startswith("📋 Your open items")
            or bool(re.match(r"(good\s+)?(morning|afternoon|evening)\b", first, re.I)))


def spaced(text: str) -> str:
    """Open lists get an empty line between items, so they don't read as one block."""
    if not is_open_list(text):
        return text
    head, _, rest = text.partition("\n")
    lines = [l.strip() for l in rest.splitlines() if l.strip()]
    return head + ("\n\n" + "\n\n".join(lines) if lines else "")


def for_staff(piece: str) -> str:
    """The item as its owner sees it: without the For: / Responsible by role: /
    Handling in thread: lines - they get it directly, so those say nothing."""
    return _ROUTING_LINE.sub("", piece).strip()


def route(piece: str, crew: list[dict], fallback: str) -> list[tuple[str, str]]:
    """[(number, text)] for one item: its 'For:' people, plus a labelled copy
    for anyone marked copy_all who isn't already getting it. With nobody in
    the directory, everything goes to `fallback` (Godson) as before."""
    if not crew:
        return [(fallback, piece)] if fallback else []
    targets = match_people(for_names(piece), crew)
    sends = [(p["whatsapp_number"], for_staff(piece)) for p in targets]
    got = {p["whatsapp_number"] for p in targets}
    for p in crew:
        if p.get("copy_all") and p["whatsapp_number"] not in got:
            label = (f"📋 Copy - sent to {', '.join(t['name'] for t in targets)}"
                     if targets else "")
            sends.append((p["whatsapp_number"], f"{label}\n{piece}" if label else piece))
    if not sends and fallback:
        sends.append((fallback, piece))
    return sends


BUNDLE_AT = int(os.environ.get("INBOX_BUNDLE_AT", "3"))
_KINDS = {"✅": "done", "🔴": "urgent", "🟡": "normal", "⚪": "low", "🧭": "decision"}


def kind(piece: str) -> str:
    """'done', 'urgent', 'normal', 'low', 'decision' or '' - from the item's
    first line ('🔴 URGENT · #130 ...', '✅ DONE · #122 ...')."""
    head = (piece or "").strip().splitlines()[0] if (piece or "").strip() else ""
    for mark, k in _KINDS.items():
        if head.startswith(mark) or head.upper().lstrip("*_ ").startswith(k.upper()):
            return k
    return ""


def _bundle(items: list[str]) -> str:
    lines = [readable(i.strip().splitlines()[0]).replace(" · ", " - ", 1) for i in items]
    return (f"📋 Your open items ({len(items)})\n" + "\n".join(lines)
            + "\n\nReply to this message if you've handled any of them or need help.")


def plan(parts: list[str], crew: list[dict], fallback: str) -> list[tuple[str, str]]:
    """Every message one report becomes, kept from flooding anyone:
    - DONE items go to nobody but the copy_all people (Godson) - staff only
      hear about work still to do;
    - urgent items always go one by one;
    - when one person has more than BUNDLE_AT other items in the report,
      those come as ONE list message (each item's first line) instead."""
    copy_all = {p["whatsapp_number"] for p in crew if p.get("copy_all")}
    out: list[tuple[str, str]] = []
    held: dict[str, list[str]] = {}
    sent_to: dict[str, list[tuple[str, str]]] = {}     # copy_all number -> [(person, title)]
    for p in parts:
        k = kind(p)
        for n, t in route(p, crew, fallback):
            if n in copy_all and t.startswith("📋 Copy"):
                # Not a copy of every item (too many messages for one number):
                # done items in full, the rest as one summary at the end.
                if k == "done":
                    out.append((n, p))
                else:
                    who = [x["name"] for x in match_people(for_names(p), crew) if not x.get("copy_all")]
                    sent_to.setdefault(n, []).extend((w, _short(p)) for w in who)
            elif n in copy_all or n == fallback:
                out.append((n, t))
            elif k == "done":
                continue
            elif k == "urgent":
                out.append((n, t))
            else:
                held.setdefault(n, []).append(t)
    for n, items in held.items():
        if len(items) > BUNDLE_AT:
            out.append((n, _bundle(items)))
        else:
            out.extend((n, t) for t in items)
    for n, pairs in sent_to.items():
        out.append((n, _summary(pairs)))
    return out


def _short(piece: str) -> str:
    """An item's title for Godson's summary: '🟡 New Chevron PO for flanges',
    or 'open list (16)' for a 'Morning Felix - you still have 16 things open'."""
    first = readable((piece or "").strip().splitlines()[0]) if (piece or "").strip() else ""
    m = re.search(r"still have (\d+)", first, re.I)
    if m and first.lower().startswith("morning"):
        return f"open list ({m.group(1)})"
    first = re.sub(r"^(\S+)\s+(URGENT|NORMAL|LOW)\s*[-·]\s*", r"\1 ", first)
    return first[:80]


def _summary(pairs: list[tuple[str, str]]) -> str:
    """One message for Godson: who got what from this report."""
    by: dict[str, list[str]] = {}
    for who, title in pairs:
        by.setdefault(who, []).append(title)
    lines = [f"• {who}: " + "; ".join(titles) for who, titles in by.items()]
    return "📋 Sent to the team from this report:\n" + "\n".join(lines)


def in_hours(now: datetime | None = None) -> bool:
    h = (now or datetime.now(WAT)).astimezone(WAT).hour
    return HOURS[0] <= h < HOURS[1]


def _plain_text(gmail_id: str) -> str:
    import gmail_api as G
    msg = G._get(f"messages/{G._hex(gmail_id)}", {"format": "full"})
    return G._hit(msg, 400_000)["text"] or ""


def relay_pending() -> int:
    """Queue every report not relayed yet. Returns how many pieces were queued."""
    from db import get_client
    to = os.environ.get("INBOX_SHADOW_TO", "").strip()
    if not to:
        return 0
    db = get_client()
    since = (datetime.now(timezone.utc) - timedelta(days=LOOKBACK_DAYS)).isoformat()
    reports = (db.table("inbox_messages").select("gmail_id,subject,sent_at").eq("direction", "out")
               .like("subject", f"{PREFIX}%").gte("sent_at", since).order("sent_at").execute().data or [])
    queued = 0
    crew = None
    for r in reports:
        if not is_report(r["subject"]):
            continue
        source = f"relay:{r['gmail_id']}"
        if (db.table("whatsapp_outbox").select("id").eq("source", source).limit(1).execute().data
                or db.table("whatsapp_outbox").select("id").like("source", f"{source}:%").limit(1).execute().data):
            continue                                  # relayed already (items carry ":<code>")
        if not is_urgent(r["subject"]) and not in_hours():
            continue                                  # waits for the morning
        parts = pieces(_plain_text(r["gmail_id"]))
        if not parts:
            continue
        if is_group_brief(r["subject"]):
            # The morning summary for everyone: the whole thing to the staff group.
            group = os.environ.get("WA_ALERT_CHAT", "").strip() or to
            rows = [{"to_chat": group, "body": readable(p), "source": source} for p in parts]
        else:
            if crew is None:
                crew = people()
            day = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
            seen = {(s["to_chat"], s["body"]) for s in
                    (db.table("whatsapp_outbox").select("to_chat,body").gte("created_at", day).execute().data or [])}
            # The same message to the same person within a day is sent once.
            # The item's code rides in the source ("relay:<gmail id>:130"), not
            # the text, so a reply to the message still finds its item.
            rows = [{"to_chat": n, "body": readable(t),
                     "source": f"{source}:{code_in(t)}" if code_in(t) and not t.startswith("📋 Your") else source}
                    for n, t in plan(parts, crew, to) if (n, readable(t)) not in seen]
        if not rows:
            # Nothing new for anyone: mark the report relayed so it isn't read again.
            rows = [{"to_chat": to, "body": "", "source": source, "sent_at": datetime.now(timezone.utc).isoformat(),
                     "error": "nothing new"}]
            db.table("whatsapp_outbox").insert(rows).execute()
            continue
        db.table("whatsapp_outbox").insert(rows).execute()
        queued += len(rows)
        print(f"[relay] {len(rows)} message(s) from \"{r['subject'][:60]}\"", flush=True)
    return queued


def send_feedback(code: str, text: str, who: str = "Godson", about: str = "") -> None:
    """`about` is the notification they answered (its title), so the agent
    knows the item even when there's no code - e.g. a reply to a list."""
    user, pw = os.environ.get("GMAIL_EMAIL", ""), os.environ.get("GMAIL_APP_PASSWORD", "")
    if not (user and pw):
        raise RuntimeError("GMAIL_EMAIL and GMAIL_APP_PASSWORD must be set to send feedback")
    subject = f"{PREFIX} Feedback" + (f" #{code}" if code else "")
    body = (f"{text}\n\n"
            + (f"Item: #{code}\n" if code else
               "Item: (no code - see 'Answering')\n" if about else
               "Item: not a reply to one message - match it to this person's open items\n")
            + (f"Answering: {about}\n" if about else "")
            + f"From: {who}, on WhatsApp, {datetime.now(WAT):%a %d %b %H:%M} Lagos")
    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"], msg["From"], msg["To"] = subject, f"Special Piping Materials <{user}>", FEEDBACK_TO
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as s:
        s.login(user, pw)
        s.sendmail(user, [FEEDBACK_TO], msg.as_string())
