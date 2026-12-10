"""
order_reminders.py - the WhatsApp agent chases order steps that have stalled.

Rules agreed with Godson (9 Dec 2026). A step is "late" 24 hours after the
step before it was stamped; the tracker's own email readers stamp every step,
so a reminder stops by itself the day the email that completes the step
arrives. No AI, no cost: plain reads of the orders.

    step                     late when
    not ordered              PO forwarded to the warehouse 24h ago (Chevron) or
                             PO came in 24h ago (NLNG), no SPM PO sent
    no sales order           SPM PO sent 24h ago, no SO acknowledgement
    SO not forwarded         SO received 24h ago, not sent to the warehouse
    production late          promised dispatch date passed, not packed
    no dispatch instructions packed 24h ago, no instructions to the forwarder
    collection not confirmed instructions sent 24h ago, not confirmed
    not collected            collection confirmed 24h ago, not shipped
    not arrived              shipped 5 weeks ago, not arrived

Due dates (agreed 10 Dec 2026), listed first:
    client's due date        heads-up 14, 7 and 3 days before; every day once
                             reached, until delivered
    Flexitallic's date       heads-up 7 and 2 days before while not packed;
                             every day once passed ("production late" above)
    Flexitallic after client Flexitallic's SO dispatches after the client's due
                             date - shown once, the morning after the SO arrives

Who gets them: Godson and Felix get every one (WA_ORDERS_ALL); Onome also
gets the Chevron ones (WA_ORDERS_CHEVRON). Nobody else. The web inbox agent
covers every other client's POs from email.

Not chased: cancelled or delivered orders; "not ordered" when the warehouse
said everything is in stock; the ordering steps of non-gasket Chevron orders
(the tracker can't see POs to suppliers other than Flexitallic/AIV - the web
agent covers those); any step that became late before the go-live date
(WA_ORDERS_FROM) - the old backlog is one cleanup list instead.

Each person gets ONE message a weekday morning, with how many days each
step has waited.

    python scripts/order_reminders.py             # what each person would get today
    python scripts/order_reminders.py --backlog   # the old orders, as one list
"""
from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

WAT = timezone(timedelta(hours=1))
DAY = timedelta(hours=24)


def _env(name, default):
    return os.environ.get(name, "").strip() or default


def _names(v: str) -> list[str]:
    return [n.strip() for n in v.split(",") if n.strip()]


GO_LIVE = _env("WA_ORDERS_FROM", "2026-12-09")
SEND_HOUR = int(_env("WA_ORDERS_HOUR", "9"))
SHIPPING_DAYS = int(_env("WA_SHIPPING_DAYS", "35"))
GET_ALL = _names(_env("WA_ORDERS_ALL", "Godson,Felix"))
GET_CHEVRON = _names(_env("WA_ORDERS_CHEVRON", "Onome"))
CLOSED = {"cancelled", "delivered", "closed"}
# The tracker only sees SPM POs to Flexitallic (and AIV) - supplier_po_parser.
# A Chevron valve or consumable bought elsewhere would look "not ordered"
# forever, so the ordering steps of non-gasket Chevron orders are off until
# those POs are read too. Logistics steps cover every order.
NON_GASKET = _env("WA_ORDERS_NON_GASKET", "0") == "1"

# (key, heading, stamp it waits after, stamp that ends it, ordering step?, wait)
STEPS = [
    ("not_ordered", "Not ordered yet - no SPM PO sent",
     "notification_received_at", "spm_po_sent_at", True, DAY),
    ("no_so", "No sales order from Flexitallic yet",
     "spm_po_sent_at", "so_received_at", True, DAY),
    ("so_not_forwarded", "Sales order not forwarded to the warehouse",
     "so_received_at", "so_sent_to_warehouse_at", True, DAY),
    ("production_late", "Past Flexitallic's promised date - not packed yet",
     "promised_date", "flex_dispatch_ready_at", True, DAY),
    ("no_instructions", "Packed and ready - no dispatch instructions sent",
     "flex_dispatch_ready_at", "dispatch_instructions_sent_at", False, DAY),
    ("not_confirmed", "Dispatch instructions sent - collection not confirmed",
     "dispatch_instructions_sent_at", "ready_for_dispatch_at", False, DAY),
    ("not_collected", "Collection confirmed - not shipped yet",
     "ready_for_dispatch_at", "dispatched_at", False, DAY),
    ("not_arrived", f"Shipped over {SHIPPING_DAYS} days ago - not arrived",
     "dispatched_at", "delivery_requested_at", False, timedelta(days=SHIPPING_DAYS)),
]
# For Chevron the ordering clock starts when SPM forwards the PO to the
# warehouse, not when the PO arrives (agreed with the web agent, 9 Dec).
_CHEVRON_START = {"not_ordered": "sent_to_warehouse_at"}
# Any later stamp also means the step is past: an order that was dispatched
# was ordered, even if the PO email was never read.
_ORDER = ["notification_received_at", "spm_po_sent_at", "so_received_at", "so_sent_to_warehouse_at",
          "flex_dispatch_ready_at", "dispatch_instructions_sent_at", "ready_for_dispatch_at",
          "dispatched_at", "delivery_requested_at", "delivered_at"]


