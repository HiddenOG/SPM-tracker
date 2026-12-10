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


def test_nlng_call_off_orders_6700():
    assert sync.is_nlng_po_subject("Fwd: PO No. 6700016545") == "6700016545"
    assert sync.is_nlng_spm_po_subject("PURCHASE ORDER-S.P.M-NLNG-3166-6700016545-FLEXITALLIC") == \
        [("S.P.M.-3166", "6700016545")]
    assert sync.is_nlng_po_subject("Fwd: PO No. 0061514659") is None      # Chevron stays out


def test_other_supplier_orders():
    import supplier_po_parser as S
    to = "Ian Ross <Ian.Ross@glamal.co.uk>"
    assert S.other_supplier_order("Order SPM-0061522853-LFF", to) == ("0061522853", "LFF")
    assert S.other_supplier_order("Re: REQ0611530- Purchase Order SPM-0061371274-KTC", to) == ("0061371274", "KTC")
    assert S.other_supplier_order(
        "Fwd: QUOTATION REQUEST - 0061514659: (END USER - CHEVRON)/ Order SPM-0061514659-OFL",
        "sales <sales@oilfieldproductsltd.com>") == ("0061514659", "OFL")
    # SPM forwarding its own order to accounts is not an order to a supplier
    assert S.other_supplier_order("Fwd: Order SPM-0061522853-LFF", "simeon moju <specialpipingacc@gmail.com>") is None
    assert S.other_supplier_order("PURCHASE ORDER (S.P.M. - C.N.L. - 3169 - 0061519797 - FLEXITALLIC)", to) is None


def test_rtj_flange_is_not_a_gasket():
    from pdf_extractor import classify_product_line
    assert classify_product_line("FLANGE:BLIND FACE:RTJ 2500LB ... BALL VALVE CL2500 RTJ") == "valve"
    assert classify_product_line("BLIND FLANGE 4IN RTJ") == "piping"
    assert classify_product_line("RING JOINT RTJ R39 OVAL") == "gasket"
    assert classify_product_line("GASKET,RINGJOINT:4INPIPE,1500LB,APIR39") == "gasket"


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
