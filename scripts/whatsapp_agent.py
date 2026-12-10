"""
whatsapp_agent.py - SPM's assistant on WhatsApp.

It sits in the staff group (and takes private messages) on its own WhatsApp
number. It is for reminders and short answers ("where is PO X?", "what's
overdue?"), kept cheap: SPM Ask's loop (ask_agent.run) on Haiku, with its own
short instructions and only the order, stock, quote and email lookups. Gasket
pricing and attachments are sent back to SPM Ask on the platform.

    python scripts/whatsapp_agent.py            # run it (Railway: the whatsapp service)

Who it answers
- Only numbers saved in users.whatsapp_number (migrations/create_whatsapp.sql),
  each as their own SPM account - so a price only goes to a role that may see
  prices, exactly as on the website. Anyone else is ignored.
- In a group it speaks only when @mentioned or when someone replies to one of
  its messages; otherwise it would butt into every conversation.
- WA_GROUPS (optional, comma-separated group ids) limits it to those groups.
  The ids of every group it is in are printed when it connects.

Logging in
The number is linked once, like WhatsApp Web, and the login is kept in
WA_SESSION_DB - a local file by default, or a postgres:// connection string
(Supabase > Connect > Session pooler) so a redeploy does not log it out.
  - Locally: a QR code is printed in the terminal and saved as whatsapp_qr.png;
    scan it from WhatsApp > Linked devices on the agent's phone.
  - On a server: set WA_PAIR_PHONE to the agent's number and an 8-letter code
    is printed in the log instead; enter it from Linked devices > Link with
    phone number.

This uses an unofficial WhatsApp library (neonize, on whatsmeow). WhatsApp
does not allow that, so the number could be banned one day - which is why it
is the agent's own number and never SPM's main one. Everything WhatsApp-
specific is in this file, so it can be swapped for the official API without
touching the agent.
"""
from __future__ import annotations

import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

from dotenv import load_dotenv
load_dotenv(os.path.join(ROOT, ".env"))

def safe_pg_url(url: str) -> str:
    """A postgres:// string with its password percent-encoded. whatsmeow parses
    it as a URL, so a '#', '@', '/' or '?' in the password cut it short ('#'
    starts a fragment): 'invalid port ... after host' on Railway, 29 Nov 2026.
    Already-encoded passwords ('%23') are left as they are."""
    from urllib.parse import quote, unquote
    scheme, sep, rest = (url or "").partition("://")
    if not sep or "@" not in rest:
        return url
    userinfo, _, hostpart = rest.rpartition("@")       # the LAST @ ends the password
    user, colon, pw = userinfo.partition(":")
    if not colon:
        return url
    return f"{scheme}://{user}:{quote(unquote(pw), safe='')}@{hostpart}"


def redact(text: str) -> str:
    """Never print a password: postgres://user:SECRET@host -> postgres://user:***@host."""
    return re.sub(r"(postgres(?:ql)?://[^:/\s]+:)[^\s'\"]+?(@|\"|'|$)", r"\1***\2", str(text))


def not_linked(exc) -> bool:
    """A send failed because this agent isn't linked to WhatsApp (logged out,
    or still starting) - not a problem with the message itself."""
    s = str(exc).lower()
    # "unknown user server ''" came the moment WhatsApp unlinked it on 30 Nov.
    return ("device jid" in s or "not logged in" in s or "not connected" in s
            or "unknown user server ''" in s)


_raw_session = os.environ.get("WA_SESSION_DB", "").strip()
SESSION_DB = safe_pg_url(_raw_session) if _raw_session.startswith("postgres") else \
    (_raw_session or os.path.join(ROOT, "whatsapp_session.sqlite3").replace("\\", "/"))
CLIENT_ID = "spm-agent"
QR_FILE = os.path.join(ROOT, "whatsapp_qr.png")

# The same roles as SPM Ask on the website (web/app.py _ASK_ROLES).
ASK_ROLES = {"admin", "procurement", "accounts", "expeditor"}

# A question older than this when it arrives (the agent was offline) is left
# alone: the answer would land long after anyone was waiting for it.
MAX_AGE_SECS = 30 * 60
# A new number on an unofficial link gets unlinked by WhatsApp if it messages
# people in bursts (it happened twice on 30 Nov 2026). Queued messages go one
# at a time, this many seconds apart, and at most this many an hour to staff
# (the staff group and copy_all people aren't counted).
OUTBOX_GAP = int(os.environ.get("WA_OUTBOX_GAP", "45"))
OUTBOX_PER_HOUR = int(os.environ.get("WA_OUTBOX_PER_HOUR", "10"))
# How far back the chat goes with each question, so "and the one before?"
# works. Only messages to and from the agent are kept (see the migration).
HISTORY_HOURS = 12
# Answers are written one at a time per chat, a few chats at once.
WORKERS = 3
USER_CACHE_SECS = 300