@dataclass
class Late:
    step: str
    heading: str
    client: str        # Chevron | NLNG
    po: str
    since: datetime    # when it became late
    days: int          # whole days late (1 on the first day); days left for heads-ups
    what: str = ""     # gasket / valve / ... (Chevron)
    note: str = ""     # the line's own words, for the due-date items


def _ts(v):
    if not v:
        return None
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    s = str(v).replace("Z", "+00:00")
    try:
        d = datetime.fromisoformat(s)
    except ValueError:
        return None
    if len(s) == 10:                       # a plain date: the end of that day, Lagos
        return d.replace(tzinfo=WAT) + DAY
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def fully_in_stock(order: dict) -> bool:
    raw = order.get("stock_check_raw")
    if not raw:
        return False
    try:
        j = raw if isinstance(raw, dict) else json.loads(raw)
    except (TypeError, ValueError):
        return False
    return isinstance(j, dict) and j.get("overall_availability") == "fully_in_stock"


# Steps only a Flexitallic order has: its SO acknowledgement, forwarding that
# SO, and its promised date. An order to another supplier ("SPM-0061514659-OFL",
# supplier_po_parser.process_other_supplier_po) never gets these.
_FLEX_ONLY = {"no_so", "so_not_forwarded", "production_late"}


def _flexitallic(order: dict) -> bool:
    ref = str(order.get("spm_po_number") or "")
    return not ref or ref.upper().startswith("S.P.M")


def _past(order: dict, stamp: str) -> bool:
    """The step ending at `stamp` is done: it, or any later step, is stamped."""
    return any(_ts(order.get(s)) for s in _ORDER[_ORDER.index(stamp):])


def late_steps(order: dict, client: str, now: datetime) -> list[Late]:
    """Every step of this order that is late right now (usually one)."""
    if (order.get("overall_status") or "") in CLOSED or _ts(order.get("cancelled_at")) \
            or _ts(order.get("delivered_at")):
        return []
    po = str(order.get("buyer_po_number") or order.get("po_number") or "?")
    out = []
    for key, heading, start, end, ordering, wait in STEPS:
        if client == "Chevron":
            start = _CHEVRON_START.get(key, start)
        began = _ts(order.get(start))
        if not began or _past(order, end):
            continue
        if key == "not_ordered" and fully_in_stock(order):
            continue
        if ordering and client == "Chevron" and order.get("product_line") != "gasket" and not NON_GASKET:
            continue
        if key in _FLEX_ONLY and not _flexitallic(order):
            continue
        if key == "production_late":
            if not _ts(order.get("so_received_at")):
                continue                       # a promised date only counts once the SO is in
            due = began                        # end of the promised day
        else:
            due = began + wait
        if now < due:
            continue
        out.append(Late(key, heading, client, po, due, int((now - due) / DAY) + 1,
                        order.get("product_line") or ""))
    return out


# -- due dates (agreed 10 Dec 2026) -------------------------------------------
# The client's due date (required_delivery_date on the client's PO) and
# Flexitallic's promised dispatch date (promised_date, from its SO).
CLIENT_HEADS_UP = (14, 7, 3)       # days before the client's due date
FLEX_HEADS_UP = (7, 2)             # days before Flexitallic's dispatch date
DATE_SECTIONS = [
    ("due_passed", "Client's due date reached - not delivered"),
    ("flex_after_client", "Flexitallic will dispatch after the client's due date"),
    ("due_soon", "Client's due date coming up"),
    ("flex_soon", "Flexitallic dispatch date coming up - not packed yet"),
]
_STAGE = [("delivery_requested_at", "at the warehouse"), ("dispatched_at", "shipped"),
          ("ready_for_dispatch_at", "collection arranged"),
          ("dispatch_instructions_sent_at", "packed, dispatch instructions sent"),
          ("flex_dispatch_ready_at", "packed at the supplier"), ("so_received_at", "SO received, in production"),
          ("spm_po_sent_at", "ordered, no SO yet")]


