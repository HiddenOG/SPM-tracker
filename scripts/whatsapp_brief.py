"""
whatsapp_brief.py - the morning brief the WhatsApp agent posts to the staff
group on weekday mornings: what's overdue, what's due this week, and what has
gone quiet with who to chase.

Built straight from the tracker - the same rules as SPM Ask and the Delays
page (mcp_server.overdue_orders / stuck_orders) - with no AI, so it costs
nothing to send.

    python scripts/whatsapp_brief.py       # print today's brief, send nothing
"""
from __future__ import annotations

import os
import sys
from datetime import date, datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

WAT = timezone(timedelta(hours=1))         # Lagos time, all year
QUIET_DAYS = 14                            # "not moved in" threshold
SHOW = 5                                   # rows per section; the rest is a count

# Where an order sits -> the next thing that should happen, i.e. who to chase.
# Keyed on the stage labels in mcp_server._CHEVRON_STAGES.
NEXT_STEP = {
    "PO notification received":          "acknowledge it on GEP",
    "acknowledged on GEP":               "send it to the warehouse for a stock check",
    "sent to warehouse for stock check": "chase the warehouse for the stock check",
    "stock check completed":             "draft the SPM PO",
    "SPM PO drafted":                    "send the SPM PO to the supplier",
    "SPM PO sent to supplier":           "chase Flexitallic for the SO",
    "supplier acknowledged (SO)":        "forward the SO to the warehouse",
    "SO forwarded to warehouse":         "chase Flexitallic for a ready date",
    "supplier says packed and ready":    "send dispatch instructions",
    "dispatch instructions sent":        "chase collection",
    "collection arranged":               "chase the forwarder to dispatch",
    "dispatched":                        "confirm it was delivered",
    "client requested delivery":         "arrange the delivery",
    "nothing stamped yet":               "check where it is",
}


def _day(iso: str) -> str:
    """'2026-11-27' -> 'Thu 27 Nov'."""
    try:
        return date.fromisoformat(str(iso)[:10]).strftime("%a %d %b").replace(" 0", " ")
    except ValueError:
        return str(iso)


def _client(c: str) -> str:
    return "NLNG" if c == "nlng" else "Chevron"


def build_brief(overdue: list, stuck: list, today: date, hour: int = 8) -> str:
    """The message, from mcp_server.overdue_orders() and stuck_orders().
    `hour` (Lagos) picks the greeting: asked for in the afternoon, it isn't
    a "good morning"."""
    hello = "Good morning" if hour < 12 else "Good afternoon" if hour < 17 else "Good evening"
    lines = [f"*{hello} - {today.strftime('%A %d %b').replace(' 0', ' ')}*", ""]

    # Overdue, most late first, both clients together.
    late = [dict(o, client=f["client"]) for f in overdue for o in f["late"]]
    late.sort(key=lambda o: -(o["days_late"] or 0))
    counts = ", ".join(f"{len(f['late'])} {_client(f['client'])}" for f in overdue)
    if late:
        lines.append(f"*Overdue: {counts}*")
        for o in late[:SHOW]:
            lines.append(f"• *{o['po']}* ({_client(o['client'])}) - {o['days_late']} days late, at: {o['stage']}")
        if len(late) > SHOW:
            lines.append(f"  + {len(late) - SHOW} more")
    else:
        lines.append("*Overdue:* none")
    lines.append("")

    soon = [dict(o, client=f["client"]) for f in overdue for o in f["due_soon"]]
    soon.sort(key=lambda o: o["due"])
    if soon:
        lines.append(f"*Due in the next 7 days: {len(soon)}*")
        for o in soon[:SHOW]:
            lines.append(f"• *{o['po']}* ({_client(o['client'])}) - due {_day(o['due'])}, at: {o['stage']}")
        if len(soon) > SHOW:
            lines.append(f"  + {len(soon) - SHOW} more")
    else:
        lines.append("*Due in the next 7 days:* none")
    lines.append("")

    quiet = sorted(stuck, key=lambda s: -s["days"])
    if quiet:
        lines.append(f"*Not moved in {QUIET_DAYS}+ days: {len(quiet)}*")
        for s in quiet[:SHOW]:
            step = NEXT_STEP.get(s["stage"], "check where it is")
            lines.append(f"• *{s['po']}* ({_client(s['client'])}) - {s['days']} days at: {s['stage']} → {step}")
        if len(quiet) > SHOW:
            lines.append(f"  + {len(quiet) - SHOW} more")
    else:
        lines.append(f"*Not moved in {QUIET_DAYS}+ days:* none")
    lines.append("")
    lines.append("Tag me with a PO number for details.")
    return "\n".join(lines)


def todays_brief(today: date | None = None) -> str:
    import mcp_server as M
    now = datetime.now(WAT)
    today = today or now.date()
    return build_brief(M.overdue_orders(as_of=today.isoformat()),
                       M.stuck_orders(days=QUIET_DAYS), today, now.hour)


if __name__ == "__main__":
    from dotenv import load_dotenv
    load_dotenv(os.path.join(ROOT, ".env"))
    print(todays_brief())
