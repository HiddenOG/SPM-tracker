"""
Every way the warehouse words a delivery request. 0061426056 was stuck at
"SPM PO sent" because "REQUEST TO DELIVER" wasn't one of them: no delivery
request was recorded, so the later "completely delivered" was refused.
"""
from pathlib import Path

import pytest

from warehouse_reply_parser import is_delivery_request_subject


@pytest.mark.parametrize("subject", [
    "REQUEST FOR DELIVERY (SPECIAL PIPING MATERIALS) 0061414897",
    "REQUEST TO DELIVER SPM PO - 0061426056, 0061394108",
    "REQUESTED DELIVERY [SPECIAL PIPING MATERIALS] 0061414897",
    "REQUEST DELIVERY (SPECIAL PIPING MATERIALS) 0061423175",
    "REQUESTING FOR DELIVERY (SPECIAL PIPING MATERIALS LTD)",
    "Re: REQUEST FOR DELIEVERY [SPECIAL PIPING MATERIALS] (0061385802",
    "REQUEST FOR DELIVER [SPECIAL PIPING MATERIALS] 0061090963",
])
def test_delivery_requests(subject):
    assert is_delivery_request_subject(subject)


@pytest.mark.parametrize("subject", [
    "Request for Delivery Date Extension - PO 0061400553",
    "REQUESTED DELIVERY DATE: 17 TH DEC 2025",
    "REMINDER ON DELIVERY REQUEST [SPECIAL PIPING MATERIAL NIG LTD]",
    "Fwd: REQUEST FOR QUOTATION",
    "Fwd: 0061426056",
    "Request delivered items list",
])
def test_not_delivery_requests(subject):
    assert not is_delivery_request_subject(subject)


def test_the_auditor_uses_the_same_rule():
    src = (Path(__file__).parent.parent / "scripts" / "gap_auditor.py").read_text(encoding="utf-8")
    body = src[src.index("def audit_delivery_requested("):src.index("def audit_delivered(")]
    assert "is_delivery_request_subject(" in body
