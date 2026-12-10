"""
gmail_ack_listener.py — Stage 3 (revised): Watch Gmail for the
manually-forwarded GEP acknowledgment PDF and extract the real
acknowledged date automatically.

Real-world flow this matches:
1. Chevron notification PDF arrives in Yahoo (Stage 1 — already built).
   That PDF does NOT contain an acknowledgment date.
2. A human clicks through to the GEP portal and acknowledges the PO there.
   This step is NOT automatable — Chevron requires a real person to do it.
3. The human then manually exports/prints a NEW PDF from GEP — this one
   DOES contain the acknowledged date — and emails it to Gmail by hand.
4. THIS script watches that Gmail inbox, reads the new PDF, pulls out
   the PO number (same number as the original Yahoo PO) and the
   acknowledged date, matches it to the existing order, and stamps T1.

This does NOT replace the human action in step 2/3 — it just means
nobody has to remember to manually update a status afterward. The
acknowledged date comes straight from Chevron's own GEP export, which
is more reliable than a human-remembered timestamp.

Run this with:  python scripts/gmail_ack_listener.py

Note: Gmail needs an "App Password" the same way Yahoo did — generate
one from your Google Account > Security > 2-Step Verification > App passwords.
Regular Gmail login password will NOT work here.
"""

import gc
import os
import re
import sys
import time
import json
import base64
import email
from datetime import datetime
from pathlib import Path
from dotenv import load_dotenv
from imapclient import IMAPClient
import anthropic

from db import get_client, normalize_po_number, base_po_number
from pdf_extractor import extract_pdf_with_pdfplumber, save_extraction_result
import sync
from config import SPM_SENDER, WAREHOUSE_EMAIL, NLNG_PO_SENDER, FLEXITALLIC_SENDER, IMAP_TIMEOUT
from email_utils import decode_mime_words, get_email_body_text, is_already_processed, safe_filename
from imap_listener import (
    get_known_buyer_senders,
    extract_po_fields,
    save_attachments as save_po_attachments,
    upload_po_pdf,
    create_or_update_order,
    process_message as process_chevron_po_email,
)

# Windows' default console codepage (cp1252) can't encode the emoji and
# em-dash characters used in this script's status output, which would crash
# the listener the moment it hits a new email. Force UTF-8 on stdout/stderr.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

load_dotenv()

# supplier_po_parser's re-scan also reads SPM's "PURCHASE ORDER ... FLEXITALLIC"
# emails and Flexitallic's SO acknowledgements; for NLNG ones it finds nothing
# to do and leaves a 'rescan_checked_no_match' placeholder. That placeholder
# must not stop the NLNG readers below - it did, from Sep 2026, and no NLNG
# order was marked as ordered for three months.
NLNG_RETRY = ("rescan_checked_no_match",)
# An SO acknowledgement that came before its NLNG PO email was read finds no
# order; it is tried again on the re-scan, once the PO email has been read.
SO_RETRY = ("rescan_checked_no_match", "flexitallic_so_no_order")

_anthropic = None
def _get_claude():
    global _anthropic
    if _anthropic is None:
        _anthropic = anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])
    return _anthropic

ACK_PDF_DIR = Path(__file__).parent.parent / "data" / "ack_attachments"
ACK_PDF_DIR.mkdir(parents=True, exist_ok=True)
ACK_EXTRACTION_PROMPT = """You are reading a PDF attached to an email in a purchase-order
pipeline. It is USUALLY a Chevron purchase order exported from the GEP SMART supplier
portal — but not always, and this runs as a fallback after simpler parsing already failed,
which often means the document is not what was expected.

FIRST decide what the document actually is:

  gep_po               a Chevron GEP SMART purchase order export (the expected case)
  so_acknowledgement   a Flexitallic sales-order acknowledgement
  quotation            a price quotation or proforma invoice
  invoice              an invoice or waybill
  other                anything else, including unreadable scans

Only fill the fields below when document_kind is "gep_po". For anything else, set
document_kind, leave every other field null, and set confidence to "low". Returning nulls
for a document that is not a GEP purchase order is the correct answer — inventing a PO
number or an acknowledgement date from the wrong document stamps a real order with data
that never existed, and nothing downstream can tell afterwards that it was wrong.

Respond with ONLY valid JSON, no other text, no markdown fences:
{
  "document_kind": "<one of: gep_po | so_acknowledgement | quotation | invoice | other>",
  "po_number": "<Purchase Order Number EXACTLY as shown, INCLUDING any revision suffix like '-001'. A change order shows e.g. '0060792432 - 001' — return it as '0060792432-001'. A normal order is just digits, e.g. '0061440972'.>",
  "status": "<Status field value, e.g. 'Partner Acknowledged'>",
  "order_submitted_on": "<Order Submitted on date — YYYY-MM-DD format>",
  "supplier_acknowledged_on": "<Supplier Acknowledged on date — YYYY-MM-DD format, THIS IS CRITICAL, look for exact label 'Supplier Acknowledged on'>",
  "payment_terms": "<Payment Terms field value>",
  "po_destination": "<PO Destination field value>",
  "transportation": "<Transportation field value>",
  "requestor_name": "<Requestor Name from Purchaser Information section>",
  "requestor_email": "<Requestor Email from Purchaser Information section>",
  "ship_to": "<Ship To address>",
  "line_items": [
    {
      "line_no": "<Line No.>",
      "description": "<full Description text>",
      "item_number": "<Item Number>",
      "supplier_item_number": "<Supplier Item Number>",
      "quantity": <number>,
      "uom": "<Unit of Measure>",
      "required_delivery_date": "<YYYY-MM-DD>",
      "unit_price": <number or null>,
      "promised_date": "<YYYY-MM-DD or null>",
      "total": <number or null>
    }
  ],
  "confidence": "<high or low>"
}

Critical instructions:
- 'supplier_acknowledged_on' is the date the supplier clicked acknowledge in GEP — \
  it appears as a row labeled exactly 'Supplier Acknowledged on' in the order header table. \
  Do NOT confuse this with 'Order Submitted on' which is a different field.
- If 'Supplier Acknowledged on' is not present at all, return null for that field — \
  this means the PDF is the original unacknowledged version, not the GEP export.
- Extract digits only for po_number, no prefix text.
- All dates must be YYYY-MM-DD format.
"""


PO_ATTACHMENTS_DIR = Path(__file__).parent.parent / "data" / "po_attachments"
PO_ATTACHMENTS_DIR.mkdir(parents=True, exist_ok=True)

SO_ATTACHMENTS_DIR = Path(__file__).parent.parent / "data" / "so_attachments"
SO_ATTACHMENTS_DIR.mkdir(parents=True, exist_ok=True)


# ── NLNG PDF helpers ─────────────────────────────────────────────────────────

def _extract_nlng_attachment(msg: email.message.Message) -> bytes | None:
    """
    Return PDF bytes from the NLNG PO email attachment.
    Attachments arrive named 'part2.dat' but contain valid PDF bytes.
    Accepts any part whose bytes start with %PDF, or any .dat payload.
    """
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_maintype() == "multipart":
                continue
            payload = part.get_payload(decode=True)
            if payload and payload[:4] == b"%PDF":
                return payload
            fname = part.get_filename() or ""
            if fname.lower().endswith(".dat") and payload:
                return payload
    else:
        payload = msg.get_payload(decode=True)
        if payload and payload[:4] == b"%PDF":
            return payload
    return None


def _save_nlng_pdf(pdf_bytes: bytes, po_number: str) -> str:
    safe_po = re.sub(r"[^\w\-]", "_", po_number)
    path = PO_ATTACHMENTS_DIR / f"NLNG_{safe_po}.pdf"
    path.write_bytes(pdf_bytes)
    return str(path)


def _save_so_pdf(msg: email.message.Message, so_number: str) -> str | None:
    """Save the first PDF attachment from a Flexitallic SO email. Returns path or None."""
    for part in msg.walk():
        if part.get_content_type() != "application/pdf":
            continue
        payload = part.get_payload(decode=True)
        if not payload:
            continue
        safe_so = re.sub(r"[^\w\-]", "_", so_number)
        filename = safe_filename(part.get_filename() or "", fallback=f"SO_{safe_so}.pdf")
        path = SO_ATTACHMENTS_DIR / f"{safe_so}_{filename}"
        path.write_bytes(payload)
        return str(path)
    return None


