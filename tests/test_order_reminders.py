import os
import sys
from datetime import date, datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))

import order_reminders as R

NOW = datetime(2026, 12, 10, 9, 0, tzinfo=timezone.utc)
TODAY = date(2026, 12, 10)


def ago(hours):
    return (NOW - timedelta(hours=hours)).isoformat()


def steps(order, client="Chevron"):
    return [(x.step, x.days) for x in R.late_steps(order, client, NOW)]


def gasket(**kw):
    return {"buyer_po_number": "0061", "product_line": "gasket", **kw}


def test_chevron_clock_starts_at_the_warehouse_forward():
    assert steps(gasket(notification_received_at=ago(100))) == []          # not forwarded yet
    assert steps(gasket(notification_received_at=ago(100), sent_to_warehouse_at=ago(20))) == []
    assert steps(gasket(notification_received_at=ago(100), sent_to_warehouse_at=ago(30))) == [("not_ordered", 1)]


def test_nlng_clock_starts_when_the_po_comes_in():
    assert steps({"po_number": "42", "notification_received_at": ago(30)}, "NLNG") == [("not_ordered", 1)]


def test_non_gasket_chevron_ordering_is_not_chased():
    o = {"product_line": "valve", "sent_to_warehouse_at": ago(30)}
    assert steps(o) == []
    R.NON_GASKET = True
    try:
        assert steps(o) == [("not_ordered", 1)]
    finally:
        R.NON_GASKET = False
    # ...but its shipping still is
    assert steps({"product_line": "valve", "flex_dispatch_ready_at": ago(30)}) == [("no_instructions", 1)]


def test_other_supplier_orders_skip_flexitallic_steps():
    o = gasket(sent_to_warehouse_at=ago(400), spm_po_sent_at=ago(300), spm_po_number="SPM-0061514659-OFL")
    assert steps(o) == []
    o["spm_po_number"] = "S.P.M.-C.N.L.-3155"
    assert steps(o) == [("no_so", 12)]


def dated(order, client="Chevron"):
    return [(x.step, x.days, x.note) for x in R.date_items(order, client, NOW)]


def test_client_due_date_heads_ups_and_daily_after():
    o = gasket(spm_po_sent_at=ago(100))
    assert dated({**o, "required_delivery_date": "2026-12-24"}) == \
        [("due_soon", 14, "due 24 Dec (14 days) - ordered, no SO yet")]
    assert dated({**o, "required_delivery_date": "2026-12-17"})[0][:2] == ("due_soon", 7)
    assert dated({**o, "required_delivery_date": "2026-12-13"})[0][:2] == ("due_soon", 3)
    assert dated({**o, "required_delivery_date": "2026-12-15"}) == []            # 5 days: no heads-up
    assert dated({**o, "required_delivery_date": "2026-12-10"})[0][2].startswith("due today")
    assert dated({**o, "required_delivery_date": "2026-12-06"})[0][:3] == \
        ("due_passed", 4, "due 6 Dec, 4 days late - ordered, no SO yet")
    assert dated({**o, "required_delivery_date": "2026-12-06", "delivered_at": ago(1)}) == []


def test_flexitallic_date_heads_ups_only_while_not_packed():
    o = gasket(spm_po_sent_at=ago(300), so_received_at=ago(200), so_number="SO727401",
               spm_po_number="S.P.M.-C.N.L.-3170")
    assert dated({**o, "promised_date": "2026-12-17"}) == [("flex_soon", 7, "SO727401 - dispatch 17 Dec (7 days)")]
    assert dated({**o, "promised_date": "2026-12-12"})[0][:2] == ("flex_soon", 2)
    assert dated({**o, "promised_date": "2026-12-14"}) == []
    assert dated({**o, "promised_date": "2026-12-17", "flex_dispatch_ready_at": ago(2)}) == []
    assert dated({**o, "promised_date": "2026-12-17", "spm_po_number": "SPM-0061514659-OFL"}) == []


def test_flexitallic_after_client_date_warned_once():
    o = gasket(spm_po_sent_at=ago(300), so_received_at=ago(10), so_number="SO1",
               promised_date="2027-01-20", required_delivery_date="2027-01-05")
    items = R.date_items(o, "Chevron", NOW)
    assert [x.step for x in items] == ["flex_after_client"]
    assert items[0].note == "SO1 - client needs it 5 Jan, Flexitallic dispatch 20 Jan"
    assert items[0].since >= R.last_run(NOW)                  # SO came in since yesterday's message
    o["so_received_at"] = ago(24 * 5)
    assert R.date_items(o, "Chevron", NOW)[0].since < R.last_run(NOW)   # shown already


