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
    assert ("111", "#121 NLNG SO") in sends                         # the owner doesn't see the For: line
    copy = [t for n, t in sends if n == "999"]
    assert len(copy) == 1 and copy[0].startswith("📋 Copy - sent to Oghenero")
    two = R.route("#122 freight\nFor: Felix, Tosan", CREW, "999")
    assert {n for n, _ in two} == {"222", "333", "999"}


def test_staff_dont_see_the_routing_lines_but_godsons_copy_keeps_them():
    item = ("🔴 URGENT · #130 Chevron chasing\nFor: Felix\n*Responsible by role:* Felix\n"
            "*Handling in thread:* Felix\n*Who:* Chevron\n*Needed now:* reply")
    sends = dict(R.route(item, CREW, "999"))
    assert sends["222"] == "🔴 URGENT · #130 Chevron chasing\n*Who:* Chevron\n*Needed now:* reply"
    assert "*Handling in thread:* Felix" in sends["999"]


def test_messages_show_no_item_codes_or_reply_options():
    item = ("🔴 URGENT · #130 Chevron chasing three late POs\n*Who:* Chevron, PO 0061365256\n"
            "*Needed now:* reply (see #117)\nReply 1 remind · 2 draft · 3 no reply needed")
    assert R.readable(item) == ("🔴 URGENT · Chevron chasing three late POs\n*Who:* Chevron, PO 0061365256\n"
                                "*Needed now:* reply")


def test_godson_gets_one_summary_not_a_copy_of_each_item():
    parts = ["Hi Godson, the morning report.",
             "Priority: Normal\nChevron - PO 0061525188 for flanges\nReceived on 3 Dec.\nFor: Felix",
             "Priority: High\nFreight - quote for SO726305\nUnicorn wrote on 3 Dec.\nFor: Felix, Tosan",
             "Open items - Felix - Mon 7 Dec\nGood morning Felix, the following items are open:\n1. a\n2. b\nFor: Felix"]
    godson = [t for n, t in R.plan(parts, CREW, "999") if n == "999"]
    assert godson[0] == "Hi Godson, the morning report."                 # his own items still in full
    assert len(godson) == 2 and not any(t.startswith("📋 Copy") for t in godson)
    summary = godson[1]
    assert "Felix: Normal: Chevron - PO 0061525188 for flanges; High: Freight - quote for SO726305; open list" in summary
    assert "Tosan: High: Freight - quote for SO726305" in summary


def test_open_lists_get_an_empty_line_between_items():
    lst = "Morning Felix - you still have these open:\nChevron late POs 0061365256 - reply\nKarden form - return it"
    assert R.readable(lst) == ("Morning Felix - you still have these open:\n\n"
                               "Chevron late POs 0061365256 - reply\n\nKarden form - return it")
    item = "🟡 NORMAL - New Chevron PO\nChevron sent PO 0061525188.\nPlease forward it."
    assert R.readable(item) == item                                   # ordinary items are left alone


def test_items_for_nobody_known_come_to_godson_unlabelled():
    assert R.route("Hi Godson, a short update.", CREW, "999") == [("999", "Hi Godson, a short update.")]
    assert R.route("#123\nFor: Someone New", CREW, "999") == [("999", "#123\nFor: Someone New")]
    assert R.route("#124\nFor: Felix", [], "999") == [("999", "#124\nFor: Felix")]   # no directory yet


def test_item_kinds_are_read_from_the_first_line():
    assert R.kind("✅ DONE · #122 routing answered\nFor: Tosan") == "done"
    assert R.kind("🔴 URGENT · #130 Chevron chasing") == "urgent"
    assert R.kind("🟡 NORMAL · #101 SO line 3") == "normal"
    assert R.kind("⚪ LOW · #105 Cooperheat") == "low"
    assert R.kind("*URGENT* #9 something") == "urgent"
    assert R.kind("That is all 34 open items.") == ""


def test_done_items_reach_only_godson_and_urgent_always_goes_alone():
    sends = R.plan(["✅ DONE · #122 answered\nFor: Tosan", "🔴 URGENT · #130 late POs\nFor: Felix"], CREW, "999")
    assert not [t for n, t in sends if n == "333"]                 # Tosan hears nothing about done work
    assert ("222", "🔴 URGENT · #130 late POs") in sends
    assert len([1 for n, _ in sends if n == "999"]) == 2           # Godson still sees both


def test_every_block_goes_out_whole_never_merged_or_cut():
    parts = [f"Priority: Normal\nItem {i} - PO 00615{i}\nSentence about it.\nFor: Felix" for i in range(6)]
    parts.append("Open items - Felix - Fri 4 Dec\nGood morning Felix, the following items are open with you:\n"
                 "1. Chevron - PO 0061365256: date change sent 3 Dec.\n2. Karden - SPM-0061519231-KD: form not yet seen.\n"
                 "For: Felix")
    felix = [t for n, t in R.plan(parts, CREW, "999") if n == "222"]
    assert len(felix) == 7                                          # one message per block, nothing bundled
    assert felix[0] == "Priority: Normal\nItem 0 - PO 006150\nSentence about it."
    lst = felix[-1]
    assert "1. Chevron - PO 0061365256: date change sent 3 Dec." in lst and "2. Karden" in lst
    assert "For:" not in lst and "📋" not in lst and "Reply to this" not in lst


def test_the_formal_priority_line_is_understood():
    assert R.kind("Priority: High\nNLNG - PO 4200096143") == "urgent"
    assert R.kind("*Priority:* Normal\nx") == "normal"
    assert R.kind("Priority: Low\nx") == "low"
    sends = R.plan(["Priority: High\nNLNG - PO 4200096143\nJoan wrote.\nFor: Oghenero"], CREW, "999")
    assert ("111", "Priority: High\nNLNG - PO 4200096143\nJoan wrote.") in sends


def test_the_group_brief_is_told_apart():
    assert R.is_group_brief("[SPM Inbox Agent] GROUP BRIEF - Mon 30 Nov")
    assert not R.is_group_brief("[SPM Inbox Agent] Update: 2 new RFQs")


def test_the_agents_own_mail_is_never_business_mail():
    assert F.is_agent_mail("[SPM Inbox Agent] Morning report", "Someone <someone@example.com>")
    assert F.is_agent_mail("Feedback", "specialpiping+agent@gmail.com")
    assert not F.is_agent_mail("RE: RFQ PEJA696", "specialpiping@gmail.com")