def process_nlng_po_email(client_db, msg: email.message.Message,
                          message_id: str, sender: str, subject: str) -> None:
    """
    Process an NLNG PO email forwarded from enquiry@specialpipingltd.com into Gmail.
    Extracts the PDF attachment, parses it, upserts nlng_orders + line items.
    """
    from nlng_pdf_parser import parse_nlng_po_pdf

    email_date = sync.parse_email_date(msg)
    pdf_bytes = _extract_nlng_attachment(msg)

    if not pdf_bytes:
        print(f"⚠️  NLNG email has no PDF attachment: {subject}")
        client_db.table("processed_emails").upsert({
            "message_id": message_id, "sender": sender, "subject": subject,
            "processing_result": "nlng_no_pdf",
        }, on_conflict="message_id").execute()
        return

    fields = parse_nlng_po_pdf(pdf_bytes)
    parse_error = fields.get("_parse_error")

    if not fields.get("po_number"):
        m = sync.NLNG_PO_RE.search(subject)
        if m:
            fields["po_number"] = m.group(1)

    po_number = fields.get("po_number")
    if not po_number:
        print(f"⚠️  Could not extract NLNG PO number from: {subject}")
        client_db.table("processed_emails").upsert({
            "message_id": message_id, "sender": sender, "subject": subject,
            "processing_result": "nlng_no_po_number",
        }, on_conflict="message_id").execute()
        return

    variation_no = fields.get("variation_number", 0)
    pdf_path = _save_nlng_pdf(pdf_bytes, po_number)

    pdf_url = None
    try:
        from storage import upload_pdf
        pdf_url = upload_pdf(pdf_path, "nlng_po", po_number)
    except Exception as _e:
        print(f"  Warning: NLNG PO storage upload failed for {po_number}: {_e}")

    order_row = {k: v for k, v in {
        "po_number":                po_number,
        "variation_number":         variation_no,
        "document_date":            fields.get("document_date"),
        "notification_received_at": email_date,
        "required_delivery_date":   fields.get("required_delivery_date"),
        "delivery_terms":           fields.get("delivery_terms"),
        "delivery_address":         fields.get("delivery_address"),
        "net_value":                fields.get("net_value"),
        "currency":                 fields.get("currency", "USD"),
        "contact_name":             fields.get("contact_name"),
        "contact_email":            fields.get("contact_email"),
        "enquiry_number":           fields.get("enquiry_number"),
        "pdf_attachment_path":      pdf_path,
        "pdf_url":                  pdf_url,
    }.items() if v is not None}

    try:
        client_db.table("nlng_orders").upsert(
            order_row, on_conflict="po_number,variation_number"
        ).execute()
    except Exception as e:
        print(f"❌ NLNG upsert failed for {po_number}: {e}")
        raise

    order_res = (
        client_db.table("nlng_orders")
        .select("id").eq("po_number", po_number).eq("variation_number", variation_no)
        .execute()
    )
    if not order_res.data:
        print(f"❌ Could not find nlng_orders row after upsert for {po_number}")
        return
    order_id = order_res.data[0]["id"]

    # Advance status (sets notification_received for new orders; won't regress existing ones).
    sync.nlng_advance_status(client_db, order_id)

    # Replay any warehouse emails that arrived before this PO was processed.
    reconciled = sync.reconcile_nlng_po(po_number)
    if reconciled:
        print(f"  ↩️  Reconciled {reconciled} parked email(s) for NLNG {po_number}")

    line_items = fields.get("line_items", [])
    if line_items:
        client_db.table("nlng_order_line_items").delete().eq("nlng_order_id", order_id).execute()
        client_db.table("nlng_order_line_items").insert([{
            "nlng_order_id": order_id,
            "item_no":       item.get("item_no"),
            "mesc_code":     item.get("mesc_code"),
            "description":   item.get("description"),
            "quantity":      item.get("quantity"),
            "uom":           item.get("uom"),
            "unit_price":    item.get("unit_price"),
            "net_amount":    item.get("net_amount"),
            "int_article_no": item.get("int_article_no"),
            "delivery_date": item.get("delivery_date"),
        } for item in line_items]).execute()

    client_db.table("processed_emails").upsert({
        "message_id": message_id, "sender": sender, "subject": subject,
        "processing_result": "nlng_po_created",
        "raw_notes": f"NLNG PO {po_number} v{variation_no}"
                     + (f" | parse_error: {parse_error}" if parse_error else ""),
    }, on_conflict="message_id").execute()

    sync.upsert_email(
        message_id=message_id,
        nlng_order_id=order_id,
        direction="in",
        from_address=sender,
        to_address=decode_mime_words(msg.get("To", "")),
        subject=subject,
        body_text=get_email_body_text(msg),
        received_at=email_date,
        in_reply_to=msg.get("In-Reply-To"),
        thread_id=sync.email_thread_id(msg),
    )

    vlabel = f" (Variation {variation_no})" if variation_no else ""
    print(
        f"✅ NLNG PO {po_number}{vlabel} — "
        f"delivery {fields.get('required_delivery_date') or 'TBD'}, "
        f"${fields.get('net_value') or 0:,.2f} USD — "
        f"{len(line_items)} line item(s)"
        + (f" [parse warning: {parse_error}]" if parse_error else "")
    )


def connect_to_gmail() -> IMAPClient:
    """
    Open an IMAP connection to Gmail.

    IMPORTANT — this listener watches for the warehouse-ROUTING email, which
    SPM *sends* (from specialpiping@gmail.com to the warehouse). Sent mail does
    NOT appear in INBOX — it lives in Sent / All Mail. Searching INBOX here
    silently missed every routing email (the only reason 0061442579's self-CC
    copy showed up at all was that it was also addressed back to the sender).

    '[Gmail]/All Mail' is the one folder that contains BOTH sent and received
    mail, so it catches routing emails (sent) without losing anything.
    """
    host = os.environ.get("GMAIL_IMAP_HOST", "imap.gmail.com")
    port = int(os.environ.get("GMAIL_IMAP_PORT", 993))
    email_addr = os.environ["GMAIL_EMAIL"]
    app_password = os.environ["GMAIL_APP_PASSWORD"]
    folder = os.environ.get("GMAIL_ACK_FOLDER", "[Gmail]/All Mail")

    # timeout: without it a half-open socket blocks this thread forever, and
    # worker.py's is_alive() check cannot tell that apart from healthy work.
    client = IMAPClient(host, port=port, use_uid=True, ssl=True, timeout=IMAP_TIMEOUT)
    client.login(email_addr, app_password)
    client.select_folder(folder)
    return client


def save_and_overwrite_pdf(msg: email.message.Message, po_number: str) -> str | None:
    """
    Save the GEP-acknowledged PDF from the Gmail warehouse email.
    When multiple PDFs are attached, prefer the one whose filename
    contains the PO number — that's always the actual Chevron GEP PDF.
    Falls back to the first PDF found if no name match.
    """
    if not msg.is_multipart():
        return None

    all_pdfs = []
    for part in msg.walk():
        filename = part.get_filename()
        if not filename:
            continue
        filename = decode_mime_words(filename)
        if filename.lower().endswith(".pdf"):
            payload = part.get_payload(decode=True)
            if payload:
                all_pdfs.append((filename, payload))

    if not all_pdfs:
        return None

    # Prefer the PDF whose filename contains the PO number
    chosen_filename, chosen_payload = all_pdfs[0]
    for filename, payload in all_pdfs:
        if po_number in filename:
            chosen_filename = filename
            chosen_payload = payload
            break

    # Sender-supplied filename — never build a path from it directly.
    save_path = ACK_PDF_DIR / f"{po_number}_{safe_filename(chosen_filename)}"
    save_path.write_bytes(chosen_payload)
    return str(save_path)


def upload_ack_pdf(local_path: str, po_number: str) -> str | None:
    """Upload the ack PDF to Supabase Storage and return the public URL."""
    try:
        from storage import upload_pdf
        return upload_pdf(local_path, "ack", po_number)
    except Exception as e:
        print(f"  Warning: ack storage upload failed for {po_number}: {e}")
        return None


def extract_ack_info_with_claude(pdf_path: str) -> dict:
    client = _get_claude()
    pdf_bytes = Path(pdf_path).read_bytes()
    pdf_b64 = base64.standard_b64encode(pdf_bytes).decode("utf-8")
    del pdf_bytes  # free raw bytes before the network round-trip

    # Sonnet 5.5: a third cheaper than Sonnet 4.6. It thinks a little at low
    # effort, so max_tokens leaves room for that as well as the answer.
    message = client.messages.create(
        model="claude-sonnet-5-5",
        max_tokens=8000,
        output_config={"effort": "low"},
        messages=[
            {
                "role": "user",
                "content": [
                    {
                        "type": "document",
                        "source": {
                            "type": "base64",
                            "media_type": "application/pdf",
                            "data": pdf_b64,
                        },
                    },
                    {"type": "text", "text": ACK_EXTRACTION_PROMPT},
                ],
            }
        ],
    )

    # The answer is the text block; a thinking block can come before it.
    response_text = next((b.text for b in message.content if b.type == "text"), "").strip()

    if "```" in response_text:
        parts = response_text.split("```")
        for part in parts:
            part = part.strip()
            if part.startswith("json"):
                part = part[4:].strip()
            if part.startswith("{"):
                response_text = part
                break

    start = response_text.find("{")
    end = response_text.rfind("}") + 1
    if start != -1 and end > start:
        response_text = response_text[start:end]

    try:
        return json.loads(response_text)
    except json.JSONDecodeError as e:
        print(f"   ⚠️  JSON parse warning: {e}")
        print(f"   Raw response: {response_text[:200]}...")
        return {"po_number": None, "supplier_acknowledged_on": None}


def find_order_by_po_number(po_number: str) -> dict | None:
    """Look up the existing order created back in Stage 1 by PO number.

    Normalises the incoming value first (e.g. Claude may return
    '0060792432 - 001') so it matches the canonical stored form
    ('0060792432-001'), then orders by created_at so duplicates resolve
    deterministically to the earliest row."""
    client = get_client()
    po_number = normalize_po_number(po_number) or po_number
    result = (
        client.table("orders")
        .select("*")
        .eq("buyer_po_number", po_number)
        .order("created_at", desc=False)
        .execute()
    )
    return result.data[0] if result.data else None


def stamp_acknowledgment(order_id: str, acknowledged_date: str, ack_pdf_path: str) -> None:
    """
    Update the order with the real acknowledged date AND update the
    pdf_attachment_path to point to the Gmail version (the GEP export
    with the acknowledged date), replacing the original Yahoo PDF path.
    """
    client = get_client()
    client.table("orders").update(
        {
            "acknowledgment_status": "acknowledged",
            "acknowledged_at": acknowledged_date,
            "acknowledged_by": "GEP export (auto-detected)",
            "pdf_attachment_path": ack_pdf_path,
        }
    ).eq("id", order_id).execute()
    # Monotonic: never regress an order that's already further along.
    sync.advance_status(client, order_id, "acknowledged")


def get_recipients(msg: email.message.Message) -> list[str]:
    """Get all To + Cc recipients as a flat list of lowercase strings."""
    recipients = []
    for header in ("To", "Cc"):
        value = msg.get(header, "")
        if value:
            recipients.append(value.lower())
    return recipients


