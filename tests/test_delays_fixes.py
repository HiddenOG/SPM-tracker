"""
test_delays_fixes.py - two ways the Delays page counted orders wrongly.

1. Cancelled orders counted down to their old date and then sat as "Overdue"
   in Delays and the alerts bell for good (10 of 42 overdue Chevron orders on
   4 Dec 2026).
2. "Partial delivered waybill for Item 2,3..." contains "waybill for", which
   the warehouse reader and the auditor both took to mean the whole order was
   delivered. PO 0061433723 escaped only because its "Fwd:" subject routed it
   elsewhere; item 1 had been rejected at Chevron's warehouse.
"""
from pathlib import Path

import pytest

from warehouse_reply_parser import _PARTIAL_DELIVERY_RE, interpret_reply_simple

ROOT = Path(__file__).parent.parent
ORDERS_TS = (ROOT / "frontend" / "src" / "lib" / "orders.ts").read_text(encoding="utf-8")


# ── partial deliveries ──────────────────────────────────────────────────────

@pytest.mark.parametrize("body", [
    "Good morning Team,\n\nPartial delivered waybill for Item 2,3,4,5,6,7\n\nRegarding Item 1, rejected by QA/QC",
    "Please find attached the waybill for partial delivery of items 1-3.",
    "Items 1 and 2 partially delivered today.",
    "This is a partial delivery. Waybill for item 4 attached.",
])
def test_partial_delivery_is_never_read_as_fully_delivered(body):
    result = interpret_reply_simple(body)
    assert result is None or result.get("overall_availability") != "fully_delivered"


@pytest.mark.parametrize("body", [
    "Completely delivered. Waybill for all items attached.",
    "Dear team, please find the waybill for PO 0061400553.",
    "Items completely delivered to Chevron Warri.",
])
def test_a_full_delivery_still_reads_as_delivered(body):
    assert interpret_reply_simple(body)["overall_availability"] == "fully_delivered"


def test_partial_in_another_sentence_does_not_block_a_full_delivery():
    """The earlier partial was finished off: the window stops at a full stop."""
    body = "Completing the earlier part shipment. Completely delivered, waybill for all items attached."
    assert interpret_reply_simple(body)["overall_availability"] == "fully_delivered"


def test_the_auditor_uses_the_same_partial_rule():
    src = (ROOT / "scripts" / "gap_auditor.py").read_text(encoding="utf-8")
    body = src[src.index("def audit_delivered("):src.index("# Main")]
    assert "_PARTIAL_DELIVERY_RE" in body


def test_the_regex_catches_the_real_email():
    assert _PARTIAL_DELIVERY_RE.search("partial delivered waybill for item 2,3,4,5,6,7")


# ── cancelled orders on the Delays page ─────────────────────────────────────

def test_a_cancelled_order_has_no_days_left_and_its_own_class():
    days = ORDERS_TS[ORDERS_TS.index("export function otdDaysLeft("):]
    assert "otdStopped(o)) return null" in days[:300]
    cls = ORDERS_TS[ORDERS_TS.index("export function otdClass("):]
    assert "if (otdStopped(o)) return 'cancelled'" in cls[:500]
    # Checked after delivered: a cancelled order that was delivered first keeps its delivery.
    assert cls.index("if (o.delivered_at)") < cls.index("otdStopped(o)")


def test_stopped_means_cancelled_or_closed_with_no_delivery():
    assert "new Set(['cancelled', 'closed'])" in ORDERS_TS
    assert "!o.delivered_at && STOPPED.has(" in ORDERS_TS


def test_every_place_that_labels_a_class_knows_cancelled():
    """OTD_LABEL and CLS_ORDER are Record<OtdClass, ...>: a missing key would
    show a blank badge. The type check catches it too, but say why here."""
    delays = (ROOT / "frontend" / "src" / "pages" / "delays" / "DelaysPage.tsx").read_text(encoding="utf-8")
    assert "cancelled: 'Cancelled'" in delays
    assert "cancelled: 8" in delays
    panel = (ROOT / "frontend" / "src" / "pages" / "orders" / "OrderPanel.tsx").read_text(encoding="utf-8")
    assert "cancelled: 'Cancelled" in panel


def test_the_gap_column_sorts_by_the_gap():
    delays = (ROOT / "frontend" / "src" / "pages" / "delays" / "DelaysPage.tsx").read_text(encoding="utf-8")
    assert "case '_gap': { const g = gapDays(r.o)" in delays