# WhatsApp is for reminders and short answers, kept cheap: Haiku (about a
# twentieth of Sonnet's price), low effort, a few searches, and only the
# lookup tools. Pricing gaskets, RTJ charts and reading attachments stay on
# SPM Ask in the platform, where Sonnet does them properly - Haiku was tried
# there and mixed up gasket styles (see ask_agent.MODEL).
WA_MODEL = os.environ.get("WA_MODEL", "claude-haiku-5-5")
WA_EFFORT = os.environ.get("WA_EFFORT", "low")
WA_TOOL_NAMES = ("find_orders", "order_detail", "orders_stuck", "orders_overdue",
                 "search_quotes", "stock_on_hand", "search_email", "read_email",
                 "read_thread", "calculate")
WA_MAX_ROUNDS = 4
WA_MAX_TOKENS = 4000
# Fewer past messages go back than on the website: each one is paid for again
# with every question.
HISTORY_ROWS = 8

# The morning brief (whatsapp_brief.py) goes to WA_ALERT_CHAT - the staff
# group's id, as printed when the agent connects - at 8am Lagos time on
# weekdays. If the agent was down at 8 it still goes out on coming back, up to
# noon; after that the day is skipped rather than posting a stale "good
# morning". Each day's brief is logged under its own alert_key, so a restart
# never sends it twice.
ALERT_CHAT = os.environ.get("WA_ALERT_CHAT", "").strip()
BRIEF_HOUR = int(os.environ.get("WA_BRIEF_HOUR", "8"))
# The tracker-only brief (whatsapp_brief.py). Off when the inbox agent writes
# the group's morning brief instead (WA_TRACKER_BRIEF=0, from 30 Nov 2026).
TRACKER_BRIEF = os.environ.get("WA_TRACKER_BRIEF", "1") != "0"
BRIEF_LAST_HOUR = 12
# Typing this to the agent gets the brief at once - no AI, no cost.
BRIEF_WORDS = {"brief", "morning brief", "the brief", "today's brief", "todays brief"}

WA_SYSTEM = """You are the SPM agent on WhatsApp for Special Piping Materials (Nig.) Ltd in Warri, Nigeria - a supplier of gaskets, flanges, bolts and valves to oil and gas clients (Chevron, NLNG, Seplat, ExxonMobil, TotalEnergies), mostly sourced from Flexitallic in the UK. Staff message you in their WhatsApp group or privately.

You give short, quick answers from:
- The SPMprocure360 tracker (Chevron and NLNG orders only): find_orders, order_detail, orders_overdue (late orders or lines), orders_stuck (orders that haven't moved), search_quotes (SPM's quotes to clients), stock_on_hand.
- The company inbox (specialpiping@gmail.com): search_email with Gmail search syntax (from:, subject:, newer_than:30d, "exact phrase"), then read_email or read_thread on the one that matters. For other clients' orders, email is the only source.
- calculate for any sum - never do arithmetic in your head.

Not for WhatsApp: gasket prices or weights, price-list checks, pricing an enquiry, RTJ ring charts, and reading PDF or Excel attachments. For those say, in one line, to use SPM Ask on the platform - don't try.

How to answer:
- WhatsApp message length: one to five short lines. The first line is the answer.
- Plain words. No headings, no tables, no markdown links. *bold* only for a PO or SO number when it helps.
- Write PO numbers, SO numbers, dates and amounts exactly as the source has them. Name the PO, email subject or quote you mean so people can find it.
- Use as few searches as you can. If one or two don't settle it, say what you found and what's missing - never guess a date, an amount or a PO number.
- Read follow-ups against the chat so far ("that one", "and the NLNG ones?").
- Do not write anything before or between tool calls. Write only the final answer."""


# ---------------------------------------------------------------------------
# Plain helpers - no WhatsApp library needed, so they are tested on their own.
# ---------------------------------------------------------------------------

def normalize_number(raw) -> str:
    """Digits only, with the country code: '+234 801 234 5678' and
    '08012345678' both become '2348012345678'."""
    digits = re.sub(r"\D", "", str(raw or ""))
    if digits.startswith("00"):
        digits = digits[2:]
    if len(digits) == 11 and digits.startswith("0"):       # a Nigerian local number
        digits = "234" + digits[1:]
    return digits


def jid_user(jid) -> str:
    """The number (or hidden 'lid' id) part of a WhatsApp address string:
    '2348012345678:12@s.whatsapp.net' -> '2348012345678'."""
    return str(jid or "").split("@", 1)[0].split(":", 1)[0]


def is_addressed(is_group: bool, mentioned: list, quoted_participant: str, me: set) -> bool:
    """Was this message meant for the agent? Always in a private chat; in a
    group only when it @mentions the agent or replies to the agent."""
    if not is_group:
        return True
    if any(jid_user(m) in me for m in (mentioned or [])):
        return True
    return bool(quoted_participant) and jid_user(quoted_participant) in me


def strip_mentions(text: str, me: set) -> str:
    """Take the '@2348...' that tags the agent out of the question."""
    for user in me:
        if user:
            text = re.sub(rf"@{re.escape(user)}\b", "", text)
    return re.sub(r"[ \t]{2,}", " ", text).strip()


_CITE_RE = re.compile(r" ?\[(\d{1,2})\](?!\()")
_LINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")
_BOLD_RE = re.compile(r"\*\*(.+?)\*\*", re.S)
_HEAD_RE = re.compile(r"^#{1,6}\s*(.+?)\s*#*\s*$", re.M)
_RULE_RE = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$")


