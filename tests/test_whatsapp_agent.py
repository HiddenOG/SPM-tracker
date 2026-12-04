"""
test_whatsapp_agent.py - the parts of the WhatsApp agent that don't need a
phone: whose number is whose, when a group message is meant for the agent,
and turning Ask's website Markdown into a WhatsApp message.
"""
import whatsapp_agent as W

ME = {"2348099990000", "187654321098765"}          # the agent's number and its hidden 'lid' id


def test_numbers_come_out_the_same_however_typed():
    for raw in ("+234 801 234 5678", "2348012345678", "08012345678", "00234-801-234-5678"):
        assert W.normalize_number(raw) == "2348012345678"
    assert W.normalize_number("") == ""
    assert W.normalize_number(None) == ""


def test_jid_user_drops_device_and_server():
    assert W.jid_user("2348012345678:12@s.whatsapp.net") == "2348012345678"
    assert W.jid_user("187654321098765@lid") == "187654321098765"
    assert W.jid_user("") == ""


def test_private_messages_are_always_for_the_agent():
    assert W.is_addressed(False, [], "", ME)


def test_group_messages_need_a_mention_or_a_reply():
    assert not W.is_addressed(True, [], "", ME)
    assert not W.is_addressed(True, ["2348011112222@s.whatsapp.net"], "", ME)
    assert W.is_addressed(True, ["2348099990000@s.whatsapp.net"], "", ME)
    assert W.is_addressed(True, ["187654321098765@lid"], "", ME)          # groups that hide numbers
    assert W.is_addressed(True, [], "2348099990000@s.whatsapp.net", ME)   # a reply to the agent
    assert not W.is_addressed(True, [], "2348011112222@s.whatsapp.net", ME)


def test_the_mention_is_taken_out_of_the_question():
    assert W.strip_mentions("@2348099990000 where is PO 4500123?", ME) == "where is PO 4500123?"
    assert W.strip_mentions("hey @187654321098765  status of 4500123", ME) == "hey status of 4500123"
    assert W.strip_mentions("line one\nline two @2348099990000", ME) == "line one\nline two"


def test_markdown_becomes_whatsapp_formatting():
    md = ("## Overdue orders\n\n"
          "**PO 4500123** is late [1], see [the thread](https://x.test/t).\n\n"
          "| PO | Days late |\n|---|---:|\n| 4500123 | 12 |\n| 4500456 | 3 |\n\n\n\n"
          "- chase Flexitallic\n* ask the warehouse")
    out = W.to_whatsapp(md)
    assert out.startswith("*Overdue orders*")
    assert "*PO 4500123* is late, see the thread (https://x.test/t)." in out
    assert "[1]" not in out and "**" not in out and "|" not in out and "---" not in out
    assert "PO · Days late" in out and "4500123 · 12" in out
    assert "• chase Flexitallic" in out and "• ask the warehouse" in out
    assert "\n\n\n" not in out


def test_history_says_who_asked_in_a_group():
    rows = [{"direction": "in", "user_name": "Ehis", "body": "where is 4500123?"},
            {"direction": "out", "user_name": "SPM agent", "body": "At the warehouse."},
            {"direction": "in", "user_name": "Felix", "body": ""}]
    assert W.history_from_rows(rows, True) == [
        {"role": "user", "content": "Ehis: where is 4500123?"},
        {"role": "assistant", "content": "At the warehouse."}]
    assert W.history_from_rows(rows, False)[0]["content"] == "where is 4500123?"


def test_a_password_with_special_characters_survives_the_session_url():
    """A '#' in the password cut the URL short on Railway (29 Nov 2026)."""
    url = "postgresql://postgres.abc123:Pa#ss@w/rd?1@aws-0-eu.pooler.supabase.com:5432/postgres"
    assert W.safe_pg_url(url) == ("postgresql://postgres.abc123:Pa%23ss%40w%2Frd%3F1"
                                  "@aws-0-eu.pooler.supabase.com:5432/postgres")
    already = "postgresql://postgres.abc123:Pa%23ss@host:5432/postgres"
    assert W.safe_pg_url(already) == already                   # not encoded twice
    assert W.safe_pg_url("whatsapp_session.sqlite3") == "whatsapp_session.sqlite3"