def _has_pdf_attachment(msg: email.message.Message) -> bool:
    for part in msg.walk():
        if part.get_content_maintype() == "multipart":
            continue
        payload = part.get_payload(decode=True)
        if payload and payload[:4] == b"%PDF":
            return True
    return False


def is_warehouse_routing_email(msg: email.message.Message, sender: str, subject: str) -> bool:
    """
    Detect the email where SPM forwards a PO to warehouse asking to check stock.
    Pattern: sent BY specialpiping@gmail.com, subject is either:
      - A bare Chevron PO number (006XXXXXXX) with optional Re:/Fwd: prefix
      - An NLNG PO subject ("PO No. 4200XXXXXXX") with optional Re:/Fwd: prefix

    Normally the warehouse is on To or Cc, and that is the strongest signal.
    But SPM sometimes sends the same mail TO THEMSELVES - body addressed
    "ATTN Warehouse/Mr. Ned", PO PDF attached, warehouse nowhere in the
    headers. PO 0061396997 sat in Gmail from 2 April like that and never
    became an order, even though Chevron never notified it either, so nothing
    else would ever have created it.

    So a self-addressed mail still counts when it carries the PO PDF: a bare
    PO-number subject plus an attached PDF from SPM's own address is a narrow
    enough shape to trust. Measured over 2026: 240 bare-PO-subject emails, 26
    not addressed to the warehouse, 12 of those with a PDF - and only 2 POs
    that nothing else had already captured.
    """
    if SPM_SENDER.lower() not in sender.lower():
        return False

    is_po_subject = (
        sync.is_bare_po_subject(subject) is not None
        or sync.is_nlng_po_subject(subject) is not None
    )
    if not is_po_subject:
        return False

    recipients = get_recipients(msg)
    if any(WAREHOUSE_EMAIL.lower() in r for r in recipients):
        return True

    # Not addressed to the warehouse - accept only with the PDF as corroboration.
    return _has_pdf_attachment(msg)


def is_nlng_so_to_warehouse(msg: email.message.Message, sender: str, subject: str) -> bool:
    """
    Detect SPM forwarding a Flexitallic SO to the warehouse.
    FROM specialpiping, TO warehouse, subject contains Flexitallic SO reference.
    """
    if SPM_SENDER.lower() not in sender.lower():
        return False
    recipients = get_recipients(msg)
    if not any(WAREHOUSE_EMAIL.lower() in r for r in recipients):
        return False
    return sync.is_flex_so_subject(subject) is not None


def is_spm_delivery_approval_subject(subject: str) -> bool:
    """
    Detect SPM-sent 'Request for Delivery Approval' emails.
    These may be addressed to NIGEC, the warehouse, or both — no recipient filter.

    "Request for Delivery Date Extension" looks similar but is about pushing back
    Chevron's deadline — NOT requesting physical dispatch. Exclude it explicitly.
    """
    if re.search(r'delivery\s+date|date\s+ext', subject, re.IGNORECASE):
        return False
    # `requested?` reads as "requeste" + optional "d", so it matched REQUESTED
    # but never REQUEST — the form actually used in practice. Same defect as
    # the sibling check in warehouse_reply_parser.
    return bool(re.search(r"request(?:ed)?\s+for\s+delivery", subject, re.IGNORECASE))


def process_nlng_spm_po_send(client_db, subject: str, email_date: str,
                              message_id: str, sender: str, msg=None) -> None:
    """
    Process an email where SPM sent a PO to Flexitallic.
    One email may cover multiple NLNG PO numbers (Format B subjects).
    Stamps spm_po_sent_at for each. Latest date always wins (date-guard).
    If msg is provided, the PDF attachment filename is checked first — it
    is more reliable than the subject when the email is part of a reply chain.
    """
    pairs = sync.is_nlng_spm_po_subject(subject)
    if not pairs:
        return
    # Determine effective SPM PO — attachment filename overrides subject for revisions
    attachment_spm_po = sync.spm_po_from_attachment(msg) if msg is not None else None
    base_spm_po = pairs[0][0]
    effective_spm_po = attachment_spm_po if attachment_spm_po else base_spm_po
    if attachment_spm_po and attachment_spm_po != base_spm_po:
        print(f"  ⚠️  subject has {base_spm_po} but PDF says {attachment_spm_po} — using PDF")
    # Collect all NLNG POs: from subject + from attachment filename (handles
    # the case where the PDF covers an order not named in the email subject)
    subject_nlng_pos = [nlng_po for _, nlng_po in pairs]
    attachment_nlng_pos = sync.nlng_pos_from_attachment(msg) if msg is not None else []
    all_nlng_pos = list(dict.fromkeys(subject_nlng_pos + attachment_nlng_pos))
    stamped_ids = []
    missing = []
    replacements = []
    for nlng_po in all_nlng_pos:
        order = sync.find_nlng_order_by_po(nlng_po)
        if not order:
            print(f"  ⚠️  SPM PO {effective_spm_po} sent to Flexitallic but NLNG order {nlng_po} not yet in DB")
            missing.append(f"{effective_spm_po}/{nlng_po}")
            continue
        if sync.nlng_is_replacement(order["id"], effective_spm_po):
            print(f"  🔁 NLNG {nlng_po} — SPM PO {effective_spm_po} is a replacement order; original kept")
            replacements.append(f"{effective_spm_po}/{nlng_po}")
            continue
        sync.stamp_nlng_spm_po(order["id"], effective_spm_po, email_date)
        stamped_ids.append(order["id"])
        print(f"  📋 NLNG {nlng_po} — SPM PO {effective_spm_po} sent to Flexitallic ({email_date[:10]})")
    result = ("nlng_spm_po_stamped" if stamped_ids
              else "nlng_spm_po_replacement" if replacements else "nlng_spm_po_no_order")
    notes = []
    if stamped_ids:
        notes.append(f"stamped {len(stamped_ids)} order(s)")
    if replacements:
        notes.append(f"replacement order, original kept: {', '.join(replacements)}")
    if missing:
        notes.append(f"missing: {', '.join(missing)}")
    client_db.table("processed_emails").upsert({
        "message_id": message_id, "sender": sender, "subject": subject,
        "processing_result": result,
        "raw_notes": "; ".join(notes),
    }, on_conflict="message_id").execute()

    if stamped_ids:
        to_addr = decode_mime_words(msg.get("To", "")) if msg is not None else None
        sync.upsert_email(
            message_id=message_id,
            nlng_order_id=stamped_ids[0],
            direction="out",
            from_address=sender,
            to_address=to_addr,
            subject=subject,
            body_text=get_email_body_text(msg) if msg is not None else None,
            received_at=email_date,
            in_reply_to=msg.get("In-Reply-To") if msg is not None else None,
            thread_id=sync.email_thread_id(msg) if msg is not None else None,
        )


def _spm_po_from_body(body: str) -> str | None:
    """Extract 'S.P.M.-3071' from Flexitallic email body text - either
    'S.P.M.-3071.-NLNG-...' or 'S.P.M-NLNG-3163-...'."""
    m = re.search(r"S\.P\.M\.?\s*-+\s*NLNG\s*-+\s*(\d{3,6})", body, re.IGNORECASE)
    if m:
        return f"S.P.M.-{m.group(1)}"
    m = re.search(r"S\.P\.M\.?\s*[-–.]\s*([\d.]+)", body, re.IGNORECASE)
    if not m:
        return None
    return f"S.P.M.-{m.group(1).rstrip('.')}"


def process_flexitallic_so(client_db, msg: email.message.Message,
                            subject: str, email_date: str,
                            message_id: str, sender: str,
                            body_text: str | None = None) -> None:
    """
    Process a Flexitallic SO acknowledgement email.
    The SPM PO number is in the email BODY ("Your PO number - S.P.M.-3071.-NLNG-4200."),
    not in the subject header. Falls back to NLNG PO search if SPM PO not found.
    """
    parsed = sync.is_flex_so_subject(subject)
    if not parsed:
        return
    so_number, spm_po = parsed

    # SPM PO not in subject — look in body
    if not spm_po and body_text:
        spm_po = _spm_po_from_body(body_text)

    orders = sync.find_all_nlng_orders_by_spm_po(spm_po) if spm_po else []

    # Last resort: NLNG PO number in body
    if not orders and body_text:
        nlng_m = sync.NLNG_PO_RE.search(body_text)
        if nlng_m:
            single = sync.find_nlng_order_by_po(nlng_m.group(1))
            # Not onto an order this SO's SPM PO only replaced part of.
            if single and not (spm_po and sync.nlng_is_replacement(single["id"], spm_po)):
                orders = [single]

    if not orders:
        # Not NLNG — Chevron or other order; skip silently unless spm_po was found
        if spm_po:
            print(f"  ⚠️  Flexitallic SO {so_number} (spm_po={spm_po}) — no matching NLNG order")
            client_db.table("processed_emails").upsert({
                "message_id": message_id, "sender": sender, "subject": subject,
                "processing_result": "flexitallic_so_no_order",
                "raw_notes": f"SO {so_number}, SPM PO {spm_po}",
            }, on_conflict="message_id").execute()
        return
    # Save, upload, and parse the SO PDF (same as Chevron — parse_so_pdf extracts dispatch dates)
    so_pdf_url = None
    promised_date = None
    try:
        so_pdf_path = _save_so_pdf(msg, so_number)
        if so_pdf_path:
            from storage import upload_pdf
            so_pdf_url = upload_pdf(so_pdf_path, "so", so_number)
            try:
                from supplier_po_parser import parse_so_pdf
                pdf_data = parse_so_pdf(so_pdf_path)
                line_items = pdf_data.get("line_items", [])
                dates = sorted(li["despatch_date"] for li in line_items if li.get("despatch_date"))
                if dates:
                    promised_date = dates[0]
                if line_items:
                    client_db.table("so_line_items").delete().eq("so_number", so_number).execute()
                    client_db.table("so_line_items").insert([{
                        "so_number":      so_number,
                        "line_no":        li.get("line_no"),
                        "item_number":    li.get("item_number"),
                        "despatch_date":  li.get("despatch_date"),
                        "qty":            li.get("qty"),
                        "uom":            li.get("uom"),
                        "unit_price":     li.get("unit_price"),
                        "extended_price": li.get("extended_price"),
                    } for li in line_items]).execute()
            except Exception as _pe:
                print(f"  Warning: SO PDF parse failed for {so_number}: {_pe}")
    except Exception as _e:
        print(f"  Warning: SO PDF save/upload failed for {so_number}: {_e}")

    po_names = ", ".join(o["po_number"] for o in orders)
    for order in orders:
        sync.stamp_nlng_so(order["id"], so_number, email_date, so_pdf_url=so_pdf_url,
                           promised_date=promised_date)
        print(f"  📦 NLNG {order['po_number']} — Flexitallic SO {so_number} received ({email_date[:10]})")
    client_db.table("processed_emails").upsert({
        "message_id": message_id, "sender": sender, "subject": subject,
        "processing_result": "flexitallic_so_stamped",
        "raw_notes": f"SO {so_number} for NLNG {po_names}",
    }, on_conflict="message_id").execute()

    sync.upsert_email(
        message_id=message_id,
        nlng_order_id=orders[0]["id"],
        direction="in",
        from_address=sender,
        to_address=decode_mime_words(msg.get("To", "")),
        subject=subject,
        body_text=body_text,
        received_at=email_date,
        in_reply_to=msg.get("In-Reply-To"),
        thread_id=sync.email_thread_id(msg),
    )