def to_whatsapp(md: str) -> str:
    """Ask writes for the website (Markdown). WhatsApp has its own, smaller set:
    *bold*, _italic_, no headings, no tables, no links in brackets."""
    text = md or ""
    text = _CITE_RE.sub("", text)                    # [1] source numbers: no source list here
    text = _LINK_RE.sub(r"\1 (\2)", text)
    text = _HEAD_RE.sub(lambda m: f"**{m.group(1).strip('* ')}**", text)
    text = _BOLD_RE.sub(lambda m: f"*{m.group(1).strip()}*", text)
    out = []
    for line in text.split("\n"):
        s = line.strip()
        if s.startswith("|") and s.endswith("|") and len(s) > 1:
            if _RULE_RE.match(s):
                continue                               # the |---|---| line under a header
            cells = [c.strip() for c in s.strip("|").split("|")]
            out.append(" · ".join(c for c in cells if c))
            continue
        if re.match(r"^\s*[-*]\s+", line):
            line = re.sub(r"^(\s*)[-*]\s+", r"\1• ", line)
        out.append(line)
    text = "\n".join(out)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


# "#A7 ...", "a7 ...", "#K12: remind them" - an inbox agent item's code.
INBOX_CODE = re.compile(r"^\s*#?([A-HJ-NP-Za-hj-np-z]\d{1,3})\b")
# The cloud agent's codes ("#114 3", "#114 handled by phone") - the # is required.
CLOUD_CODE = re.compile(r"^\s*#(\w{1,8})\b")


def is_item_list(body: str) -> bool:
    return str(body or "").lstrip().startswith("📋 Your open items")


def item_title(item: str) -> str:
    """The notification's title line: skips a '📋 Copy' label and the formal
    '*Priority: High*' line, so it's '*NLNG - PO 4200096143 (Train 2 shutdown)*'."""
    lines = [l.strip() for l in str(item or "").strip().splitlines() if l.strip()]
    while len(lines) > 1 and (lines[0].startswith("📋 Copy")
                              or re.match(r"[*_\s]*priority\s*[*_]*\s*:", lines[0], re.I)):
        lines = lines[1:]
    return lines[0] if lines else ""


def item_question(question: str, name: str, item: str, recent: list | None = None) -> str:
    """A staff member's message, with the notification they're answering
    (if any) - or else the notifications they got lately - as the model
    receives it. Every message from staff is passed to the inbox agent."""
    if not item:
        lately = "\n".join(f"- {t}" for t in (recent or [])) or "- (none in the last two days)"
        return (f"(Message from {name} in a private WhatsApp chat. Notifications the SPM inbox agent sent them "
                f"lately:\n{lately}\n"
                f"You are talking TO {name}: call them 'you', never by name. Their message is passed to the inbox "
                "agent, which updates its records - so if they report something done or handled, confirm and thank "
                "them in one or two plain lines, naming the item you think they mean; never say you can't update "
                "records. If it's a question, look it up and answer briefly. If it's a request for the agent (a "
                "report, a reminder, a change), say it's passed on. Never use item codes like #130. Never quote "
                f"prices or amounts from emails here.)\n\n{question}")
    return (f"(Message from {name} in a private WhatsApp chat. They are answering this notification the "
            f"SPM inbox agent sent them:\n---\n{item}\n---\n"
            f"You are talking TO {name}: call them 'you', never by name, and never offer to remind them. "
            "Their words are also passed to the inbox agent, which keeps the item up to date. Reply like a helpful "
            "colleague, in one to four short plain lines: if they say it's done or handled, confirm and thank them; "
            "if they ask something, look it up and answer; if they want something done, say it's passed on. If they "
            "answered a list without saying which item, ask which one. Never use item codes like #130. Never quote "
            f"prices or amounts from emails here.)\n\n{question}")


def outbox_order(rows: list) -> list:
    """Urgent ('Priority: High', or the older 🔴) messages first, then oldest first."""
    def urgent(body: str) -> bool:
        b = str(body or "").lstrip()
        return b.startswith("🔴") or bool(re.match(r"[*_\s]*priority\s*[*_]*\s*:\s*[*_]*\s*(high|urgent)\b", b, re.I))
    return sorted(rows, key=lambda r: (not urgent(r.get("body")), str(r.get("created_at") or "")))


def brief_key(day) -> str:
    return f"brief:{day.isoformat()}"


def brief_due(now: datetime, already_sent: bool) -> bool:
    """Should the morning brief go out now? `now` in Lagos time."""
    return (now.weekday() < 5 and BRIEF_HOUR <= now.hour < BRIEF_LAST_HOUR
            and not already_sent)


def wants_brief(question: str) -> bool:
    return re.sub(r"[^\w' ]", "", question.lower()).strip() in BRIEF_WORDS


def parse_chat(jid: str) -> tuple[str, str]:
    """'120363012345678901@g.us' -> ('120363012345678901', 'g.us')."""
    user, _, server = str(jid).strip().partition("@")
    return user, (server or "s.whatsapp.net")


def history_from_rows(rows: list, is_group: bool) -> list:
    """The logged chat, oldest first, as Ask's history. In a group each
    question says who asked it, since several people talk to the agent."""
    out = []
    for r in rows:
        body = str(r.get("body") or "").strip()
        if not body:
            continue
        if r.get("direction") == "out":
            out.append({"role": "assistant", "content": body})
        else:
            who = r.get("user_name") or ""
            out.append({"role": "user", "content": f"{who}: {body}" if (is_group and who) else body})
    return out