def _date(v) -> date | None:
    try:
        return date.fromisoformat(str(v)[:10]) if v else None
    except ValueError:
        return None


def _d(d: date) -> str:
    return f"{d.day} {d:%b}"


def stage(order: dict) -> str:
    """Where the order is, in a few words."""
    for col, words in _STAGE:
        if _ts(order.get(col)):
            if col == "spm_po_sent_at" and not _flexitallic(order):
                # "SPM-0061492610-DANLOC": no Flexitallic SO will ever come
                return f"ordered from {str(order['spm_po_number']).rsplit('-', 1)[-1]}"
            return words
    return "not ordered yet"


def date_items(order: dict, client: str, now: datetime) -> list[Late]:
    """The due-date items for one order: client's date near or passed,
    Flexitallic's date near, and Flexitallic dispatching after the client's date."""
    if (order.get("overall_status") or "") in CLOSED or _ts(order.get("cancelled_at")) \
            or _ts(order.get("delivered_at")):
        return []
    po = str(order.get("buyer_po_number") or order.get("po_number") or "?")
    what = order.get("product_line") or ""
    today = now.astimezone(WAT).date()
    heads = dict(DATE_SECTIONS)
    out = []
    req = _date(order.get("required_delivery_date"))
    if req:
        left = (req - today).days
        if left <= 0:
            day_start = datetime(req.year, req.month, req.day, tzinfo=WAT)
            note = "due today" if left == 0 else f"due {_d(req)}, {_days(-left)} late"
            out.append(Late("due_passed", heads["due_passed"], client, po, day_start, -left, what,
                            f"{note} - {stage(order)}"))
        elif left in CLIENT_HEADS_UP:
            out.append(Late("due_soon", heads["due_soon"], client, po, now, left, what,
                            f"due {_d(req)} ({_days(left)}) - {stage(order)}"))
    prom = _date(order.get("promised_date"))
    so_in = _ts(order.get("so_received_at"))
    if prom and so_in and _flexitallic(order) and not _past(order, "flex_dispatch_ready_at"):
        so = order.get("so_number") or "SO"
        left = (prom - today).days
        if left in FLEX_HEADS_UP:
            out.append(Late("flex_soon", heads["flex_soon"], client, po, now, left, what,
                            f"{so} - dispatch {_d(prom)} ({_days(left)})"))
        if req and prom > req:
            out.append(Late("flex_after_client", heads["flex_after_client"], client, po, so_in, 0, what,
                            f"{so} - client needs it {_d(req)}, Flexitallic dispatch {_d(prom)}"))
    return out


def last_run(now: datetime) -> datetime:
    """When the previous weekday's message went out: the 'Flexitallic after the
    client's date' warning is shown once, for SOs that arrived since then."""
    d = now.astimezone(WAT).date() - timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return datetime(d.year, d.month, d.day, SEND_HOUR, tzinfo=WAT)


def find_late(chevron: list, nlng: list, now: datetime, since: datetime | None) -> list[Late]:
    """Late steps and due-date items across all orders. With `since`, only
    those that became due after it (new); with since=None, everything."""
    out = []
    for client, rows in (("Chevron", chevron), ("NLNG", nlng)):
        for o in rows:
            items = late_steps(o, client, now) + date_items(o, client, now)
            out += [x for x in items if since is None or x.since >= since]
    return out


def go_live() -> datetime:
    return datetime.fromisoformat(GO_LIVE).replace(tzinfo=WAT)


# -- the words ---------------------------------------------------------------

def _days(n: int) -> str:
    return "1 day" if n == 1 else f"{n} days"


def _line(x: Late) -> str:
    what = f" ({x.what})" if x.what and x.client == "Chevron" else ""
    return f"{x.client} PO {x.po}{what} - {x.note or 'late ' + _days(x.days)}"