def process_spm_delivery_approval(client_db, msg: email.message.Message,
                                   subject: str, email_date: str,
                                   message_id: str, sender: str) -> None:
    """
    Process an SPM-sent 'Request for Delivery Approval' email.
    Stamps delivery_requested_at (first write only) for every Chevron PO found
    in the subject and body.  Recipients are not checked — emails may go to
    NIGEC, the warehouse, or both.
    """
    body_text = get_email_body_text(msg)
    all_text = subject + " " + body_text
    po_numbers = sync.extract_all_po_numbers(all_text)

    if not po_numbers:
        client_db.table("processed_emails").upsert({
            "message_id": message_id, "sender": sender, "subject": subject,
            "processing_result": "delivery_approval_no_po",
            "raw_notes": "SPM delivery approval but no PO numbers found",
        }, on_conflict="message_id").execute()
        print(f"⚠️  SPM delivery approval with no PO numbers: '{subject[:60]}'")
        return

    stamped = 0
    first_order_id = None
    for po in po_numbers:
        order = find_order_by_po_number(po)
        if not order:
            continue
        get_client().table("orders").update({
            "delivery_requested_at": email_date,
        }).eq("id", order["id"]).is_("delivery_requested_at", "null").execute()
        sync.advance_status(get_client(), order["id"], "delivery_requested")
        if first_order_id is None:
            first_order_id = order["id"]
        stamped += 1

    client_db.table("processed_emails").upsert({
        "message_id": message_id, "sender": sender, "subject": subject,
        "processing_result": "delivery_requested",
        "raw_notes": (
            f"SPM delivery approval: {len(po_numbers)} PO(s) found, "
            f"{stamped} order(s) stamped delivery_requested"
        ),
    }, on_conflict="message_id").execute()

    sync.upsert_email(
        message_id=message_id,
        order_id=first_order_id,
        direction="out",
        from_address=sender,
        to_address=decode_mime_words(msg.get("To", "")),
        subject=subject,
        body_text=body_text,
        received_at=email_date,
        in_reply_to=msg.get("In-Reply-To"),
        thread_id=sync.email_thread_id(msg),
    )

    print(f"📋 SPM delivery approval {email_date[:10]}: "
          f"{stamped}/{len(po_numbers)} PO(s) → delivery_requested")


def _create_order_from_pdf(
    client_db, po_number: str, plumber_data: dict, email_date: str, pdf_path: str | None
) -> str | None:
    """
    Create an orders row from pdfplumber-extracted data (Yahoo fallback).
    Called when a warehouse routing email arrives in Gmail but Yahoo never
    received the original GEP notification. No Anthropic credits used.
    Returns the order_id on success, None if buyer lookup fails.
    """
    buyers = client_db.table("buyers").select("id,notification_email_sender").execute()
    buyer_id = None
    for b in (buyers.data or []):
        sender = (b.get("notification_email_sender") or "").lower()
        if "chevron" in sender or "cnl" in sender:
            buyer_id = b["id"]
            break
    if not buyer_id:
        print(f"  ⚠️  No Chevron buyer in DB — cannot create order for PO {po_number}")
        return None

    base_po = base_po_number(po_number) or po_number
    is_change_order = po_number != base_po

    # Race-condition guard / change-order update
    existing = client_db.table("orders").select("id").eq("buyer_po_number", base_po).execute()
    if existing.data:
        order_id = existing.data[0]["id"]
        if is_change_order and pdf_path:
            # New revision PDF arrived — upload it, refresh the stored path, and
            # clear extraction so the extractor loop re-derives RDD/dates from
            # the updated document (same logic as imap_listener change-order path).
            _co_url = None
            try:
                from storage import upload_pdf
                _co_url = upload_pdf(pdf_path, "ack", base_po)
            except Exception as _ue:
                print(f"  Warning: change-order PDF upload failed for {po_number}: {_ue}")
            upd = {"extraction_raw": None}
            if pdf_path:
                upd["pdf_attachment_path"] = pdf_path
            if _co_url:
                upd["ack_pdf_url"] = _co_url
            client_db.table("orders").update(upd).eq("id", order_id).execute()
            try:
                save_extraction_result(order_id, plumber_data)
                print(f"  📋 Change order {po_number} → {base_po}: PDF refreshed, Stage-2 re-extracted")
            except Exception as _se:
                print(f"  ⚠️  save_extraction_result failed for change order {po_number}: {_se}")
        return order_id

    # Upload PDF to Supabase Storage so it survives server restarts.
    # In the fallback case this is the acknowledged GEP PDF — store under "ack/".
    _pdf_url = None
    if pdf_path:
        try:
            from storage import upload_pdf
            _pdf_url = upload_pdf(pdf_path, "ack", base_po)
        except Exception as _ue:
            print(f"  Warning: PDF storage upload failed for {base_po}: {_ue}")

    insert_row = {k: v for k, v in {
        "buyer_id":                 buyer_id,
        "buyer_po_number":          base_po,
        "notification_received_at": plumber_data.get("order_submitted_on") or email_date,
        "pdf_attachment_path":      pdf_path,
        "pdf_url":                  _pdf_url,
        "ack_pdf_url":              _pdf_url,
        "acknowledgment_status":    "pending",
        "overall_status":           "pending_acknowledgment",
        "po_amount":                plumber_data.get("net_total"),
        "po_currency":              plumber_data.get("currency") or "USD",
    }.items() if v is not None}

    try:
        res = client_db.table("orders").insert(insert_row).execute()
        order_id = res.data[0]["id"]
        print(f"  📝 PO {base_po} order created from PDF (Yahoo fallback) — no Anthropic credits used")
        # Populate all Stage-2 columns immediately (description, product_line,
        # rdd, payment_terms, requestor, line_items, etc.) so the order is as
        # complete as if Yahoo + pdf_extractor had both run normally.
        try:
            save_extraction_result(order_id, plumber_data)
            print(f"  📋 Stage-2 fields + line items saved from pdfplumber")
        except Exception as _se:
            print(f"  ⚠️  save_extraction_result failed (non-fatal): {_se}")
        return order_id
    except Exception as e:
        if "23505" in str(e) or "duplicate key" in str(e).lower():
            again = client_db.table("orders").select("id").eq("buyer_po_number", base_po).execute()
            return again.data[0]["id"] if again.data else None
        print(f"  ❌ Failed to create order for {po_number}: {e}")
        return None


def stamp_sent_to_warehouse(order_id: str, email_date: str, body_text: str = None) -> None:
    """Stamp when the PO was actually sent to warehouse — use real email date."""
    client = get_client()
    update = {
        "sent_to_warehouse_at": email_date,
        "warehouse_routing_raw": body_text.strip() if body_text else None,
    }
    client.table("orders").update(update).eq("id", order_id).execute()
    # Monotonic: a re-processed routing email must not regress a later stage.
    sync.advance_status(client, order_id, "awaiting_warehouse_stock_check")