def whatsapp_question(question: str, is_group: bool, name: str) -> str:
    """The question as the model receives it, saying who sent it and where -
    in a group several people talk to the agent."""
    where = "the SPM staff WhatsApp group" if is_group else "a private WhatsApp chat"
    who = f" from {name}" if name else ""
    return f"(Message{who} in {where}.)\n\n{question}"


# ---------------------------------------------------------------------------
# The database: staff numbers and the message log.
# ---------------------------------------------------------------------------

_user_cache: dict = {}
_user_lock = threading.Lock()


def find_user(number: str) -> dict | None:
    """The SPM account with this WhatsApp number, shaped like the website's
    logged-in user (what ask_agent expects), or None."""
    if not number:
        return None
    with _user_lock:
        hit = _user_cache.get(number)
        if hit and time.time() - hit[0] < USER_CACHE_SECS:
            return hit[1]
    from db import get_client
    db = get_client()
    try:
        rows = (db.table("users").select("id,email,role,full_name,is_active,price_formula")
                .eq("whatsapp_number", number).limit(1).execute().data)
    except Exception:
        # price_formula may not exist yet (migrations/add_user_price_formula.sql).
        rows = (db.table("users").select("id,email,role,full_name,is_active")
                .eq("whatsapp_number", number).limit(1).execute().data)
    user = None
    if rows and rows[0].get("is_active"):
        r = rows[0]
        user = {"sub": str(r["id"]), "email": r["email"], "role": r["role"],
                "name": r.get("full_name") or r["email"],
                "price_formula": r.get("price_formula") or {}}
    with _user_lock:
        _user_cache[number] = (time.time(), user)
    return user


def log_message(row: dict) -> bool:
    """Save one message. False when WhatsApp's id is already there - the same
    message delivered twice (it happens after a reconnect)."""
    from db import get_client
    try:
        get_client().table("whatsapp_messages").insert(row).execute()
        return True
    except Exception as exc:
        text = str(exc)
        if "duplicate" in text or "23505" in text:
            return False
        print(f"  [warn] whatsapp log: {text[:200]}", flush=True)
        return True                     # a broken log must not stop the answer


def recent_history(chat_jid: str, is_group: bool) -> list:
    from db import get_client
    since = (datetime.now(timezone.utc) - timedelta(hours=HISTORY_HOURS)).isoformat()
    try:
        rows = (get_client().table("whatsapp_messages")
                .select("direction,user_name,body,created_at")
                .eq("chat_jid", chat_jid).eq("kind", "chat").gte("created_at", since)
                .order("created_at", desc=True).limit(HISTORY_ROWS).execute().data)
    except Exception as exc:
        print(f"  [warn] whatsapp history: {exc}", flush=True)
        return []
    return history_from_rows(list(reversed(rows or [])), is_group)


def alert_sent(key: str) -> bool:
    from db import get_client
    rows = (get_client().table("whatsapp_messages").select("id")
            .eq("alert_key", key).limit(1).execute().data)
    return bool(rows)


def answer(question: str, history: list, user: dict) -> str:
    """Run Ask and keep only the final words. Ask streams text, and a 'reset'
    means what it wrote so far was thinking aloud before a search."""
    import ask_agent
    setup = {"model": WA_MODEL, "effort": WA_EFFORT, "system": WA_SYSTEM,
             "tools": ask_agent.tools_named(WA_TOOL_NAMES),
             "max_rounds": WA_MAX_ROUNDS, "max_tokens": WA_MAX_TOKENS,
             # Haiku has no server-side fallback; Sonnet (WA_MODEL) would.
             "fallback": not WA_MODEL.startswith("claude-haiku")}
    text, error = "", ""
    # recall=False: the long-term notes are written by Ask on the website and
    # cost tokens on every question; WhatsApp answers don't need them.
    for ev in ask_agent.run(question, history, "both", user, recall=False, setup=setup):
        t = ev.get("t")
        if t == "text":
            text += ev.get("d", "")
        elif t == "reset":
            text = ""
        elif t == "error":
            error = ev.get("message") or "Something went wrong."
    reply = to_whatsapp(text)
    return reply or error or "Sorry, I couldn't find an answer to that."


# ---------------------------------------------------------------------------
# WhatsApp.
# ---------------------------------------------------------------------------

