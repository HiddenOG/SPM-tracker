"""
test_inbox_agent.py - the inbox agent's plain parts: which emails are
automatic, how fast SPM usually replies to a sender, quiet hours for asking
Godson, and recognising his answers on WhatsApp.
"""
from datetime import datetime, timezone

import inbox_cli as C
import inbox_feed as F
import whatsapp_agent as W


def test_automatic_senders_are_set_aside():
    assert F.is_automated("BLT Direct <noreply@bltdirect.com>", [])
    assert F.is_automated("Mail Delivery Subsystem <mailer-daemon@googlemail.com>", [])
    assert F.is_automated("Someone <a@shop.com>", ["CATEGORY_PROMOTIONS"])
    assert not F.is_automated("Sarah Morrison <smorrison@flexitallic.eu>", ["INBOX"])
    assert not F.is_automated("Dalton, Starr <Starr.Dalton@woodgroup.com>", ["INBOX", "IMPORTANT"])


def _m(tid, when, direction, frm="x@flexitallic.eu", automated=False):
    return {"thread_id": tid, "sent_at": when, "direction": direction, "from_addr": frm, "automated": automated}


def test_usual_reply_time_is_measured_per_sender():
    msgs = [_m("t1", "2026-11-20T09:00:00+00:00", "in"), _m("t1", "2026-11-20T11:00:00+00:00", "out"),
            _m("t2", "2026-11-21T09:00:00+00:00", "in"), _m("t2", "2026-11-21T13:00:00+00:00", "out"),
            _m("t3", "2026-11-22T09:00:00+00:00", "in", "Bob <bob@woodgroup.com>"),   # never answered
            _m("t4", "2026-11-22T09:00:00+00:00", "in", "n@x.com", automated=True),
            _m("t4", "2026-11-22T09:05:00+00:00", "out")]
    t = C.reply_times(msgs)
    assert sorted(round(h) for h in t["flexitallic.eu"]) == [2, 4]
    assert "woodgroup.com" not in t and "x.com" not in t
    assert "about 3h" in C._usual("flexitallic.eu", t)
    assert "not enough history" in C._usual("woodgroup.com", t)


def test_godson_is_only_asked_in_waking_hours():
    lagos = lambda h: datetime(2026, 11, 27, h - 1, 30, tzinfo=timezone.utc)    # Lagos = UTC+1
    assert C.ask_hours(lagos(7)) and C.ask_hours(lagos(21))
    assert not C.ask_hours(lagos(22)) and not C.ask_hours(lagos(6))


def test_amounts_never_reach_whatsapp():
    """#M55 on the first run said 'approved the air freight ($7,773)'."""
    out = C.scrub_money("Chevron approved the air freight ($7,773) and USD 1,200.50 more; N 450,000 locally")
    assert "7,773" not in out and "1,200" not in out and "450,000" not in out
    assert "(amount - see the email)" in out
    assert C.scrub_money("PO 0061517201, 5 pcs of item 3, 11 Dec") == "PO 0061517201, 5 pcs of item 3, 11 Dec"


def test_every_question_ends_with_the_reply_options():
    q = C.with_options("Has procurement placed the order?", "us")
    assert q.endswith("or tell me what to do") and "*1* remind the department" in q
    assert "*1* draft a chase" in C.with_options("Flexitallic hasn't sent the SO.", "them")
    own = "Is it collected?\nReply *1* yes · *2* no"
    assert C.with_options(own, "us") == own


def test_the_briefing_email_reads_like_the_report():
    import inbox_briefing as B
    b = {"subject": "SPM inbox", "summary": "10 things wait on SPM.", "terms": "RFQ = request for quotation",
         "sections": [
             {"title": "🔴 Urgent: waiting on SPM", "items": [
                 {"title": "PE Energy: quote for blind flanges - waiting 2 days", "who": "Client, Joseph A.",
                  "happened": "RFQ on Wed; chased today.", "needed": "Send the quote today.",
                  "owner": "Procurement", "why": "Miss it and the bid is lost.", "thread_id": "1883012466565073926"}]},
             {"title": "⚪ Low: waiting on SPM", "items": []},
             {"title": "FYI (no action)", "items": [{"title": "Won", "happened": "Aveon sent PO POH03154."}]}]}
    html, text = B.render(b)
    assert "1. PE Energy" in text and "Why it matters: Miss it" in text and "-> Procurement" in text
    assert "Low: waiting" not in text                              # empty sections are left out
    assert "- Won: Aveon sent PO POH03154." in text
    assert B.thread_link("1883012466565073926") == "https://mail.google.com/mail/u/0/#all/" + format(1883012466565073926, "x")
    assert "Open the email thread" in html and "&lt;" not in B._e("ok") and "<script>" not in B._e("<script>")


def test_an_answer_is_recognised_by_its_code():
    for text, code in (("#A7 remind them", "A7"), ("a7", "a7"), ("K12: draft it", "K12"), ("  #Z99 3", "Z99")):
        assert W.INBOX_CODE.match(text).group(1) == code
    for text in ("where is PO 0061416511?", "brief", "#1 thing", "AB7"):
        assert not W.INBOX_CODE.match(text), text
