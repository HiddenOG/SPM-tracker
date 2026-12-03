"""
test_export_xlsx.py - the Orders table's Excel export (/api/export_table_xlsx).

It replaced a CSV that Excel opened with Chevron PO numbers stripped of their
leading zeros (0061419934 became 61419934) and with ₦ and → turned to junk.
"""
import io
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "web"))
os.environ.setdefault("JWT_SECRET", "test-secret")

import openpyxl
import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def export():
    import app
    app.app.dependency_overrides[app.verify_jwt] = lambda: {"sub": "t", "role": "admin"}
    client = TestClient(app.app)

    def _run(headers, rows):
        r = client.post("/api/export_table_xlsx", json={"filename": "orders", "headers": headers, "rows": rows})
        assert r.status_code == 200
        return openpyxl.load_workbook(io.BytesIO(r.content)).active

    yield _run
    app.app.dependency_overrides.clear()


def test_po_numbers_keep_their_leading_zeros(export):
    ws = export(["Chevron PO"], [["0061419934"]])
    assert ws["A2"].value == "0061419934"


def test_plain_amounts_stay_numbers_excel_can_add_up(export):
    ws = export(["Value", "Qty"], [["2440.94", "12"]])
    assert ws["A2"].value == 2440.94
    assert ws["B2"].value == 12


def test_naira_and_arrows_come_through(export):
    ws = export(["SO → wh."], [["₦1,000 – ok"]])
    assert ws["A1"].value == "SO → wh."
    assert ws["A2"].value == "₦1,000 – ok"


def test_text_that_looks_like_a_formula_stays_text(export):
    """An email line starting with = must not become a live Excel formula."""
    ws = export(["Note"], [['=HYPERLINK("http://x")']])
    assert ws["A2"].data_type == "s"


def test_long_digit_strings_stay_text(export):
    """Excel keeps 15 digits; anything longer would be silently rounded."""
    ws = export(["Ref"], [["12345678901234567890"]])
    assert ws["A2"].value == "12345678901234567890"