def test_last_run_skips_the_weekend():
    monday = datetime(2026, 12, 14, 9, 30, tzinfo=R.WAT)
    assert R.last_run(monday) == datetime(2026, 12, 11, R.SEND_HOUR, tzinfo=R.WAT)


def test_due_dates_lead_the_message():
    late = R.find_late([gasket(buyer_po_number="A1", sent_to_warehouse_at=ago(30),
                               required_delivery_date="2026-12-06")], [], NOW, None)
    text = R.messages(late, TODAY)["Godson"]
    assert text.index("Client's due date reached") < text.index("Not ordered yet")
    assert "Chevron PO A1 (gasket) - due 6 Dec, 4 days late - not ordered yet" in text


def test_days_count_up():
    assert steps(gasket(sent_to_warehouse_at=ago(24 * 4 + 1))) == [("not_ordered", 4)]


def test_fully_in_stock_is_not_chased_for_ordering():
    o = gasket(sent_to_warehouse_at=ago(48), stock_check_raw={"overall_availability": "fully_in_stock"})
    assert steps(o) == []
    o["stock_check_raw"] = '{"overall_availability": "unclear"}'
    assert steps(o) == [("not_ordered", 2)]


def test_a_later_stamp_means_the_step_is_past():
    assert steps(gasket(sent_to_warehouse_at=ago(500), dispatched_at=ago(30))) == []


def test_cancelled_and_delivered_are_never_chased():
    base = gasket(sent_to_warehouse_at=ago(100))
    assert steps({**base, "overall_status": "cancelled"}) == []
    assert steps({**base, "cancelled_at": ago(5)}) == []
    assert steps({**base, "delivered_at": ago(5)}) == []


def test_later_steps():
    o = gasket(sent_to_warehouse_at=ago(400), spm_po_sent_at=ago(300), so_received_at=ago(200),
               so_sent_to_warehouse_at=ago(190), flex_dispatch_ready_at=ago(26))
    assert steps(o) == [("no_instructions", 1)]
    assert steps(gasket(sent_to_warehouse_at=ago(400), spm_po_sent_at=ago(30))) == [("no_so", 1)]


def test_production_waits_for_the_promised_date():
    o = gasket(sent_to_warehouse_at=ago(900), spm_po_sent_at=ago(800), so_received_at=ago(700),
               so_sent_to_warehouse_at=ago(690))
    assert steps({**o, "promised_date": "2026-12-20"}) == []
    assert steps({**o, "promised_date": "2026-12-05"}) == [("production_late", 5)]


def test_shipping_allowed_five_weeks():
    base = gasket(ready_for_dispatch_at=ago(1300))
    assert steps({**base, "dispatched_at": ago(24 * 30)}) == []
    assert steps({**base, "dispatched_at": ago(24 * 36)}) == [("not_arrived", 2)]


def test_go_live_keeps_the_old_backlog_out():
    old, new = gasket(sent_to_warehouse_at=ago(24 * 20)), gasket(sent_to_warehouse_at=ago(30))
    assert len(R.find_late([old, new], [], NOW, NOW - timedelta(days=3))) == 1
    assert len(R.find_late([old, new], [], NOW, None)) == 2


def test_godson_and_felix_get_everything_onome_only_chevron():
    late = R.find_late([gasket(buyer_po_number="A1", sent_to_warehouse_at=ago(30))],
                       [{"po_number": "N9", "notification_received_at": ago(30)}], NOW, None)
    msgs = R.messages(late, TODAY)
    assert set(msgs) == {"Godson", "Felix", "Onome"}
    for n in ("Godson", "Felix"):
        assert "A1" in msgs[n] and "N9" in msgs[n]
    assert "A1" in msgs["Onome"] and "N9" not in msgs["Onome"]
    assert "Good morning Onome" in msgs["Onome"]


def test_onome_gets_nothing_when_only_nlng_is_late():
    late = R.find_late([], [{"po_number": "N9", "notification_received_at": ago(30)}], NOW, None)
    assert set(R.messages(late, TODAY)) == {"Godson", "Felix"}
    assert R.messages([], TODAY) == {}


def test_message_has_no_prices_and_spaced_lines():
    late = R.find_late([gasket(buyer_po_number="A1", po_amount=12345, sent_to_warehouse_at=ago(30))],
                       [], NOW, None)
    text = R.messages(late, TODAY)["Godson"]
    assert "12345" not in text
    assert "\n\nChevron PO A1 (gasket) - late 1 day" in text