def _by_step(late: list[Late]) -> list[str]:
    """Sections in order of importance: due dates first, then the steps."""
    parts = []
    for key, heading in DATE_SECTIONS + [(s[0], s[1]) for s in STEPS]:
        group = [x for x in late if x.step == key]
        # most urgent first: the most days late, or the fewest days left
        group.sort(key=lambda x: x.days if key in ("due_soon", "flex_soon") else -x.days)
        if group:
            parts.append(f"*{heading}*\n\n" + "\n\n".join(_line(x) for x in group))
    return parts


def compose(name: str, late: list[Late], today: date) -> str:
    """One person's morning message."""
    first = name.split()[0]
    return "\n\n".join([f"*Order reminders - {today:%a} {today.day} {today:%b}*",
                        f"Good morning {first}. From the tracker today:",
                        *_by_step(late),
                        "Each one drops off by itself once the email for that step is in the tracker."])


def messages(late: list[Late], today: date) -> dict[str, str]:
    """{person name: message} - one message per person who has something."""
    out = {}
    for name in GET_ALL:
        if late:
            out[name] = compose(name, late, today)
    chevron = [x for x in late if x.client == "Chevron"]
    for name in GET_CHEVRON:
        if chevron and name not in out:
            out[name] = compose(name, chevron, today)
    return out


def backlog_list(late: list[Late]) -> str:
    """The old orders, grouped by step, for one cleanup pass."""
    return "\n\n".join([f"*Old orders the tracker shows as stuck* ({len(late)})",
                        "These stalled before the reminders started. Please mark each one done, "
                        "cancelled or still open, so the tracker is right:",
                        *_by_step(late)])


# -- reading the database / queueing -------------------------------------------

def _all(table: str) -> list:
    from db import get_client
    db, out, start = get_client(), [], 0
    while True:
        rows = db.table(table).select("*").range(start, start + 999).execute().data or []
        out += rows
        if len(rows) < 1000:
            return out
        start += 1000


def enabled() -> bool:
    return os.environ.get("WA_ORDER_REMINDERS", "0").strip() == "1"


def due_today(now: datetime | None = None) -> dict[str, str]:
    now = now or datetime.now(timezone.utc)
    late = find_late(_all("orders"), _all("nlng_orders"), now, go_live())
    # The "Flexitallic after the client's date" warning is shown once.
    late = [x for x in late if x.step != "flex_after_client" or x.since >= last_run(now)]
    return messages(late, now.astimezone(WAT).date())


def queue_daily(now: datetime | None = None) -> int:
    """Weekdays from SEND_HOUR: put today's messages in the outbox, once a day."""
    import agent_relay
    from db import get_client
    now = now or datetime.now(timezone.utc)
    local = now.astimezone(WAT)
    if local.weekday() >= 5 or local.hour < SEND_HOUR:
        return 0
    db = get_client()
    tag = f"orders:{local.date().isoformat()}"
    if db.table("whatsapp_outbox").select("id").like("source", f"{tag}%").limit(1).execute().data:
        return 0                                       # today's are queued already
    msgs = due_today(now)
    crew = agent_relay.people()
    rows = []
    for name, text in msgs.items():
        for p in agent_relay.match_people([name], crew):
            rows.append({"to_chat": p["whatsapp_number"], "body": text, "source": f"{tag}:{p['name']}"})
    if not rows:                                       # nothing late: mark the day done
        db.table("whatsapp_outbox").insert([{"to_chat": "", "body": "", "source": tag,
                                             "error": "nothing late", "sent_at": now.isoformat()}]).execute()
        return 0
    db.table("whatsapp_outbox").insert(rows).execute()
    print(f"[orders] {len(rows)} reminder message(s) queued", flush=True)
    return len(rows)


if __name__ == "__main__":
    from dotenv import load_dotenv
    load_dotenv(os.path.join(ROOT, ".env"))
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    now = datetime.now(timezone.utc)
    if "--backlog" in sys.argv:
        late = [x for x in find_late(_all("orders"), _all("nlng_orders"), now, None) if x.since < go_live()]
        print(backlog_list(late))
    else:
        msgs = due_today(now)
        for name, text in msgs.items():
            print(f"===== to {name} =====\n{text}\n")
        print("Nothing late since go-live." if not msgs else f"{len(msgs)} message(s).")