def process_message(client_db, msg_data: dict) -> None:
    """
    Process a single email from Gmail.

    IMPORTANT — the real-world flow (corrected): when SPM acknowledges a PO
    on the GEP portal, they download the GEP replica PDF (which DOES carry the
    'Supplier Acknowledged on' date) and email it to the warehouse. So the
    warehouse-routing email and the acknowledgment PDF are the SAME email,
    not two separate ones.

    This function does BOTH things on a single email when they apply.

    Acknowledgment is stamped BEFORE the warehouse stamp so the final
    overall_status reflects the later stage (awaiting_warehouse_stock_check)
    rather than regressing to 'acknowledged'.
    """
    raw_email = msg_data[b"RFC822"]
    msg = email.message_from_bytes(raw_email)

    message_id = msg.get("Message-ID", "")
    if not message_id:
        message_id = f"{msg.get('From')}-{msg.get('Date')}-{msg.get('Subject')}"

    if is_already_processed(message_id):
        return

    subject = decode_mime_words(msg.get("Subject", ""))
    sender = decode_mime_words(msg.get("From", ""))
    email_date = sync.parse_email_date(msg)

    notes: list[str] = []
    matched_order_id = None
    nlng_matched_order_id = None
    result = "no_match"

    # ------------------------------------------------------------
    # Is this the warehouse-routing email? Compute ONCE, up front.
    # Because we now search '[Gmail]/All Mail' (to catch SENT routing
    # emails), the result set includes every RFQ, bid and quote SPM has
    # ever sent. Running Claude PDF extraction on all of those would be
    # slow and burn API credits for no reason. The routing email and the
    # GEP ack PDF are the SAME email, so we only do the expensive Claude
    # extraction when this is genuinely a routing email.
    # ------------------------------------------------------------
    is_routing = is_warehouse_routing_email(msg, sender, subject)
    routing_body = get_email_body_text(msg).strip() if is_routing else None
    ack_info = None  # set by Claude in Part A; stays None if no PDF / Claude fails

    # ------------------------------------------------------------
    # Part A — acknowledgment PDF extraction.
    # The GEP replica PDF (with the acknowledged date) is attached to the
    # routing email, so we only attempt Claude extraction for routing emails.
    # ------------------------------------------------------------
    po_match_subject = re.search(r"(\d{8,12})", subject)
    po_hint = po_match_subject.group(1) if po_match_subject else f"unknown_{int(time.time())}"
    pdf_path = save_and_overwrite_pdf(msg, po_hint) if is_routing else None

    # Populated by pdfplumber in Part A; reused in Part B to create the order
    # without burning Anthropic credits (Yahoo fallback).
    _plumber_data = None

    if pdf_path:
        # ── Step 1: pdfplumber (free, no API credits) ────────────────────────
        try:
            _pr = extract_pdf_with_pdfplumber(pdf_path)
            _plumber_data = None if "error" in _pr else _pr
        except Exception as _pe:
            _plumber_data = None
            print(f"   ⚠️  pdfplumber failed on {subject}: {_pe}")

        _ack_date_plumber = _plumber_data.get("supplier_acknowledged_on") if _plumber_data else None

        if _ack_date_plumber:
            # pdfplumber extracted the ack date — stamp directly, no Anthropic needed
            order = find_order_by_po_number(po_hint)
            if order:
                stamp_acknowledgment(order["id"], _ack_date_plumber, pdf_path)
                matched_order_id = order["id"]
                result = "created_order"
                notes.append(f"Acknowledged on {_ack_date_plumber} (pdfplumber)")
                print(f"✅ PO {po_hint} acknowledgment confirmed via pdfplumber — {_ack_date_plumber}")
                ack_url = upload_ack_pdf(pdf_path, po_hint)
                if ack_url:
                    get_client().table("orders").update({"ack_pdf_url": ack_url}).eq("id", order["id"]).execute()
            # else: no order yet — Part B will create it using _plumber_data
        else:
            # ── Step 2: pdfplumber found no ack date — Anthropic as fallback ─
            # Upload PDF first so ack_pdf_extractor can retry asynchronously
            # if Anthropic also fails.
            _ack_order = find_order_by_po_number(po_hint)
            if _ack_order and not _ack_order.get("acknowledged_at"):
                _ack_url = upload_ack_pdf(pdf_path, po_hint)
                if _ack_url:
                    get_client().table("orders").update({
                        "ack_pdf_url": _ack_url,
                        "pending_ack_extraction": True,
                    }).eq("id", _ack_order["id"]).execute()

            try:
                ack_info = extract_ack_info_with_claude(pdf_path)
            except Exception as e:
                ack_info = None
                notes.append(f"Anthropic fallback failed (non-fatal): {e}")
                print(f"⚠️  Anthropic unavailable for {subject} — ack_pdf_extractor will retry via pdfplumber.")

            # Trust the reading only if it is reading the right document. This
            # path stamps acknowledged_at on a real order, and a date taken from
            # a quotation or an SO acknowledgement is indistinguishable from a
            # correct one once written.
            _kind = (ack_info or {}).get("document_kind")
            if ack_info and _kind and _kind != "gep_po":
                notes.append(f"PDF is a {_kind}, not a GEP purchase order — not stamping")
                print(f"   ⏭️  Attachment on '{subject[:44]}' reads as a {_kind}, "
                      f"not a GEP PO — skipping acknowledgement extraction")
                ack_info = None

            if ack_info:
                po_number = ack_info.get("po_number") or po_hint
                ack_date = ack_info.get("supplier_acknowledged_on")

                if not po_number:
                    notes.append("PDF present but no PO number could be extracted from it")
                    print(f"⚠️  Could not find a PO number in PDF from email: {subject}")
                else:
                    order = find_order_by_po_number(po_number)
                    if not order:
                        notes.append(
                            f"PO {po_number} found in PDF but no matching order exists "
                            f"(may not be a GEP ack PDF, or Stage 1 hasn't processed it yet)"
                        )
                        print(f"ℹ️  PO {po_number} in PDF '{subject}' but no matching order yet — skipped.")
                    elif not ack_date:
                        matched_order_id = order["id"]
                        result = "skipped"
                        notes.append(
                            f"PO {po_number} matched but PDF has no "
                            f"'Supplier Acknowledged on' date — not the GEP export."
                        )
                        print(f"ℹ️  PO {po_number} PDF has no acknowledged date — skipped (not the GEP export).")
                    else:
                        stamp_acknowledgment(order["id"], ack_date, pdf_path)
                        matched_order_id = order["id"]
                        result = "created_order"
                        notes.append(f"Acknowledged on {ack_date} (Anthropic fallback)")
                        print(f"✅ PO {po_number} acknowledgment confirmed via Anthropic — {ack_date}")
                        ack_url = upload_ack_pdf(pdf_path, po_number)
                        if ack_url:
                            get_client().table("orders").update({"ack_pdf_url": ack_url}).eq("id", order["id"]).execute()

    # ------------------------------------------------------------
    # Part B — warehouse-routing detection.
    # Business rule: if the PO has been sent to warehouse, it has
    # already been acknowledged in the GEP portal. This is the
    # trigger to stamp acknowledgment status even when Claude isn't
    # available to extract the exact acknowledged_at date.
    # Runs AFTER the ack stamp so final status is not regressed.
    # ------------------------------------------------------------
    if is_routing:
        # ── NLNG routing email ────────────────────────────────────────────────
        nlng_po = sync.is_nlng_po_subject(subject)
        if nlng_po:
            nlng_order = sync.find_nlng_order_by_po(nlng_po)
            if nlng_order:
                sync.stamp_nlng_sent_to_warehouse(nlng_order["id"], email_date, routing_body)
                nlng_matched_order_id = nlng_order["id"]
                result = "created_order"
                notes.append(f"NLNG warehouse routing stamped for PO {nlng_po}")
                print(f"📤 NLNG PO {nlng_po} sent to warehouse for stock check.")
            else:
                # No NLNG order yet. NLNG's own PO email is supposed to arrive
                # from enquiry@specialpipingltd.com and create it, but that
                # does not always happen — 4200094401 was routed to the
                # warehouse on 2026-09-08 and never became an order at all.
                #
                # SPM's routing email carries the same PO PDF, so build the
                # order from that instead of parking and hoping. This mirrors
                # _create_order_from_pdf on the Chevron side.
                created = False
                if _extract_nlng_attachment(msg):
                    try:
                        process_nlng_po_email(client_db, msg, message_id, sender, subject)
                        nlng_order = sync.find_nlng_order_by_po(nlng_po)
                        created = nlng_order is not None
                    except Exception as exc:
                        print(f"  ⚠️ [warn] NLNG fallback creation failed for {nlng_po}: {exc}")

                if created:
                    sync.stamp_nlng_sent_to_warehouse(nlng_order["id"], email_date, routing_body)
                    nlng_matched_order_id = nlng_order["id"]
                    result = "created_order"
                    notes.append(f"NLNG order created from routing email PDF for PO {nlng_po}")
                    print(f"🆕 NLNG PO {nlng_po} created from warehouse routing email "
                          f"(NLNG PO email never arrived).")
                else:
                    # No usable PDF — park and wait for the PO email after all.
                    sync.park_email(
                        message_id=message_id,
                        kind="nlng_warehouse_routing",
                        po_number=nlng_po,
                        sender=sender,
                        subject=subject,
                        email_date=email_date,
                        pdf_path=None,
                        body_text=routing_body,
                        needs_claude=False,
                    )
                    result = "parked"
                    notes.append(f"NLNG routing parked for PO {nlng_po} (order not yet created)")
                    print(f"🅿️  NLNG PO {nlng_po} routing parked — will link when PO email arrives.")

        else:
            # ── Chevron routing email ─────────────────────────────────────────
            # Collect PO numbers from BOTH the subject and the PDF attachment —
            # always merge both sources so nothing is skipped when the PO only
            # appears in one of them.
            subject_pos = sync.extract_all_po_numbers(subject)
            attachment_pos = sync.chevron_pos_from_attachment(msg)
            all_chevron_pos = list(dict.fromkeys(subject_pos + attachment_pos))
            for po_number in all_chevron_pos:
                order = find_order_by_po_number(po_number)
                if order:
                    # Acknowledgment is implied by warehouse routing.
                    # Only skip if already acknowledged by PDF extraction above.
                    if order.get("acknowledgment_status") != "acknowledged":
                        client = get_client()
                        client.table("orders").update(
                            {
                                "acknowledgment_status": "acknowledged",
                                "acknowledged_by": "warehouse routing (auto-detected)",
                                # acknowledged_at left null — requires Claude PDF extraction
                            }
                        ).eq("id", order["id"]).execute()

                    stamp_sent_to_warehouse(order["id"], email_date, routing_body)
                    matched_order_id = order["id"]
                    result = "created_order"
                    notes.append(f"Warehouse routing email — sent_to_warehouse stamped for PO {po_number}")
                    print(f"📤 PO {po_number} sent to warehouse for stock check.")
                else:
                    # No order found — could be a timing race OR Yahoo is down.
                    # If pdfplumber already read the PDF, create the order now
                    # without burning Anthropic credits (Yahoo fallback path).
                    _fallback_id = None
                    if _plumber_data:
                        _fallback_id = _create_order_from_pdf(
                            client_db, po_number, _plumber_data, email_date, pdf_path
                        )

                    if _fallback_id:
                        # Stamp ack date if pdfplumber found one; otherwise flag
                        # for async pickup by ack_pdf_extractor.
                        _fb_ack_date = _plumber_data.get("supplier_acknowledged_on")
                        if _fb_ack_date:
                            stamp_acknowledgment(_fallback_id, _fb_ack_date, pdf_path)
                            print(f"  ✅ PO {po_number} ack date stamped ({_fb_ack_date}) from pdfplumber")
                        else:
                            _ack_url2 = upload_ack_pdf(pdf_path, po_number) if pdf_path else None
                            if _ack_url2:
                                get_client().table("orders").update({
                                    "ack_pdf_url": _ack_url2,
                                    "pending_ack_extraction": True,
                                }).eq("id", _fallback_id).execute()

                        # Reconcile any other parked emails for this PO
                        _base = base_po_number(po_number) or po_number
                        _reconciled = sync.reconcile_po(_base)
                        if _reconciled:
                            print(f"  🔗 Reconciled {_reconciled} parked email(s) for PO {po_number}")

                        matched_order_id = _fallback_id
                        result = "created_order"
                        notes.append(f"Order created from PDF (Yahoo fallback) for PO {po_number}")
                        stamp_sent_to_warehouse(_fallback_id, email_date, routing_body)
                        print(f"📤 PO {po_number} sent to warehouse for stock check (Yahoo fallback).")
                    else:
                        # No PDF data available — park and wait for Yahoo to catch up
                        sync.park_email(
                            message_id=message_id,
                            kind="warehouse_routing",
                            po_number=po_number,
                            sender=sender,
                            subject=subject,
                            email_date=email_date,
                            pdf_path=pdf_path,
                            body_text=routing_body,
                            needs_claude=False,
                        )
                        result = "parked"
                        notes.append(f"Warehouse routing email parked for PO {po_number} (order not created yet)")
                        print(f"🅿️  PO {po_number} routing email parked — will link when its PO notification arrives.")

    # ------------------------------------------------------------
    # Part C — NLNG SO forwarded to warehouse.
    # SPM receives the Flexitallic SO and forwards it to warehouse.
    # Subject is "Fwd: Flexitallic Sales Acknowledgement for SO714770…"
    # Does NOT hit Part B's is_routing check (subject is not a bare PO).
    # ------------------------------------------------------------
    if not is_routing and is_nlng_so_to_warehouse(msg, sender, subject):
        so_result = sync.is_flex_so_subject(subject)
        if so_result:
            so_number, spm_po = so_result
            nlng_orders = sync.find_all_nlng_orders_by_spm_po(spm_po) if spm_po else []
            if nlng_orders:
                for nlng_order in nlng_orders:
                    sync.stamp_nlng_so_to_warehouse(nlng_order["id"], email_date, so_number=so_number)
                    print(f"  📤 NLNG {nlng_order['po_number']} — SO {so_number} forwarded to warehouse ({email_date[:10]})")
                result = "created_order"
                po_names = ", ".join(o["po_number"] for o in nlng_orders)
                notes.append(f"NLNG SO {so_number} forwarded to warehouse for {po_names}")
            else:
                notes.append(f"SO {so_number} to warehouse — no NLNG order found, parked (spm_po={spm_po})")
                print(f"  ⚠️  SO {so_number} forwarded to warehouse but no matching NLNG order")
                if spm_po:
                    sync.park_email(
                        message_id=message_id,
                        kind="nlng_so_to_warehouse",
                        po_number=spm_po,
                        sender=sender,
                        subject=subject,
                        email_date=email_date,
                    )
                    print(f"  🅿️  Parked nlng_so_to_warehouse for spm_po={spm_po}")

    # ------------------------------------------------------------
    # Nothing relevant at all.
    # ------------------------------------------------------------
    if not pdf_path and not notes:
        notes.append("No PDF attachment found, not a warehouse routing email")

    # ------------------------------------------------------------
    # Single processed_emails insert (unique on message_id).
    # ------------------------------------------------------------
    client_db.table("processed_emails").upsert(
        {
            "message_id": message_id,
            "sender": sender,
            "subject": subject,
            "matched_order_id": matched_order_id,
            "processing_result": result,
            "raw_notes": " | ".join(notes) if notes else None,
        }
    , on_conflict="message_id").execute()

    if matched_order_id or nlng_matched_order_id:
        direction = "out" if is_routing else "in"
        sync.upsert_email(
            message_id=message_id,
            order_id=matched_order_id,
            nlng_order_id=nlng_matched_order_id,
            direction=direction,
            from_address=sender,
            to_address=decode_mime_words(msg.get("To", "")),
            subject=subject,
            body_text=routing_body or get_email_body_text(msg),
            received_at=email_date,
            in_reply_to=msg.get("In-Reply-To"),
            thread_id=sync.email_thread_id(msg),
        )