class Agent:
    def __init__(self):
        from neonize.client import NewClient
        self.client = NewClient(SESSION_DB, uuid=CLIENT_ID)
        self.me: set = set()
        self.groups = {g.strip() for g in os.environ.get("WA_GROUPS", "").split(",") if g.strip()}
        self.pool = ThreadPoolExecutor(max_workers=WORKERS, thread_name_prefix="wa-answer")
        self.chat_locks: dict = {}
        self.locks_lock = threading.Lock()
        self.paired_once = False
        self.scheduler_started = False
        self.last_out = 0.0
        self._wire()

    # -- events -------------------------------------------------------------
    def _wire(self):
        from neonize.events import ConnectedEv, LoggedOutEv, MessageEv, PairStatusEv

        @self.client.qr
        def on_qr(client, data: bytes):
            pair_phone = normalize_number(os.environ.get("WA_PAIR_PHONE", ""))
            if pair_phone:
                if not self.paired_once:
                    self.paired_once = True
                    threading.Thread(target=self._pair_code, args=(pair_phone,), daemon=True).start()
                return
            import segno
            qr = segno.make_qr(data)
            qr.terminal(compact=True)
            try:
                qr.save(QR_FILE, scale=8)
                print(f"[whatsapp] QR code also saved to {QR_FILE}", flush=True)
            except Exception:
                pass
            print("[whatsapp] Scan it from WhatsApp > Linked devices on the agent's phone.", flush=True)

        @self.client.event(PairStatusEv)
        def on_pair(client, ev):
            print(f"[whatsapp] linked to {ev.ID.User}", flush=True)

        @self.client.event(ConnectedEv)
        def on_connected(client, ev):
            self._learn_me()
            self._list_groups()
            if not self.scheduler_started:
                self.scheduler_started = True
                threading.Thread(target=self._schedule, name="wa-schedule", daemon=True).start()

        @self.client.event(LoggedOutEv)
        def on_logged_out(client, ev):
            print("[whatsapp] ⚠️  LOGGED OUT - the agent's phone unlinked it, or WhatsApp did. "
                  "It needs linking again.", flush=True)

        @self.client.event(MessageEv)
        def on_message(client, msg):
            try:
                self._on_message(msg)
            except Exception as exc:
                print(f"[whatsapp] ❌ message handler: {exc!r}", flush=True)

    def _pair_code(self, phone: str):
        try:
            code = self.client.PairPhone(phone, show_push_notification=True)
            print(f"[whatsapp] Pairing code for {phone}: {code}  "
                  "(WhatsApp > Linked devices > Link with phone number)", flush=True)
        except Exception as exc:
            print(f"[whatsapp] pairing code failed: {exc!r}", flush=True)

    def _learn_me(self):
        try:
            dev = self.client.get_me()
            self.me = {u for u in (dev.JID.User, dev.LID.User) if u}
            print(f"[whatsapp] ✅ connected as {dev.JID.User} ({dev.PushName or 'no name'})", flush=True)
        except Exception as exc:
            print(f"[whatsapp] couldn't read own number: {exc!r}", flush=True)

    def _list_groups(self):
        try:
            for g in self.client.get_joined_groups():
                jid = f"{g.JID.User}@{g.JID.Server}"
                print(f"[whatsapp]    group: {g.GroupName.Name!r}  id: {jid}", flush=True)
        except Exception as exc:
            print(f"[whatsapp] couldn't list groups: {exc!r}", flush=True)

    # -- one incoming message ----------------------------------------------
    def _on_message(self, msg):
        info = msg.Info
        src = info.MessageSource
        if src.IsFromMe:
            return
        m = msg.Message
        ext = m.extendedTextMessage
        text = m.conversation or ext.text
        if not text or not text.strip():
            return                                      # pictures, voice notes, stickers: not yet

        chat_jid = f"{src.Chat.User}@{src.Chat.Server}"
        is_group = bool(src.IsGroup)
        if is_group and self.groups and chat_jid not in self.groups:
            return
        if src.Chat.Server == "broadcast":
            return                                      # status updates

        ctx = ext.contextInfo
        if not is_addressed(is_group, list(ctx.mentionedJID), ctx.participant, self.me):
            return

        ts = int(info.Timestamp or 0)
        if ts > 10**12:
            ts //= 1000
        if ts and time.time() - ts > MAX_AGE_SECS:
            print(f"[whatsapp] skipping a question from {time.time() - ts:.0f}s ago", flush=True)
            return

        sender = src.Sender
        number = sender.User if sender.Server != "lid" else src.SenderAlt.User
        number = normalize_number(number)
        self.pool.submit(self._handle, msg, chat_jid, is_group, number, strip_mentions(text, self.me))

    def _lock_for(self, chat_jid: str) -> threading.Lock:
        with self.locks_lock:
            return self.chat_locks.setdefault(chat_jid, threading.Lock())

    def _handle(self, msg, chat_jid: str, is_group: bool, number: str, question: str):
        try:
            with self._lock_for(chat_jid):
                self._handle_locked(msg, chat_jid, is_group, number, question)
        except Exception as exc:
            print(f"[whatsapp] ❌ answering {number}: {exc!r}", flush=True)

    def _handle_locked(self, msg, chat_jid, is_group, number, question):
        # Someone in the agent's directory (staff who get notifications) -
        # checked first, since not all of them have an SPM account.
        if not is_group:
            import agent_relay
            if agent_relay.enabled():
                person = next((p for p in agent_relay.people() if p["whatsapp_number"] == number), None)
                if person:
                    self._staff_chat(msg, chat_jid, number, question, person)
                    return
        user = find_user(number)
        if user is None:
            print(f"[whatsapp] ignored {number or 'a hidden number'}: not on any SPM account", flush=True)
            if is_group:
                self._reply(msg, "I don't know this number yet. Ask an admin to add it to your SPM account.",
                            chat_jid, is_group, None)
            return
        if user["role"] not in ASK_ROLES:
            self._reply(msg, "Sorry, I can't answer questions for your account yet.", chat_jid, is_group, user)
            return
        if not is_group and self._inbox_instruction(msg, number, question, user):
            return

        fresh = log_message({"wa_message_id": msg.Info.ID, "chat_jid": chat_jid, "is_group": is_group,
                             "direction": "in", "sender_number": number, "user_id": user["sub"],
                             "user_name": user["name"], "body": question})
        if not fresh:
            return
        # Read the history after logging, then drop the question just logged:
        # it goes in as the new question, with the WhatsApp note.
        history = recent_history(chat_jid, is_group)
        if history and history[-1]["role"] == "user":
            history = history[:-1]

        print(f"[whatsapp] {user['name']}: {question[:120]}", flush=True)
        self._typing(msg, True)
        started = time.time()
        try:
            if wants_brief(question):
                import whatsapp_brief
                reply = whatsapp_brief.todays_brief()
            else:
                reply = answer(whatsapp_question(question, is_group, user["name"]), history, user)
        finally:
            self._typing(msg, False)
        print(f"[whatsapp]   answered in {time.time() - started:.0f}s", flush=True)
        self._reply(msg, reply, chat_jid, is_group, user)

    def _inbox_instruction(self, msg, number: str, text: str, user: dict) -> bool:
        """Godson answering the inbox agent: a reply to one of its messages, or
        a message starting with an item's #code. Handed to the inbox agent (and
        a run started at once) instead of going to Ask. False if it's neither."""
        import agent_relay
        import inbox_runner
        shadow = normalize_number(os.environ.get("INBOX_SHADOW_TO", ""))
        if not shadow or number != shadow:
            return False
        if agent_relay.enabled():
            return False                     # handled before this, in _handle_locked
        if not inbox_runner.enabled():
            return False
        from db import get_client
        db = get_client()
        todo_id, code = None, ""
        quoted = msg.Message.extendedTextMessage.contextInfo.stanzaID
        try:
            if quoted:
                row = (db.table("whatsapp_outbox").select("todo_id,source").eq("wa_message_id", quoted)
                       .limit(1).execute().data or [None])[0]
                if not row or row.get("source") != "inbox-agent":
                    return False
                todo_id = row.get("todo_id")
            else:
                m = INBOX_CODE.match(text)
                if not m:
                    return False
                found = (db.table("inbox_todos").select("id").eq("code", m.group(1).upper())
                         .limit(1).execute().data or [])
                if not found:
                    return False
                todo_id, code = found[0]["id"], m.group(1).upper()
            if todo_id and not code:
                code = ((db.table("inbox_todos").select("code").eq("id", todo_id).limit(1)
                         .execute().data or [{}])[0].get("code") or "")
            db.table("inbox_instructions").insert({"todo_id": todo_id, "code": code or None, "text": text,
                                                   "from_number": number}).execute()
        except Exception as exc:
            print(f"[whatsapp] ❌ inbox instruction: {exc!r}", flush=True)
            return False
        print(f"[whatsapp] inbox instruction from {user['name']}{' on #' + code if code else ''}: {text[:80]}", flush=True)
        self._reply(msg, f"Got it{' - on #' + code if code else ''}. Give me a minute.", f"{number}@s.whatsapp.net",
                    False, user)
        inbox_runner.request("Godson answered", urgent=True)
        return True

    def _staff_chat(self, msg, chat_jid: str, number: str, question: str, person: dict):
        """A private message from someone who gets notifications. Every one is
        emailed to the inbox agent (except 'brief'), and the AI answers with
        the notification it replies to in mind - or, for a new message, the
        notifications they got lately, so 'done, I replied to Jacliz' lands."""
        import agent_relay
        user = find_user(number) or {"sub": None, "email": "", "role": "staff", "name": person["name"],
                                     "price_formula": {}}
        fresh = log_message({"wa_message_id": msg.Info.ID, "chat_jid": chat_jid, "is_group": False,
                             "direction": "in", "sender_number": number, "user_id": user["sub"],
                             "user_name": person["name"], "body": question})
        if not fresh:
            return
        code, item = self._item_for(msg, question)
        recent = [] if item else self._recent_items(number)
        passed = None
        if not wants_brief(question):
            # Everything staff write goes to the inbox agent - people type "done,
            # I replied to Jacliz" as a new message far more than they swipe-reply.
            try:
                # The whole notification they answered, so the agent can match it
                # by its reference numbers (its rules expect the quoted message).
                about = item.strip() if item else ""
                agent_relay.send_feedback(code, question, person["name"], about=about)
                passed = True
                print(f"[whatsapp] {person['name']} on {('#' + code) if code else (about[:40] or 'a new message')} -> inbox agent: "
                      f"{question[:80]}", flush=True)
            except Exception as exc:
                passed = False
                print(f"[whatsapp] ❌ feedback email: {exc!r}", flush=True)
        history = recent_history(chat_jid, False)
        if history and history[-1]["role"] == "user":
            history = history[:-1]
        print(f"[whatsapp] {person['name']}: {question[:120]}", flush=True)
        self._typing(msg, True)
        started = time.time()
        try:
            if wants_brief(question) and not item:
                import whatsapp_brief
                reply = whatsapp_brief.todays_brief()
            else:
                reply = answer(item_question(question, person["name"], item, recent), history, user)
        finally:
            self._typing(msg, False)
        if passed is False:
            reply += "\n\n(I couldn't pass this on just now - please tell Godson.)"
        print(f"[whatsapp]   answered in {time.time() - started:.0f}s", flush=True)
        self._reply(msg, reply, chat_jid, False, user)

    def _recent_items(self, number: str) -> list:
        """First lines of the notifications this person got in the last two days."""
        from db import get_client
        since = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
        try:
            rows = (get_client().table("whatsapp_outbox").select("body").eq("to_chat", number)
                    .like("source", "relay:%").gte("sent_at", since).order("sent_at", desc=True)
                    .limit(15).execute().data or [])
        except Exception:
            return []
        out = []
        for r in rows:
            body = (r.get("body") or "").strip()
            if is_item_list(body) or re.match(r"(good\s+)?(morning|afternoon|evening)\b", body, re.I):
                out.extend(l.strip() for l in body.splitlines()[1:] if l.strip() and not l.startswith("Reply "))
            elif body:
                out.append(item_title(body))
        return out[:40]

    def _item_for(self, msg, question: str) -> tuple[str, str]:
        """(code, item text) for the notification this message replies to.
        The code is kept in the message's source ('relay:<gmail id>:130'),
        never shown. ('', '') when it isn't a reply to a notification."""
        import agent_relay
        from db import get_client
        quoted = msg.Message.extendedTextMessage.contextInfo.stanzaID
        if not quoted:
            return "", ""
        try:
            row = (get_client().table("whatsapp_outbox").select("body,source").eq("wa_message_id", quoted)
                   .limit(1).execute().data or [None])[0]
        except Exception as exc:
            print(f"[whatsapp] couldn't find the item: {exc!r}", flush=True)
            return "", ""
        source = str((row or {}).get("source") or "")
        if not source.startswith("relay:"):
            return "", ""
        body = row.get("body") or ""
        parts = source.split(":")
        code = parts[2] if len(parts) > 2 else ("" if is_item_list(body) else agent_relay.code_in(body))
        return code, body

    def _cloud_feedback(self, msg, number: str, text: str, user: dict) -> bool:
        """Godson answering the cloud agent: a reply to a relayed report
        message, or a message starting with '#code'. Emailed to the agent's
        feedback address; it reads it at its next check."""
        import agent_relay
        from db import get_client
        code, quoted = "", msg.Message.extendedTextMessage.contextInfo.stanzaID
        if quoted:
            row = (get_client().table("whatsapp_outbox").select("body,source").eq("wa_message_id", quoted)
                   .limit(1).execute().data or [None])[0]
            if not row or not str(row.get("source") or "").startswith("relay:"):
                return False
            typed = CLOUD_CODE.match(text)          # a list message holds many codes: the typed one wins
            code = typed.group(1) if typed else agent_relay.code_in(row["body"])
        else:
            m = CLOUD_CODE.match(text)
            if not m:
                return False
            code = m.group(1)
        try:
            agent_relay.send_feedback(code, text, user["name"])
        except Exception as exc:
            print(f"[whatsapp] ❌ feedback email: {exc!r}", flush=True)
            self._reply(msg, "Sorry - I couldn't pass that on to the agent (email failed). Try again in a bit.",
                        f"{number}@s.whatsapp.net", False, user)
            return True
        print(f"[whatsapp] feedback to the cloud agent{' on #' + code if code else ''}: {text[:80]}", flush=True)
        self._reply(msg, f"Got it{' - #' + code if code else ''}. Passed to the agent; it acts on it at its next "
                         f"check (within the hour).", f"{number}@s.whatsapp.net", False, user)
        return True

    def _reply(self, msg, text: str, chat_jid: str, is_group: bool, user):
        resp = self.client.reply_message(text, msg)
        log_message({"wa_message_id": getattr(resp, "ID", None) or None, "chat_jid": chat_jid,
                     "is_group": is_group, "direction": "out",
                     "user_id": (user or {}).get("sub"), "user_name": "SPM agent", "body": text})

    def _typing(self, msg, on: bool):
        from neonize.utils.enum import ChatPresence, ChatPresenceMedia
        try:
            self.client.send_chat_presence(
                msg.Info.MessageSource.Chat,
                ChatPresence.CHAT_PRESENCE_COMPOSING if on else ChatPresence.CHAT_PRESENCE_PAUSED,
                ChatPresenceMedia.CHAT_PRESENCE_MEDIA_TEXT)
        except Exception:
            pass

    # -- things it does on its own -----------------------------------------
    def _schedule(self):
        if ALERT_CHAT:
            print(f"[whatsapp] morning brief: weekdays {BRIEF_HOUR}:00 to {ALERT_CHAT}", flush=True)
        else:
            print("[whatsapp] WA_ALERT_CHAT is not set - no morning brief. Set it to the "
                  "staff group's id (listed above).", flush=True)
        import agent_relay
        import inbox_runner
        # Tracker order reminders are switched off (2026-12-10): the web agent
        # sends order reminders itself after checking Gmail. order_reminders.py
        # stays as a list of what the tracker thinks is late, for the agent.
        while True:
            jobs = ((self._maybe_brief,) if ALERT_CHAT and TRACKER_BRIEF else ())
            if agent_relay.enabled():
                jobs += (agent_relay.relay_pending,)     # queue first, so it goes out this pass
            jobs += (self._send_outbox,)
            if inbox_runner.enabled():
                jobs += (inbox_runner.hourly,)
            for job in jobs:
                try:
                    job()
                except Exception as exc:
                    print(f"[whatsapp] ❌ scheduler ({job.__name__}): {exc!r}", flush=True)
            time.sleep(30)

    def _send_outbox(self):
        """Send what other parts of the system asked to send (whatsapp_outbox):
        ONE message per call, OUTBOX_GAP seconds apart, urgent first, and at
        most OUTBOX_PER_HOUR an hour to staff - bursts get the number unlinked."""
        import agent_relay
        from db import get_client
        from neonize.utils.jid import build_jid
        if time.time() - self.last_out < OUTBOX_GAP:
            return
        db = get_client()
        try:
            rows = (db.table("whatsapp_outbox").select("*").is_("sent_at", "null").is_("error", "null")
                    .order("created_at").limit(50).execute().data or [])
        except Exception:
            return                                   # table not created yet
        if not rows:
            return
        free = {p["whatsapp_number"] for p in agent_relay.people() if p.get("copy_all")}
        hour_ago = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        recent = (db.table("whatsapp_outbox").select("to_chat").gte("sent_at", hour_ago).neq("body", "")
                  .execute().data or [])
        to_staff = sum(1 for x in recent if not x["to_chat"].endswith("@g.us") and x["to_chat"] not in free)
        for r in outbox_order(rows):
            counted = not r["to_chat"].endswith("@g.us") and r["to_chat"] not in free
            if counted and to_staff >= OUTBOX_PER_HOUR:
                continue                             # waits for the next hour
            self.last_out = time.time()
            user, server = parse_chat(r["to_chat"] if "@" in r["to_chat"] else normalize_number(r["to_chat"]))
            try:
                resp = self.client.send_message(build_jid(user, server), r["body"])
                # WhatsApp's id is kept: a reply to this message finds its item by it.
                db.table("whatsapp_outbox").update({"sent_at": datetime.now(timezone.utc).isoformat(),
                                                    "wa_message_id": getattr(resp, "ID", None) or None}) \
                    .eq("id", r["id"]).execute()
                log_message({"wa_message_id": getattr(resp, "ID", None) or None,
                             "chat_jid": f"{user}@{server}", "is_group": server == "g.us",
                             "direction": "out", "kind": "alert", "user_name": "SPM agent",
                             "body": r["body"]})
                print(f"[whatsapp] outbox: sent to {user} ({r.get('source') or '?'})", flush=True)
            except Exception as exc:
                if not_linked(exc):
                    # Logged out (or mid-restart): keep the message for after linking again.
                    print("[whatsapp] ⚠️  outbox waiting - not linked to WhatsApp right now", flush=True)
                    return
                db.table("whatsapp_outbox").update({"error": str(exc)[:300]}).eq("id", r["id"]).execute()
                print(f"[whatsapp] ❌ outbox: {exc!r}", flush=True)
            return                                   # one per call

    def _maybe_brief(self):
        import whatsapp_brief
        now = datetime.now(whatsapp_brief.WAT)
        key = brief_key(now.date())
        if not brief_due(now, alert_sent(key)):
            return
        text = whatsapp_brief.todays_brief(now.date())
        self.send_alert(text, key)
        print(f"[whatsapp] morning brief sent ({key})", flush=True)

    def send_alert(self, text: str, key: str, chat: str = ""):
        """Post something unprompted, once: it is logged under `key`, and a key
        already logged is never sent again."""
        from neonize.utils.jid import build_jid
        chat = chat or ALERT_CHAT
        user, server = parse_chat(chat)
        resp = self.client.send_message(build_jid(user, server), text)
        log_message({"wa_message_id": getattr(resp, "ID", None) or None, "chat_jid": chat,
                     "is_group": server == "g.us", "direction": "out", "kind": "alert",
                     "alert_key": key, "user_name": "SPM agent", "body": text})

    def run(self):
        where = "Postgres" if SESSION_DB.startswith("postgres") else SESSION_DB
        print(f"[whatsapp] starting - login kept in {where}", flush=True)
        self.client.connect()


def run_forever():
    """Connect, and connect again if it ever drops out."""
    while True:
        try:
            Agent().run()
            print("[whatsapp] connection ended; reconnecting in 30s", flush=True)
        except KeyboardInterrupt:
            break
        except Exception as exc:
            print(f"[whatsapp] ❌ crashed: {redact(repr(exc))}; restarting in 30s", flush=True)
        time.sleep(30)


if __name__ == "__main__":
    # On one PC (shadow mode) the inbox feed runs here too, so there is one
    # program to keep open. On a server it belongs in the worker instead.
    if os.environ.get("INBOX_FEED") == "1":
        import inbox_feed
        import inbox_runner
        threading.Thread(target=inbox_feed.run_forever, name="inbox-feed", daemon=True,
                         kwargs={"on_new": lambda n: inbox_runner.request(f"{n} new email(s)")}).start()
    run_forever()
