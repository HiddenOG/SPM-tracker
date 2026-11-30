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


CREW = [
    {"name": "Oghenero", "aliases": ["Ghenero", "Madam Ghenero"], "whatsapp_number": "111", "copy_all": False},
    {"name": "Felix", "aliases": [], "whatsapp_number": "222", "copy_all": False},
    {"name": "Tosan", "aliases": ["Madam Tosan"], "whatsapp_number": "333", "copy_all": False},
    {"name": "Godson", "aliases": [], "whatsapp_number": "999", "copy_all": True},
]


def test_the_for_line_is_read_however_it_is_written():
    assert R.for_names("📦 *ORDER* NLNG gaskets\nFor: Oghenero\nWho: ...") == ["Oghenero"]
    assert R.for_names("*For:* Felix, Madam Tosan") == ["Felix", "Madam Tosan"]
    assert R.for_names("for: Felix and Onome") == ["Felix", "Onome"]
    assert R.for_names("Who: Chevron. Needed now: forward it.") == []


def test_each_item_goes_to_its_people_and_godson_gets_a_labelled_copy():
    sends = R.route("#121 NLNG SO\nFor: Madam Ghenero", CREW, "999")
    assert ("111", "#121 NLNG SO\nFor: Madam Ghenero") in sends
    copy = [t for n, t in sends if n == "999"]
    assert len(copy) == 1 and copy[0].startswith("📋 Copy - sent to Oghenero")
    two = R.route("#122 freight\nFor: Felix, Tosan", CREW, "999")
    assert {n for n, _ in two} == {"222", "333", "999"}


def test_items_for_nobody_known_come_to_godson_unlabelled():
    assert R.route("Hi Godson, a short update.", CREW, "999") == [("999", "Hi Godson, a short update.")]
    assert R.route("#123\nFor: Someone New", CREW, "999") == [("999", "#123\nFor: Someone New")]
    assert R.route("#124\nFor: Felix", [], "999") == [("999", "#124\nFor: Felix")]   # no directory yet


def test_the_group_brief_is_told_apart():
    assert R.is_group_brief("[SPM Inbox Agent] GROUP BRIEF - Mon 30 Nov")
    assert not R.is_group_brief("[SPM Inbox Agent] Update: 2 new RFQs")


def test_the_agents_own_mail_is_never_business_mail():
    assert F.is_agent_mail("[SPM Inbox Agent] Morning report", "Someone <someone@example.com>")
    assert F.is_agent_mail("Feedback", "specialpiping+agent@gmail.com")
    assert not F.is_agent_mail("RE: RFQ PEJA696", "specialpiping@gmail.com")
