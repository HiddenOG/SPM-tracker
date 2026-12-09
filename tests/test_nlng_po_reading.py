"""NLNG SPM PO / Flexitallic SO subjects seen in real mail, and the
'already processed' check that let a placeholder block the NLNG reader."""
import os
import sys
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))

import email_utils
import sync


def test_nlng_po_subjects_from_real_mail():
    cases = {
        "PURCHASE ORDER-S.P.M. - 3131-NLNG-4200094522- FLEXITALLIC": [("S.P.M.-3131", "4200094522")],
        "PURCHASE ORDER-S.P.M-3124-NLNG-4200094401-FLEXITALIC": [("S.P.M.-3124", "4200094401")],
        "PURCHASE ORDER-S.P.M. - 3154.-NLNG-4200095597-FLEXITALLIC": [("S.P.M.-3154", "4200095597")],
        "PURCHASE ORDER-S.P.M--NLNG-3163-4200096143-FLEXITALLIC": [("S.P.M.-3163", "4200096143")],
        "PURCHASE ORDER-S.P.M-NLNG-3158- 4200093075,4501950039- FLEXITALLIC": [("S.P.M.-3158", "4200093075")],
    }
    for subject, want in cases.items():
        assert sync.is_nlng_spm_po_subject(subject) == want, subject


def test_flex_so_subject_with_double_dash():
    so, spm = sync.is_flex_so_subject(
        "Flexitallic Sales Acknowledgement for SO727339. Your PO number - S.P.M--NLNG-3163-4200.")
    assert (so, spm) == ("SO727339", "S.P.M.-3163")


def test_spm_po_from_so_body():
    from gmail_ack_listener import _spm_po_from_body
    assert _spm_po_from_body("Your PO number - S.P.M.-NLNG-3163-4200096143") == "S.P.M.-3163"
    assert _spm_po_from_body("Your PO number - S.P.M.-3071.-NLNG-4200") == "S.P.M.-3071"


def _rows(result):
    db = mock.MagicMock()
    q = db.table.return_value.select.return_value.eq.return_value.execute.return_value
    q.data = [{"processing_result": result}] if result else []
    return db


def test_placeholder_does_not_block_a_reader_that_retries_it():
    with mock.patch("db.get_client", return_value=_rows("rescan_checked_no_match")):
        assert email_utils.is_already_processed("m1") is True
        assert email_utils.is_already_processed("m1", retry=("rescan_checked_no_match",)) is False
    with mock.patch("db.get_client", return_value=_rows("nlng_spm_po_stamped")):
        assert email_utils.is_already_processed("m1", retry=("rescan_checked_no_match",)) is True
    with mock.patch("db.get_client", return_value=_rows(None)):
        assert email_utils.is_already_processed("m1") is False
