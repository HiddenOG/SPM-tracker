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
    for r in reports:
        if not is_report(r["subject"]):
            continue
        source = f"relay:{r['gmail_id']}"
        if db.table("whatsapp_outbox").select("id").eq("source", source).limit(1).execute().data:
            continue
        if not is_urgent(r["subject"]) and not in_hours():
            continue                                  # waits for the morning
        parts = pieces(_plain_text(r["gmail_id"]))
        if not parts:
            continue
        db.table("whatsapp_outbox").insert([{"to_chat": to, "body": p, "source": source} for p in parts]).execute()
        queued += len(parts)
        print(f"[relay] {len(parts)} message(s) from \"{r['subject'][:60]}\"", flush=True)
    return queued


def send_feedback(code: str, text: str, who: str = "Godson") -> None:
    user, pw = os.environ.get("GMAIL_EMAIL", ""), os.environ.get("GMAIL_APP_PASSWORD", "")
    if not (user and pw):
        raise RuntimeError("GMAIL_EMAIL and GMAIL_APP_PASSWORD must be set to send feedback")
    subject = f"{PREFIX} Feedback" + (f" #{code}" if code else "")
    body = (f"{text}\n\n" + (f"Item: #{code}\n" if code else "Item: (none given - a general note)\n")
            + f"From: {who}, on WhatsApp, {datetime.now(WAT):%a %d %b %H:%M} Lagos")
    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"], msg["From"], msg["To"] = subject, f"Special Piping Materials <{user}>", FEEDBACK_TO
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as s:
        s.login(user, pw)
        s.sendmail(user, [FEEDBACK_TO], msg.as_string())