def check_inbox_once() -> None:
    """Run a single pass: connect, check for relevant mail, disconnect."""
    print("   Checking Gmail inbox for warehouse routing emails...", end="", flush=True)
    client_db = get_client()
    imap = connect_to_gmail()

    try:
        # Cursor-based: process every routing email newer than our last UID,
        # exactly once. Search is FROM specialpiping TO warehouse in
        # '[Gmail]/All Mail' (routing emails are SENT, never in INBOX).
        # is_warehouse_routing_email() still does the final precise check.
        folder = os.environ.get("GMAIL_ACK_FOLDER", "[Gmail]/All Mail")
        new_ids, uidvalidity = sync.new_uids_since_cursor(
            imap, "gmail", folder,
            ["FROM", "specialpiping@gmail.com", "TO", "spmwarehouse22@gmail.com"],
        )

        if not new_ids:
            print(" (no new routing emails)")
        else:
            print(f" {len(new_ids)} new to check...")
        highest_done = sync.get_cursor("gmail", folder)["last_uid"]

        # Pre-filter by SUBJECT using ONE batched ENVELOPE fetch per chunk.
        # Routing-email subjects are the bare Chevron PO number (006#######),
        # so we only download the heavy RFC822 body for those. The cursor
        # guarantees forward-only progress, so we don't need a per-email
        # processed_emails query during backfill (process_message still
        # dedups by Message-ID as a safety net).
        ENV_BATCH = 500
        for i in range(0, len(new_ids), ENV_BATCH):
            chunk = new_ids[i : i + ENV_BATCH]
            envelopes = imap.fetch(chunk, ["ENVELOPE", "INTERNALDATE"])

            for uid in chunk:
                env = envelopes.get(uid, {}).get(b"ENVELOPE")
                subj = ""
                if env and env.subject:
                    subj = env.subject.decode("utf-8", errors="ignore")

                # Cheap subject gate: a routing email's subject is a bare Chevron
                # PO number, an NLNG PO subject, OR a Flexitallic SO forward
                # ("Fwd: Flexitallic Sales Acknowledgement for SO…").
                # is_warehouse_routing_email() and is_nlng_so_to_warehouse() do
                # the final strict checks inside process_message.
                if sync.is_bare_po_subject(subj) or sync.is_nlng_po_subject(subj) or sync.is_flex_so_subject(subj):
                    print(f"   📥 Routing candidate (UID {uid}) — {subj!r}. Fetching...")
                    msg_data = imap.fetch([uid], ["RFC822"])
                    if uid in msg_data:
                        # Isolate each message — an error here would otherwise
                        # abort the five later sections of this same poll cycle
                        # (NLNG arrivals, SPM sends, delivery approvals,
                        # Flexitallic SOs, Chevron GEP) for no related reason.
                        try:
                            process_message(client_db, msg_data[uid])
                        except Exception as exc:
                            sync.record_processing_failure(
                                msg_data[uid], exc, source="gmail_ack_listener routing"
                            )

            # Only advance the cursor past UIDs old enough that Gmail's search
            # index has definitely caught up on them (see sync.safe_cursor_uid).
            safe_uid = sync.safe_cursor_uid(envelopes, chunk)
            if safe_uid is not None:
                highest_done = max(highest_done, safe_uid)
                sync.set_cursor("gmail", folder, highest_done, uidvalidity)
            print(f"   ...processed {min(i + ENV_BATCH, len(new_ids))}/{len(new_ids)}")

        # ── NLNG PO arrival emails ────────────────────────────────────────────
        # NLNG POs come from enquiry@specialpipingltd.com (webmail forwards them
        # into Gmail). Subject format: "PO No. 4200083212" or "Fwd: PO No. ..."
        # Uses a separate cursor so it advances independently of routing emails.
        print("   Checking Gmail for NLNG PO arrivals...", end="", flush=True)
        nlng_folder = "[Gmail]/All Mail"
        nlng_new_ids, nlng_uidvalidity = sync.new_uids_since_cursor(
            imap, "gmail_nlng", nlng_folder,
            ["FROM", NLNG_PO_SENDER],
        )

        if not nlng_new_ids:
            print(" (none)")
        else:
            print(f" {len(nlng_new_ids)} new to check...")
            nlng_highest = sync.get_cursor("gmail_nlng", nlng_folder)["last_uid"]

            for i in range(0, len(nlng_new_ids), ENV_BATCH):
                chunk = nlng_new_ids[i : i + ENV_BATCH]
                envelopes = imap.fetch(chunk, ["ENVELOPE", "INTERNALDATE"])

                for uid in chunk:
                    env = envelopes.get(uid, {}).get(b"ENVELOPE")
                    subj = ""
                    if env and env.subject:
                        subj = env.subject.decode("utf-8", errors="ignore")

                    # Only download emails whose subject is an NLNG PO subject
                    if sync.is_nlng_po_subject(subj):
                        print(f"   📥 NLNG PO candidate (UID {uid}) — {subj!r}. Fetching...")
                        msg_data = imap.fetch([uid], ["RFC822"])
                        raw = msg_data.get(uid)
                        if raw:
                            raw_email = raw[b"RFC822"]
                            msg_obj = email.message_from_bytes(raw_email)
                            msg_id = msg_obj.get("Message-ID", "")
                            if not msg_id:
                                msg_id = f"{msg_obj.get('From')}-{msg_obj.get('Date')}-{msg_obj.get('Subject')}"
                            sender_val = decode_mime_words(msg_obj.get("From", ""))
                            subj_val = decode_mime_words(msg_obj.get("Subject", ""))
                            # Dedup check
                            dup = (
                                client_db.table("processed_emails")
                                .select("id").eq("message_id", msg_id).execute()
                            )
                            if not dup.data:
                                process_nlng_po_email(client_db, msg_obj, msg_id, sender_val, subj_val)

                safe_uid = sync.safe_cursor_uid(envelopes, chunk)
                if safe_uid is not None:
                    nlng_highest = max(nlng_highest, safe_uid)
                    sync.set_cursor("gmail_nlng", nlng_folder, nlng_highest, nlng_uidvalidity)
                print(f"   ...checked {min(i + ENV_BATCH, len(nlng_new_ids))}/{len(nlng_new_ids)} NLNG")

        # ── NLNG SPM PO sends to Flexitallic ─────────────────────────────────
        # Subject: "PURCHASE ORDER-S.P.M. - 3071.-NLNG-4200083212- FLEXITALLIC"
        # FROM specialpiping TO Flexitallic connector (NOT to warehouse).
        # These are SENT emails so they live in [Gmail]/All Mail.
        print("   Checking Gmail for NLNG SPM PO sends to Flexitallic...", end="", flush=True)
        imap.select_folder("[Gmail]/All Mail")
        spm_folder = "[Gmail]/All Mail"
        # "FLEXITAL" not "FLEXITALLIC" — SPM has sent real emails with the
        # typo "FLEXITALIC" (one L). An exact-phrase IMAP SUBJECT search on
        # the full word would silently drop those. "FLEXITAL" is a substring
        # of both spellings and far less likely to be typoed away entirely.
        spm_new_ids, spm_uidvalidity = sync.new_uids_since_cursor(
            imap, "gmail_nlng_flexsend", spm_folder,
            ["FROM", SPM_SENDER, "SUBJECT", "FLEXITAL"],
        )
        if not spm_new_ids:
            print(" (none)")
        else:
            print(f" {len(spm_new_ids)} new to check...")
            spm_highest = sync.get_cursor("gmail_nlng_flexsend", spm_folder)["last_uid"]
            for i in range(0, len(spm_new_ids), ENV_BATCH):
                chunk = spm_new_ids[i:i + ENV_BATCH]
                envelopes = imap.fetch(chunk, ["ENVELOPE", "INTERNALDATE"])
                for uid in chunk:
                    env = envelopes.get(uid, {}).get(b"ENVELOPE")
                    subj = env.subject.decode("utf-8", errors="ignore") if (env and env.subject) else ""
                    if sync.is_nlng_spm_po_subject(subj):
                        print(f"   📥 SPM→Flexitallic PO (UID {uid}) — {subj!r}. Fetching...")
                        raw_map = imap.fetch([uid], ["RFC822"])
                        raw = raw_map.get(uid)
                        if raw:
                            msg_obj = email.message_from_bytes(raw[b"RFC822"])
                            msg_id = msg_obj.get("Message-ID", "") or \
                                     f"{msg_obj.get('From')}-{msg_obj.get('Date')}-flexsend"
                            if not is_already_processed(msg_id, retry=NLNG_RETRY):
                                process_nlng_spm_po_send(
                                    client_db,
                                    decode_mime_words(msg_obj.get("Subject", "")),
                                    sync.parse_email_date(msg_obj),
                                    msg_id,
                                    decode_mime_words(msg_obj.get("From", "")),
                                    msg=msg_obj,
                                )
                safe_uid = sync.safe_cursor_uid(envelopes, chunk)
                if safe_uid is not None:
                    spm_highest = max(spm_highest, safe_uid)
                    sync.set_cursor("gmail_nlng_flexsend", spm_folder, spm_highest, spm_uidvalidity)
                print(f"   ...checked {min(i + ENV_BATCH, len(spm_new_ids))}/{len(spm_new_ids)} SPM→Flex")

        # ── SPM delivery approval emails ──────────────────────────────────────
        # FROM specialpiping, subject "Request for Delivery Approval - PO XXXXXXXXXX"
        # Addressed to NIGEC, warehouse, or both — no TO filter used.
        # Lives in Sent / All Mail (outbound email). Stamps delivery_requested_at.
        print("   Checking Gmail for SPM delivery approval emails...", end="", flush=True)
        imap.select_folder("[Gmail]/All Mail")
        deliv_folder = "[Gmail]/All Mail"
        deliv_new_ids, deliv_uidvalidity = sync.new_uids_since_cursor(
            imap, "gmail_delivery_approval", deliv_folder,
            ["FROM", SPM_SENDER, "SUBJECT", "Request for Delivery"],
        )
        if not deliv_new_ids:
            print(" (none)")
        else:
            print(f" {len(deliv_new_ids)} new to check...")
            deliv_highest = sync.get_cursor("gmail_delivery_approval", deliv_folder)["last_uid"]
            for i in range(0, len(deliv_new_ids), ENV_BATCH):
                chunk = deliv_new_ids[i:i + ENV_BATCH]
                envelopes = imap.fetch(chunk, ["ENVELOPE", "INTERNALDATE"])
                for uid in chunk:
                    env = envelopes.get(uid, {}).get(b"ENVELOPE")
                    subj = env.subject.decode("utf-8", errors="ignore") if (env and env.subject) else ""
                    if is_spm_delivery_approval_subject(subj):
                        print(f"   📥 SPM delivery approval (UID {uid}) — {subj!r}. Fetching...")
                        raw_map = imap.fetch([uid], ["RFC822"])
                        raw = raw_map.get(uid)
                        if raw:
                            msg_obj = email.message_from_bytes(raw[b"RFC822"])
                            msg_id = msg_obj.get("Message-ID", "") or \
                                     f"{msg_obj.get('From')}-{msg_obj.get('Date')}-delivapproval"
                            if not is_already_processed(msg_id):
                                process_spm_delivery_approval(
                                    client_db,
                                    msg_obj,
                                    decode_mime_words(msg_obj.get("Subject", "")),
                                    sync.parse_email_date(msg_obj),
                                    msg_id,
                                    decode_mime_words(msg_obj.get("From", "")),
                                )
                safe_uid = sync.safe_cursor_uid(envelopes, chunk)
                if safe_uid is not None:
                    deliv_highest = max(deliv_highest, safe_uid)
                    sync.set_cursor("gmail_delivery_approval", deliv_folder, deliv_highest, deliv_uidvalidity)
                print(f"   ...checked {min(i + ENV_BATCH, len(deliv_new_ids))}/{len(deliv_new_ids)} delivery approvals")

        # ── Flexitallic SO acknowledgements (Gmail INBOX) ─────────────────────
        # FROM salesorder@flexitallic.eu; subject: "Flexitallic Sales Acknowledgement for SO714770…"
        print("   Checking Gmail for Flexitallic SO acknowledgements...", end="", flush=True)
        imap.select_folder("INBOX")
        flex_folder = "INBOX"
        flex_new_ids, flex_uidvalidity = sync.new_uids_since_cursor(
            imap, "gmail_flexitallic", flex_folder,
            ["FROM", FLEXITALLIC_SENDER],
        )
        if not flex_new_ids:
            print(" (none)")
        else:
            print(f" {len(flex_new_ids)} new to check...")
            flex_highest = sync.get_cursor("gmail_flexitallic", flex_folder)["last_uid"]
            for i in range(0, len(flex_new_ids), ENV_BATCH):
                chunk = flex_new_ids[i:i + ENV_BATCH]
                envelopes = imap.fetch(chunk, ["ENVELOPE", "INTERNALDATE"])
                for uid in chunk:
                    env = envelopes.get(uid, {}).get(b"ENVELOPE")
                    subj = env.subject.decode("utf-8", errors="ignore") if (env and env.subject) else ""
                    if sync.is_flex_so_subject(subj):
                        print(f"   📥 Flexitallic SO (UID {uid}) — {subj!r}. Fetching...")
                        raw_map = imap.fetch([uid], ["RFC822"])
                        raw = raw_map.get(uid)
                        if raw:
                            msg_obj = email.message_from_bytes(raw[b"RFC822"])
                            msg_id = msg_obj.get("Message-ID", "") or \
                                     f"{msg_obj.get('From')}-{msg_obj.get('Date')}-flexso"
                            if not is_already_processed(msg_id, retry=SO_RETRY):
                                process_flexitallic_so(
                                    client_db,
                                    msg_obj,
                                    decode_mime_words(msg_obj.get("Subject", "")),
                                    sync.parse_email_date(msg_obj),
                                    msg_id,
                                    decode_mime_words(msg_obj.get("From", "")),
                                    body_text=get_email_body_text(msg_obj),
                                )
                safe_uid = sync.safe_cursor_uid(envelopes, chunk)
                if safe_uid is not None:
                    flex_highest = max(flex_highest, safe_uid)
                    sync.set_cursor("gmail_flexitallic", flex_folder, flex_highest, flex_uidvalidity)
                print(f"   ...checked {min(i + ENV_BATCH, len(flex_new_ids))}/{len(flex_new_ids)} Flex SO")

        # ── Chevron GEP PO notifications direct to Gmail (Yahoo fallback) ────────
        # Chevron stopped sending new-PO and change-order GEP notifications to
        # Yahoo. This section watches Gmail INBOX for the same "pending for
        # acknowledgement" emails so new POs and change orders are captured as soon
        # as they arrive, without waiting for the warehouse-routing email trigger.
        # Uses the exact same processing logic as imap_listener (Yahoo), so
        # create_or_update_order handles the change-order case automatically
        # (overwrites base PO row, clears extraction_raw, re-runs Stage-2 extractor).
        print("   Checking Gmail INBOX for Chevron GEP PO notifications...", end="", flush=True)
        imap.select_folder("INBOX")
        gep_folder = "INBOX"
        known_senders = get_known_buyer_senders()
        if not known_senders:
            print(" (no buyers in DB — skipped)")
        else:
            gep_new_ids, gep_uidvalidity = sync.new_uids_since_cursor(
                imap, "gmail_chevron_po", gep_folder,
                ["SUBJECT", "pending for acknowledgement"],
            )
            if not gep_new_ids:
                print(" (none)")
            else:
                print(f" {len(gep_new_ids)} new to check...")
                gep_highest = sync.get_cursor("gmail_chevron_po", gep_folder)["last_uid"]
                for i in range(0, len(gep_new_ids), ENV_BATCH):
                    chunk = gep_new_ids[i:i + ENV_BATCH]
                    raw_map = imap.fetch(chunk, ["RFC822", "INTERNALDATE"])
                    for uid in chunk:
                        raw = raw_map.get(uid)
                        if raw:
                            process_chevron_po_email(client_db, raw, known_senders)
                    safe_uid = sync.safe_cursor_uid(raw_map, chunk)
                    if safe_uid is not None:
                        gep_highest = max(gep_highest, safe_uid)
                        sync.set_cursor("gmail_chevron_po", gep_folder, gep_highest, gep_uidvalidity)
                    print(f"   ...checked {min(i + ENV_BATCH, len(gep_new_ids))}/{len(gep_new_ids)} Chevron GEP")

    finally:
        imap.logout()


