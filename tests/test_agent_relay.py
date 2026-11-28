"""
test_agent_relay.py - carrying the cloud inbox agent's reports to WhatsApp and
Godson's answers back: which emails are reports, how one is cut into
messages, and how an answer's #code is found.
"""
from datetime import datetime, timezone

import agent_relay as R
import inbox_feed as F
import whatsapp_agent as W


def test_reports_and_feedback_are_told_apart():
    assert R.is_report("[SPM Inbox Agent] Midday update - Mon 30 Nov")
    assert R.is_report("[SPM Inbox Agent] URGENT - PE Energy quote due today")
    assert not R.is_report("[SPM Inbox Agent] Feedback #114")
    assert not R.is_report("RE: REQ0708848 / CA05413")
    assert R.is_urgent("[SPM Inbox Agent] URGENT - bid closes today")
    assert not R.is_urgent("[SPM Inbox Agent] Morning report")


def test_a_report_is_cut_into_messages_on_dash_lines():
    text = "Summary: 10 waiting on SPM.\n-----\n#114 PE Energy quote\nReply 1 · 2 · 3\n-----\n\n-----\n#115 GCA quote\n"
    assert R.pieces(text) == ["Summary: 10 waiting on SPM.", "#114 PE Energy quote\nReply 1 · 2 · 3", "#115 GCA quote"]
    assert R.pieces("price is 5---- not a cut") == ["price is 5---- not a cut"]   # only a line of exactly five dashes


def test_codes_are_found_in_messages_and_answers():
    assert R.code_in("#114 PE Energy quote") == "114"
    assert R.code_in("Summary with no code") == ""
    assert W.CLOUD_CODE.match("#114 3").group(1) == "114"
    assert W.CLOUD_CODE.match("  #A7 handled by phone").group(1) == "A7"
    assert not W.CLOUD_CODE.match("114 3")                       # the # is required
    assert not W.CLOUD_CODE.match("where is PO 0061416511?")


def test_non_urgent_reports_wait_for_waking_hours():
    lagos = lambda h: datetime(2026, 11, 30, h - 1, 0, tzinfo=timezone.utc)
    assert R.in_hours(lagos(7)) and R.in_hours(lagos(21)) and not R.in_hours(lagos(23))


def test_the_agents_own_mail_is_never_business_mail():
    assert F.is_agent_mail("[SPM Inbox Agent] Morning report", "Someone <someone@example.com>")
    assert F.is_agent_mail("Feedback", "specialpiping+agent@gmail.com")
    assert not F.is_agent_mail("RE: RFQ PEJA696", "specialpiping@gmail.com")
