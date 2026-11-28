"""
inbox_briefing.py - the inbox agent's morning briefing, emailed to Godson.

The agent writes it (as JSON, through `inbox_cli.py apply` with a "briefing"
key); this module turns it into an email and sends it from the SPM Gmail with
the app password already in .env (GMAIL_EMAIL / GMAIL_APP_PASSWORD), to
INBOX_BRIEF_TO. One per Lagos day, kept in inbox_briefings.

The briefing's shape (what the agent writes):
  {"subject": "...", "summary": "3-4 plain sentences",
   "terms": "RFQ = ..., PO = ..." (optional),
   "sections": [{"title": "🔴 Urgent: waiting on SPM",
                 "items": [{"title", "who", "happened", "needed", "owner", "why", "thread_id"}]}]}
Sections the agent may use: urgent / normal / low waiting on SPM, waiting on others,
FYI (wins, losses, things shipped). Items in "waiting on others" and "FYI" can be
one line: just "title" and "happened".
"""
from __future__ import annotations

import html
import os
import smtplib
import sys
from datetime import datetime, timedelta, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

WAT = timezone(timedelta(hours=1))
BRIEF_FROM_HOUR = int(os.environ.get("INBOX_BRIEF_HOUR", "7"))


def today() -> str:
    return datetime.now(WAT).date().isoformat()


def thread_link(thread_id) -> str:
    """Gmail web link to a thread (our ids are decimal; Gmail's are hex)."""
    try:
        return f"https://mail.google.com/mail/u/0/#all/{format(int(str(thread_id)), 'x')}"
    except (TypeError, ValueError):
        return ""


def _e(s) -> str:
    return html.escape(str(s or "")).replace("\n", "<br>")


def render(b: dict) -> tuple[str, str]:
    """(html, plain text) of a briefing."""
    h = ['<div style="font-family:Arial,Helvetica,sans-serif;font-size:14px;line-height:1.5;color:#222;max-width:720px">',
         '<p style="color:#888;font-size:12px;margin:0 0 12px">SPM Inbox Agent · shadow mode · goes to Godson only</p>',
         '<h2 style="margin:0 0 6px;font-size:18px">Today in short</h2>',
         f'<p style="margin:0 0 10px">{_e(b.get("summary"))}</p>']
    t = ["SPM Inbox Agent · shadow mode · goes to Godson only", "", "TODAY IN SHORT", b.get("summary") or "", ""]
    if b.get("terms"):
        h.append(f'<p style="color:#666;font-size:12px;margin:0 0 16px"><i>Terms used: {_e(b["terms"])}</i></p>')
        t += [f"Terms used: {b['terms']}", ""]
    n = 0
    for sec in b.get("sections") or []:
        items = sec.get("items") or []
        if not items:
            continue
        h.append(f'<h3 style="margin:22px 0 8px;font-size:16px;border-bottom:1px solid #eee;padding-bottom:4px">{_e(sec.get("title"))}</h3>')
        t += [sec.get("title") or "", ""]
        for it in items:
            link = thread_link(it.get("thread_id")) if it.get("thread_id") else ""
            long = any(it.get(k) for k in ("who", "needed", "why"))
            if long:
                n += 1
                h.append(f'<p style="margin:14px 0 4px"><b>{n}. {_e(it.get("title"))}</b></p>')
                t.append(f"{n}. {it.get('title') or ''}")
                for label, key in (("Who", "who"), ("What happened", "happened"), ("What's needed now", "needed"),
                                   ("Why it matters", "why")):
                    if it.get(key):
                        extra = (f' <span style="color:#a33">→ {_e(it["owner"])}</span>'
                                 if key == "needed" and it.get("owner") else "")
                        h.append(f'<p style="margin:2px 0 2px 14px"><b>{label}:</b> {_e(it[key])}{extra}</p>')
                        t.append(f"   {label}: {it[key]}" + (f"  -> {it['owner']}" if key == "needed" and it.get("owner") else ""))
                if link:
                    h.append(f'<p style="margin:2px 0 0 14px"><a href="{link}">Open the email thread</a></p>')
                    t.append(f"   {link}")
                t.append("")
            else:
                h.append(f'<p style="margin:6px 0"><b>{_e(it.get("title"))}:</b> {_e(it.get("happened"))}'
                         + (f' <a href="{link}">Thread</a>' if link else "") + "</p>")
                t += [f"- {it.get('title') or ''}: {it.get('happened') or ''}" + (f" {link}" if link else ""), ""]
    h.append('<p style="color:#888;font-size:12px;margin-top:24px">Reply to any WhatsApp question by its #code to tell me what to do. '
             'This briefing is written from the agent\'s notes on every email it has read.</p></div>')
    return "\n".join(h), "\n".join(t)


def send(subject: str, html_body: str, text_body: str, to: str) -> None:
    user, pw = os.environ.get("GMAIL_EMAIL", ""), os.environ.get("GMAIL_APP_PASSWORD", "")
    if not (user and pw and to):
        raise RuntimeError("GMAIL_EMAIL, GMAIL_APP_PASSWORD and INBOX_BRIEF_TO must be set to email the briefing")
    msg = MIMEMultipart("alternative")
    msg["Subject"], msg["From"], msg["To"] = subject, f"Special Piping Materials <{user}>", to
    msg.attach(MIMEText(text_body, "plain", "utf-8"))
    msg.attach(MIMEText(html_body, "html", "utf-8"))
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as s:
        s.login(user, pw)
        s.sendmail(user, [to], msg.as_string())


def status(db) -> str:
    now = datetime.now(WAT)
    row = (db.table("inbox_briefings").select("sent_at,error").eq("day", today()).limit(1).execute().data or [None])[0]
    if row and row.get("sent_at"):
        return f"Today's briefing was already sent ({row['sent_at'][:16]}). Don't write another."
    if now.hour < BRIEF_FROM_HOUR:
        return f"Not yet - the briefing is written from {BRIEF_FROM_HOUR}:00 Lagos."
    return "DUE: write today's morning briefing in this run (step 7)."


def save_and_send(db, b: dict) -> str:
    """Store today's briefing and email it. Returns a short result line."""
    if (db.table("inbox_briefings").select("sent_at").eq("day", today()).not_.is_("sent_at", "null")
            .limit(1).execute().data):
        return "briefing NOT sent: today's was already sent"
    subject = b.get("subject") or f"SPM inbox briefing - {datetime.now(WAT):%a %d %b}"
    html_body, text_body = render(b)
    to = os.environ.get("INBOX_BRIEF_TO", "").strip()
    row = {"day": today(), "subject": subject, "content": b, "html": html_body, "sent_to": to}
    try:
        send(subject, html_body, text_body, to)
        row["sent_at"] = datetime.now(timezone.utc).isoformat()
        row["error"] = None
        result = f"briefing emailed to {to}"
    except Exception as exc:
        row["error"] = str(exc)[:300]
        result = f"briefing saved but NOT emailed: {exc}"
    db.table("inbox_briefings").upsert(row, on_conflict="day").execute()
    return result