_last_rescan_ts = None
_RESCAN_INTERVAL = 24 * 3600  # once a day


def rescan_and_catch_up(days_back: int = 7) -> None:
    """
    Safety net for the 6 cursor-based searches above: ignore every stored
    cursor and re-check the last `days_back` days across all of them.
    Mirrors check_inbox_once()'s own subject checks and handlers exactly, so
    behavior never drifts between the live poll and this catch-up pass.
    Anything already correctly handled is cheap to skip (is_already_processed);
    anything that fell through — cursor race, Gmail search-index lag — gets a
    second chance without anyone needing to notice and dig through it by hand.
    """
    client_db = get_client()
    imap = connect_to_gmail()
    print(f"🔁 Re-scan: checking the last {days_back} day(s) across all searches for anything missed...")
    recovered = 0
    try:
        all_mail = "[Gmail]/All Mail"
        inbox = "INBOX"

        # ── Routing emails (bare Chevron PO / NLNG PO / Flexitallic SO subject) ──
        imap.select_folder(all_mail)
        for uid in sync.rescan_recent(
            imap, ["FROM", "specialpiping@gmail.com", "TO", "spmwarehouse22@gmail.com"], days_back
        ):
            msg_data = imap.fetch([uid], ["RFC822"])
            raw = msg_data.get(uid)
            if not raw:
                continue
            msg_obj = email.message_from_bytes(raw[b"RFC822"])
            subj = decode_mime_words(msg_obj.get("Subject", ""))
            if not (sync.is_bare_po_subject(subj) or sync.is_nlng_po_subject(subj) or sync.is_flex_so_subject(subj)):
                continue
            msg_id = msg_obj.get("Message-ID", "") or f"{msg_obj.get('From')}-{msg_obj.get('Date')}-{subj}"
            if is_already_processed(msg_id):
                continue
            process_message(client_db, raw)
            sync.ensure_processed_row(msg_id, decode_mime_words(msg_obj.get("From", "")), subj)
            recovered += 1

        # ── NLNG PO arrivals ───────────────────────────────────────────────────
        for uid in sync.rescan_recent(imap, ["FROM", NLNG_PO_SENDER], days_back):
            msg_data = imap.fetch([uid], ["RFC822"])
            raw = msg_data.get(uid)
            if not raw:
                continue
            msg_obj = email.message_from_bytes(raw[b"RFC822"])
            subj = decode_mime_words(msg_obj.get("Subject", ""))
            if not sync.is_nlng_po_subject(subj):
                continue
            msg_id = msg_obj.get("Message-ID", "") or f"{msg_obj.get('From')}-{msg_obj.get('Date')}-{subj}"
            if is_already_processed(msg_id):
                continue
            process_nlng_po_email(client_db, msg_obj, msg_id, decode_mime_words(msg_obj.get("From", "")), subj)
            sync.ensure_processed_row(msg_id, decode_mime_words(msg_obj.get("From", "")), subj)
            recovered += 1

        # ── NLNG SPM PO sends to Flexitallic ──────────────────────────────────
        for uid in sync.rescan_recent(imap, ["FROM", SPM_SENDER, "SUBJECT", "FLEXITAL"], days_back):
            msg_data = imap.fetch([uid], ["RFC822"])
            raw = msg_data.get(uid)
            if not raw:
                continue
            msg_obj = email.message_from_bytes(raw[b"RFC822"])
            subj = decode_mime_words(msg_obj.get("Subject", ""))
            if not sync.is_nlng_spm_po_subject(subj):
                continue
            msg_id = msg_obj.get("Message-ID", "") or f"{msg_obj.get('From')}-{msg_obj.get('Date')}-flexsend"
            if is_already_processed(msg_id, retry=NLNG_RETRY):
                continue
            process_nlng_spm_po_send(
                client_db, subj, sync.parse_email_date(msg_obj), msg_id,
                decode_mime_words(msg_obj.get("From", "")), msg=msg_obj,
            )
            sync.ensure_processed_row(msg_id, decode_mime_words(msg_obj.get("From", "")), subj)
            recovered += 1

        # ── SPM delivery approval emails ──────────────────────────────────────
        for uid in sync.rescan_recent(imap, ["FROM", SPM_SENDER, "SUBJECT", "Request for Delivery"], days_back):
            msg_data = imap.fetch([uid], ["RFC822"])
            raw = msg_data.get(uid)
            if not raw:
                continue
            msg_obj = email.message_from_bytes(raw[b"RFC822"])
            subj = decode_mime_words(msg_obj.get("Subject", ""))
            if not is_spm_delivery_approval_subject(subj):
                continue
            msg_id = msg_obj.get("Message-ID", "") or f"{msg_obj.get('From')}-{msg_obj.get('Date')}-delivapproval"
            if is_already_processed(msg_id):
                continue
            process_spm_delivery_approval(
                client_db, msg_obj, subj, sync.parse_email_date(msg_obj), msg_id,
                decode_mime_words(msg_obj.get("From", "")),
            )
            sync.ensure_processed_row(msg_id, decode_mime_words(msg_obj.get("From", "")), subj)
            recovered += 1

        # ── Flexitallic SO acknowledgements (INBOX) ───────────────────────────
        imap.select_folder(inbox)
        for uid in sync.rescan_recent(imap, ["FROM", FLEXITALLIC_SENDER], days_back):
            msg_data = imap.fetch([uid], ["RFC822"])
            raw = msg_data.get(uid)
            if not raw:
                continue
            msg_obj = email.message_from_bytes(raw[b"RFC822"])
            subj = decode_mime_words(msg_obj.get("Subject", ""))
            if not sync.is_flex_so_subject(subj):
                continue
            msg_id = msg_obj.get("Message-ID", "") or f"{msg_obj.get('From')}-{msg_obj.get('Date')}-flexso"
            if is_already_processed(msg_id, retry=SO_RETRY):
                continue
            process_flexitallic_so(
                client_db, msg_obj, subj, sync.parse_email_date(msg_obj), msg_id,
                decode_mime_words(msg_obj.get("From", "")), body_text=get_email_body_text(msg_obj),
            )
            sync.ensure_processed_row(msg_id, decode_mime_words(msg_obj.get("From", "")), subj)
            recovered += 1

        # ── Chevron GEP PO notifications (INBOX) ──────────────────────────────
        # process_chevron_po_email (== imap_listener.process_message) already
        # does its own is_already_processed() check internally, so no
        # pre-check needed here — but it can still silently ignore mail
        # without writing anything, so ensure_processed_row still applies.
        known_senders = get_known_buyer_senders()
        if known_senders:
            for uid in sync.rescan_recent(imap, ["SUBJECT", "pending for acknowledgement"], days_back):
                msg_data = imap.fetch([uid], ["RFC822"])
                raw = msg_data.get(uid)
                if raw:
                    msg_obj = email.message_from_bytes(raw[b"RFC822"])
                    msg_id = msg_obj.get("Message-ID", "") or \
                             f"{msg_obj.get('From')}-{msg_obj.get('Date')}-{msg_obj.get('Subject')}"
                    process_chevron_po_email(client_db, raw, known_senders)
                    sync.ensure_processed_row(
                        msg_id, decode_mime_words(msg_obj.get("From", "")),
                        decode_mime_words(msg_obj.get("Subject", "")),
                    )
                    recovered += 1

        if recovered:
            print(f"🔁 Re-scan recovered {recovered} previously-missed message(s).")
    finally:
        imap.logout()


def run_forever() -> None:
    """Continuously check the Gmail inbox at a fixed interval, forever."""
    interval = int(os.environ.get("CHECK_INTERVAL_SECONDS", 600))
    print(f"📬 SPM Gmail acknowledgment listener started. Checking every {interval} seconds. "
          f"Press Ctrl+C to stop.")

    global _last_rescan_ts
    while True:
        try:
            check_inbox_once()
            now = datetime.now()
            if _last_rescan_ts is None or (now - _last_rescan_ts).total_seconds() >= _RESCAN_INTERVAL:
                try:
                    rescan_and_catch_up()
                except Exception as e:
                    print(f"⚠️  Re-scan failed (non-fatal): {e}")
                _last_rescan_ts = now
        except Exception as e:
            print(f"\n❌ Error during inbox check: {e}")
        gc.collect()
        time.sleep(interval)


if __name__ == "__main__":
    run_forever()