def test_crash_messages_never_show_the_password():
    msg = ("NeonizeError('failed to upgrade database: parse \"postgresql://postgres.abc123:Secret99\": "
           "invalid port')")
    out = W.redact(msg)
    assert "Secret99" not in out and "postgresql://postgres.abc123:***" in out
    assert "Secret#1" not in W.redact("postgresql://u:Secret#1@host:5432/db")


def test_the_question_says_who_sent_it_and_where():
    q = W.whatsapp_question("status of 4500123", True, "Ehis")
    assert "from Ehis" in q and "staff WhatsApp group" in q and q.endswith("status of 4500123")


def test_whatsapp_is_kept_cheap():
    """Reminders and short answers only: Haiku, low effort, lookups only.
    Gasket pricing and attachments belong to SPM Ask on the platform."""
    import ask_agent
    assert W.WA_MODEL == "claude-haiku-5-5" and W.WA_EFFORT == "low"
    names = {t["name"] for t in ask_agent.tools_named(W.WA_TOOL_NAMES)}
    assert names == set(W.WA_TOOL_NAMES)                      # every name is a real tool
    assert not names & {"gasket_price", "rtj_chart", "read_attachment"}
    assert "SPM Ask on the platform" in W.WA_SYSTEM
    assert W.WA_MAX_ROUNDS <= 4 and W.HISTORY_ROWS <= 10


def test_a_send_while_logged_out_waits_instead_of_failing():
    assert W.not_linked(Exception("the store doesn't contain a device JID"))
    assert not W.not_linked(Exception("invalid JID 123"))



def test_lists_and_titles_are_recognised():
    assert W.is_item_list("📋 Your open items (3)\n🟡 NORMAL - SO line 3")
    assert not W.is_item_list("🟡 NORMAL · SO line 3\n*Who:* Flexitallic")
    assert W.item_title("📋 Copy - sent to Onome\n🟡 NORMAL · SO line 3\n*Who:* x") == "🟡 NORMAL · SO line 3"
    assert W.item_title("🔴 URGENT · Chevron chasing\n*Who:* Chevron") == "🔴 URGENT · Chevron chasing"


def test_the_ai_is_told_which_notification_is_being_answered():
    q = W.item_question("done, sent it this morning", "Felix", "🔴 URGENT · Chevron chasing")
    assert "Chevron chasing" in q and q.endswith("done, sent it this morning")
    assert "Never quote prices" in q and "Never use item codes" in q
    plain = W.item_question("where is PO 0061416511?", "Tosan", "")
    assert "notification" not in plain and plain.endswith("where is PO 0061416511?")


def test_urgent_messages_leave_the_queue_first():
    rows = [{"body": "🟡 NORMAL #1", "created_at": "1"}, {"body": "🔴 URGENT #2", "created_at": "2"},
            {"body": "⚪ LOW #3", "created_at": "0"}]
    assert [r["body"][-2:] for r in W.outbox_order(rows)] == ["#2", "#3", "#1"]
    assert W.not_linked(Exception("failed to get device list: unknown user server ''"))


def test_a_new_message_from_staff_carries_their_recent_notifications():
    q = W.item_question("I have responded to Jacliz", "Precious", "", ["Jacliz PO POJ0112026GASKET - reply with terms"])
    assert "Jacliz PO POJ0112026GASKET" in q and "never say you can't update records" in q
    assert q.endswith("I have responded to Jacliz")
    assert "(none in the last two days)" in W.item_question("hi", "Rachel", "", [])


def test_high_priority_messages_leave_the_queue_first():
    rows = [{"body": "Priority: Normal\nA", "created_at": "1"}, {"body": "Priority: High\nB", "created_at": "2"}]
    assert [r["body"][-1] for r in W.outbox_order(rows)] == ["B", "A"]


def test_the_title_of_a_formal_notification_skips_the_priority_line():
    item = "*Priority: High*\n*NLNG - PO 4200096143 (Train 2 shutdown)*\nJoan Udora of NLNG wrote on 4 Dec."
    assert W.item_title(item) == "*NLNG - PO 4200096143 (Train 2 shutdown)*"
    assert W.item_title("📋 Copy - sent to Felix\n*Priority: Low*\n*Karden - SPM-0061519231-KD*") == "*Karden - SPM-0061519231-KD*"
