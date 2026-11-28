"""
test_whatsapp_brief.py - the morning brief posted to the staff WhatsApp group,
and when it goes out. The figures come from mcp_server.overdue_orders /
stuck_orders (tested in test_mcp_server.py); this checks the message.
"""
from datetime import date, datetime

import whatsapp_agent as W
import whatsapp_brief as B
import mcp_server as M

TODAY = date(2026, 11, 24)          # a Tuesday


def _late(po, days, stage="SPM PO sent to supplier"):
    return {"po": po, "due": "2026-10-01", "days_late": days, "lines": 3, "stage": stage}


def _facts(client, late=(), soon=()):
    return {"client": client, "cutoff": TODAY.isoformat(), "late": list(late), "lines_on_late": 0,
            "lines_own": 0, "no_date": 0, "stray": [], "req_passed": [], "due_soon": list(soon)}


def _stuck(po, days, stage, client="chevron"):
    return {"client": client, "po": po, "days": days, "stage": stage, "since": "2026-06-11", "status": "x"}


def test_the_brief_lists_the_worst_first_and_counts_the_rest():
    overdue = [_facts("chevron", [_late(f"00614{i:05d}", i) for i in range(1, 9)]),
               _facts("nlng", [_late("4200092326", 104, "dispatched")])]
    out = B.build_brief(overdue, [], TODAY)
    assert out.startswith("*Good morning - Tuesday 24 Nov*")
    assert "*Overdue: 8 Chevron, 1 NLNG*" in out
    first = out.index("4200092326")                       # 104 days: the most late, whichever client
    assert first < out.index("0061400008") < out.index("0061400007")
    assert "0061400003" not in out and "+ 4 more" in out


def test_the_greeting_fits_the_time_of_day():
    """Asked for at 1pm, it said "Good morning" (test group, 26 Nov)."""
    facts = [_facts("chevron")]
    assert B.build_brief(facts, [], TODAY, 8).startswith("*Good morning")
    assert B.build_brief(facts, [], TODAY, 13).startswith("*Good afternoon")
    assert B.build_brief(facts, [], TODAY, 18).startswith("*Good evening")


def test_due_soon_is_in_date_order_with_a_readable_day():
    soon = [{"po": "B", "due": "2026-11-30", "lines": 1, "stage": "dispatched"},
            {"po": "A", "due": "2026-11-25", "lines": 2, "stage": "stock check completed"}]
    out = B.build_brief([_facts("chevron", soon=soon)], [], TODAY)
    assert "*Due in the next 7 days: 2*" in out
    assert out.index("*A*") < out.index("*B*")
    assert "due Wed 25 Nov" in out and "due Mon 30 Nov" in out


def test_quiet_orders_say_who_to_chase():
    stuck = [_stuck("0061416511", 166, "sent to warehouse for stock check"),
             _stuck("4200092326", 154, "dispatched", "nlng"),
             _stuck("0061999999", 20, "SPM PO sent to supplier")]
    out = B.build_brief([_facts("chevron")], stuck, TODAY)
    assert "*Not moved in 14+ days: 3*" in out
    assert "166 days at: sent to warehouse for stock check → chase the warehouse for the stock check" in out
    assert "(NLNG) - 154 days at: dispatched → confirm it was delivered" in out
    assert "→ chase Flexitallic for the SO" in out


def test_every_stage_has_a_next_step():
    for _, label in M._CHEVRON_STAGES:
        if label != "delivered":
            assert label in B.NEXT_STEP, label


def test_a_quiet_morning_says_none_rather_than_nothing():
    out = B.build_brief([_facts("chevron"), _facts("nlng")], [], TODAY)
    assert "*Overdue:* none" in out and "*Due in the next 7 days:* none" in out
    assert "*Not moved in 14+ days:* none" in out


def test_the_brief_goes_on_weekday_mornings_once():
    tue_8 = datetime(2026, 11, 24, 8, 0)
    assert W.brief_due(tue_8, already_sent=False)
    assert not W.brief_due(tue_8, already_sent=True)              # never twice
    assert not W.brief_due(datetime(2026, 11, 24, 7, 59), False)  # not before 8
    assert W.brief_due(datetime(2026, 11, 24, 11, 30), False)     # was down at 8: catch up
    assert not W.brief_due(datetime(2026, 11, 24, 12, 0), False)  # too late to say good morning
    assert not W.brief_due(datetime(2026, 11, 28, 9, 0), False)   # Saturday
    assert W.brief_key(TODAY) == "brief:2026-11-24"


def test_asking_for_the_brief_by_name():
    for q in ("brief", "Brief?", "morning brief", "today's brief!"):
        assert W.wants_brief(q), q
    assert not W.wants_brief("brief me on PO 0061416511")


def test_a_group_id_is_read_with_its_server():
    assert W.parse_chat("120363012345678901@g.us") == ("120363012345678901", "g.us")
    assert W.parse_chat("2348012345678") == ("2348012345678", "s.whatsapp.net")
