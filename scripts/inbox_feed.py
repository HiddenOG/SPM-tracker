"""
inbox_feed.py - save every email in specialpiping@gmail.com, in and out, into
inbox_messages as it arrives. No AI and no cost: it is the inbox agent's eyes.

How it keeps up
Every POLL_SECONDS it asks Gmail for everything after the newest email it has
already saved (less a day, for safety) and saves what it doesn't have yet.
Asking by date rather than following Gmail's change log means it can't fall
behind for good: a PC that slept for two days, or a server that was down, just
gets two days of mail on the next pass.

What it keeps of each email: who, to whom, when, the subject, the file names
of attachments, and the message's own words - quoted earlier messages are cut
off (mail_search._own_words), since each of those is saved in its own right.

    python scripts/inbox_feed.py                 # keep up, forever
    python scripts/inbox_feed.py --once          # one pass and stop
    python scripts/inbox_feed.py --backfill 30   # the last 30 days, then stop
"""
from __future__ import annotations

import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

from dotenv import load_dotenv
load_dotenv(os.path.join(ROOT, ".env"))

POLL_SECONDS = int(os.environ.get("INBOX_POLL_SECONDS", "120"))
FIRST_RUN_DAYS = int(os.environ.get("INBOX_FIRST_RUN_DAYS", "30"))
OVERLAP = timedelta(days=1)
BODY_CHARS = 20_000          # a message's own words, rarely anywhere near this
READ_BYTES = 200_000

_AUTOMATED = re.compile(r"no-?reply|do-?not-?reply|notification|mailer-daemon|postmaster|newsletter|"
                        r"bounce|alerts?@|info@.*\.(?:linkedin|facebook)|@.*\.(?:mailchimp|sendgrid)",
                        re.I)
_AUTOMATED_LABELS = {"CATEGORY_PROMOTIONS", "CATEGORY_SOCIAL", "CATEGORY_FORUMS", "SPAM"}


def is_automated(from_addr: str, labels: list) -> bool:
    return bool(_AUTOMATED.search(from_addr or "")) or bool(_AUTOMATED_LABELS & set(labels or []))


AGENT_SUBJECT = "[SPM Inbox Agent]"
AGENT_ADDRESS = "+agent@"


def is_agent_mail(subject: str, to: str, cc: str = "") -> bool:
    """The inbox agent's own mail - its reports, and Godson's feedback to it
    (sent to specialpiping+agent@gmail.com). Never business mail."""
    return (subject or "").strip().startswith(AGENT_SUBJECT) or AGENT_ADDRESS in f"{to} {cc}".lower()


def to_row(msg: dict) -> dict:
    """One Gmail API message (format=full) as an inbox_messages row."""
    import gmail_api as G
    import mail_search as M
    h = G._hit(msg, READ_BYTES)
    own, trimmed = M._own_words(h.pop("text") or "")
    labels = msg.get("labelIds") or []
    when = datetime.fromtimestamp(int(msg.get("internalDate", 0)) / 1000, tz=timezone.utc)
    payload_h = G._headers(msg.get("payload") or {})
    to_addrs, cc_addrs = G._addr_list(payload_h.get("to", ""), 20), G._addr_list(payload_h.get("cc", ""), 20)
    agent = is_agent_mail(h["subject"], to_addrs, cc_addrs)
    return {
        "gmail_id": h["id"],
        "thread_id": h["thread"],
        "sent_at": when.isoformat(),
        "direction": "out" if "SENT" in labels else "in",
        "from_addr": h["from"],
        "to_addrs": to_addrs,
        "cc_addrs": cc_addrs,
        "subject": h["subject"],
        "body": own[:BODY_CHARS],
        "history_trimmed": trimmed or len(own) > BODY_CHARS,
        "attachments": h["attachments"],
        "labels": labels,
        "automated": agent or ("SENT" not in labels and is_automated(h["from"], labels)),
    }


def _list_ids(query: str, trash: bool = False) -> list[str]:
    """Every message id matching a Gmail search, newest first (API hex ids).
    `trash` also searches Trash, which Gmail leaves out by default."""
    import gmail_api as G
    ids, token = [], None
    while True:
        params = {"q": query, "maxResults": 500}
        if trash:
            params["includeSpamTrash"] = "true"
        if token:
            params["pageToken"] = token
        r = G._get("messages", params)
        ids += [m["id"] for m in r.get("messages", [])]
        token = r.get("nextPageToken")
        if not token:
            return ids


def _have(db, dec_ids: list[str]) -> set:
    have = set()
    for i in range(0, len(dec_ids), 200):
        chunk = dec_ids[i:i + 200]
        rows = db.table("inbox_messages").select("gmail_id").in_("gmail_id", chunk).execute().data or []
        have |= {r["gmail_id"] for r in rows}
    return have


def newest_saved(db) -> datetime | None:
    rows = db.table("inbox_messages").select("sent_at").order("sent_at", desc=True).limit(1).execute().data
    if not rows:
        return None
    return datetime.fromisoformat(str(rows[0]["sent_at"]).replace("Z", "+00:00"))


def pull(since: datetime) -> int:
    """Save every message after `since` not yet saved. Returns how many."""
    import gmail_api as G
    from db import get_client
    db = get_client()
    hex_ids = _list_ids(f"after:{int(since.timestamp())}")
    # The inbox agent moves its own reports to Trash seconds after sending them
    # (so they don't show in the shared mailbox, from 7 Dec 2026); the relay
    # still needs them. Only its "[SPM Inbox Agent]" mail is taken from Trash.
    hex_ids += _list_ids(f'in:trash after:{int(since.timestamp())} subject:"{AGENT_SUBJECT}"', trash=True)
    dec = {G._dec(h): h for h in hex_ids}
    have = _have(db, list(dec))
    missing = [h for d, h in dec.items() if d not in have]
    saved = 0
    for i in range(0, len(missing), 40):
        msgs = G._fetch_many(missing[i:i + 40])
        rows = []
        for m in msgs.values():
            try:
                rows.append(to_row(m))
            except Exception as exc:
                print(f"  [warn] inbox_feed: message {m.get('id')} skipped: {exc}", flush=True)
        if rows:
            db.table("inbox_messages").upsert(rows, on_conflict="gmail_id").execute()
            saved += len(rows)
        if i + 40 < len(missing):
            # Gmail allows so much reading per minute; a backfill of hundreds
            # tripped it. Normal passes fetch a few emails and never get here.
            time.sleep(8)
    return saved


def once() -> int:
    from db import get_client
    last = newest_saved(get_client())
    since = (last - OVERLAP) if last else datetime.now(timezone.utc) - timedelta(days=FIRST_RUN_DAYS)
    n = pull(since)
    if n:
        print(f"📥 inbox: {n} new email(s) saved", flush=True)
    return n


def run_forever(on_new=None) -> None:
    """Keep up forever. `on_new(n)` is called after a pass that saved mail -
    the WhatsApp agent uses it to wake the inbox agent."""
    print(f"📥 Inbox feed started - checking Gmail every {POLL_SECONDS}s", flush=True)
    while True:
        try:
            n = once()
            if n and on_new:
                on_new(n)
        except Exception as exc:
            print(f"❌ inbox feed: {exc}", flush=True)
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    if "--backfill" in sys.argv:
        days = int(sys.argv[sys.argv.index("--backfill") + 1])
        print(f"📥 {pull(datetime.now(timezone.utc) - timedelta(days=days))} email(s) saved from the last {days} days")
    elif "--once" in sys.argv:
        once()
    else:
        run_forever()
