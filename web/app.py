"""
app.py — FastAPI server for SPMprocure360.

This is the only web server. An earlier BaseHTTPRequestHandler version was
deleted once it had been dead for months; nothing imports from it.

Local dev:
    uvicorn web.app:app --reload --port 8080

Production (Railway): see the Procfile, which is the real start command.
ONE worker, not three — UvicornWorker is async, so a single worker serves
many requests at once, and three copies measured 270MB against 90MB.
"""

import asyncio
import base64
import io
import json
import os
import re
import secrets
import subprocess
import sys
import time
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import bcrypt
import jwt as pyjwt
import mimetypes
from fastapi import FastAPI, Depends, HTTPException, Request, Body, Query, UploadFile, File
from fastapi.responses import Response, StreamingResponse, FileResponse

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from dotenv import load_dotenv
load_dotenv(ROOT / ".env")

from db import get_client
import sync
from email_utils import get_email_body_text as _get_email_body

WEB_DIR = Path(__file__).parent

# ── Constants ──────────────────────────────────────────────────────────────────

DEPT_EMAILS: dict[str, str] = {
    "procurement": "specialpiping@gmail.com",
    "warehouse":   "spmwarehouse22@gmail.com",
    "accounts":    "accounts@specialpipingltd.com",
    "expeditor":   "etsano@specialpipingltd.com",
}

_JWT_SECRET = os.environ.get("JWT_SECRET", "")
_JWT_ALGO   = "HS256"
_JWT_DAYS   = 7

if not _JWT_SECRET:
    _JWT_SECRET = secrets.token_hex(32)
    print("  ⚠️  JWT_SECRET not set — using ephemeral secret (sessions won't survive restarts)")

_LOGIN_ATTEMPTS: dict[str, list[float]] = {}
_RATE_LIMIT_MAX    = 5
_RATE_LIMIT_WINDOW = 900

_EMAIL_CACHE: dict[str, tuple[float, list]] = {}
_EMAIL_CACHE_TTL = 300

_SUMMARY_CACHE: dict[str, tuple[float, str]] = {}
_SUMMARY_CACHE_TTL = 600

_imap_conn = None


class _GroqRateLimit(Exception):
    pass


NLNG_ORDER_COLS = ",".join([
    "id", "po_number", "variation_number", "document_date",
    "notification_received_at", "required_delivery_date",
    "delivery_terms", "delivery_address", "net_value", "currency",
    "contact_name", "contact_email", "enquiry_number",
    "pdf_attachment_path", "pdf_url",
    "sent_to_warehouse_at", "warehouse_routing_raw",
    "stock_check_completed_at", "stock_check_raw",
    "spm_po_number", "spm_po_sent_at",
    "so_number", "so_received_at", "so_pdf_url", "promised_date",
    "so_sent_to_warehouse_at", "flex_dispatch_ready_at",
    "dispatch_instructions_sent_at", "ready_for_dispatch_at",
    "dispatched_at", "delivered_at",
    "overall_status", "created_at",
    "nlng_order_line_items(item_no,mesc_code,description,quantity,uom,unit_price,net_amount,int_article_no,delivery_date)",
])

ORDER_COLS = ",".join([
    "id", "buyer_po_number", "po_amount", "po_currency", "notification_received_at",
    "order_submitted_on", "extracted_description", "req_number", "buyer_name",
    "pdf_url", "ack_pdf_url", "so_pdf_url",
    "required_delivery_date", "po_destination", "transportation",
    "acknowledgment_status", "acknowledged_at",
    "sent_to_warehouse_at", "stock_check_completed_at", "stock_check_raw",
    "spm_po_number", "spm_po_sent_at", "so_number", "promised_date",
    "warehouse_routing_raw",
    "so_received_at", "so_sent_to_warehouse_at", "flex_dispatch_ready_at",
    "dispatch_instructions_sent_at", "ready_for_dispatch_at", "dispatched_at",
    "delivery_requested_at", "delivered_at", "overall_status", "created_at",
    "order_line_items(line_no,description,quantity,buyer_part_code,required_delivery_date,promised_date)",
])

_CLIENT_CODES = {
    "chevron": "CNL",
    "nlng":    "NLNG",
    "seplat":  "SEP",
    "exxon":   "MPN",
    "total":   "TEN",
    "others":  "OTH",
}

_SPM_CONTEXT = """
COMPANY BACKGROUND
==================
You are assisting the team at Special Piping Materials (SPM), a trading and
procurement company based in Nigeria. SPM acts as a middleman: it receives
purchase orders from oil and gas companies, sources the products from
manufacturers/suppliers, and arranges delivery to the buyer's site.

KEY PARTIES
===========
- SPM (specialpiping@gmail.com) — the company you are helping. They manage all
  orders, communicate with buyers and suppliers, and coordinate logistics.
- Chevron Nigeria Limited (CNL) — SPM's main buyer. Chevron sends POs
  electronically via their GEP procurement portal. Chevron PO numbers follow the
  format 0061XXXXXXXX (10-digit numbers starting with 006). A single Chevron PO
  typically covers one order of piping materials (gaskets, flange isolation kits,
  sealing products, etc.).
- NLNG (Nigeria LNG Limited) — SPM's other major buyer. NLNG PO numbers start
  with 4200 (e.g. 4200092856). NLNG POs arrive by email from enquiry@specialpipingltd.com.
- Flexitallic (salesorder@flexitallic.eu, contact: Penny Latham) — SPM's primary
  supplier for gaskets and sealing products. Flexitallic is based in Europe.
  They send a Sales Order (SO) acknowledgment with a PDF once they accept SPM's
  purchase order. Their SO numbers are formatted as SO followed by digits (e.g.
  SO718143).
  IMPORTANT: Flexitallic is NOT SPM's only supplier. SPM works with multiple
  suppliers depending on the product type and availability. Do not assume all
  goods come from Flexitallic.
- The Warehouse (spmwarehouse22@gmail.com) — SPM's storage facility. They
  handle stock checks (do we have it in stock already?) and physical receipt and
  dispatch of goods.
- Unicorn Freight / Air Freight UnicornSL (airfreight@unicornsl.co.uk, contact:
  Sheldon Rebelo) — SPM's freight forwarder. They collect packed goods from
  Flexitallic and ship them to the destination (Chevron's or NLNG's site).
- GEP — Chevron's online procurement portal. SPM must log in and manually
  acknowledge each Chevron PO on the GEP portal. GEP then generates an
  acknowledged PDF which SPM emails to Gmail as proof.

SPM REFERENCE NUMBERS
=====================
When SPM orders goods from Flexitallic on behalf of a Chevron buyer, they
create an internal SPM Purchase Order number in the format:
  S.P.M.-C.N.L.-[REF]-[CHEVRON_PO_1]-[CHEVRON_PO_2]-...
  Example: S.P.M.-C.N.L.-3094-0061412439-0061443994
The REF (e.g. 3094) is SPM's own sequential reference. One SPM PO can bundle
multiple Chevron POs together into a single order to Flexitallic.
For NLNG orders the format is: S.P.M.-NLNG-[REF]-[NLNG_PO]

FULL ORDER PIPELINE — CHEVRON
==============================
Stage 1  | pending_acknowledgment
  Chevron sends a PO notification email to SPM's Yahoo inbox. The system
  automatically creates an order record. SPM must now log into the GEP portal
  and click "Acknowledge" to formally accept the PO.

Stage 2  | acknowledged
  SPM has acknowledged the PO on GEP. GEP generates a stamped PDF. SPM emails
  this PDF to their Gmail inbox. The system detects it and stamps acknowledged_at.

Stage 3  | awaiting_warehouse_stock_check
  SPM emails the warehouse asking: do we have this item in stock? The system
  stamps sent_to_warehouse_at.

Stage 4  | stock_check_complete  (or stock_check_needs_review)
  The warehouse replies with stock availability. If their reply is clear, the
  system auto-interprets it. If ambiguous, it flags for human review.

Stage 5  | po_sent
  SPM creates and emails a Purchase Order to Flexitallic asking them to supply
  the goods. The subject contains the SPM reference number (e.g. S.P.M.-C.N.L.-3094-...).

Stage 6  | supplier_acknowledged  (awaiting_supplier_so while waiting)
  Flexitallic (Penny Latham) sends back a Sales Order (SO) acknowledgment PDF
  confirming they will supply the goods, with a promised delivery date and line
  items. The SO number (e.g. SO718143) is stamped on the order.

Stage 7  | so_sent_to_warehouse
  SPM forwards the Flexitallic SO to the warehouse so they know what to expect.

Stage 8  | dispatch_packed_awaiting_instruction
  Flexitallic emails to say the goods are packed and ready. They are waiting for
  delivery/shipping instructions from SPM.

Stage 9  | dispatch_instruction_sent
  SPM emails Unicorn Freight (Sheldon Rebelo) with collection and shipping
  instructions — where to collect from (Flexitallic's address), where to
  deliver to (the Chevron or NLNG site), and any special requirements.

Stage 10 | ready_for_dispatch
  Unicorn confirms they have received the instructions and goods are booked for
  collection. Flexitallic may also confirm the transport is arranged.

Stage 11 | dispatched
  The goods have been collected/shipped by Unicorn. A waybill or shipping note
  is usually issued.

Stage 12 | delivery_requested
  The warehouse sends a formal "REQUEST FOR DELIVERY" email, confirming goods
  are inbound and requesting final delivery to the end site.

Stage 13 | delivered
  Goods have been delivered to the buyer (Chevron/NLNG site).

Post-delivery: waybill_received → invoiced → paid → closed

FULL ORDER PIPELINE — NLNG
===========================
NLNG orders follow the same stages but without the GEP acknowledgment step
(NLNG sends POs directly by email, no portal login needed). The pipeline is:
notification_received → awaiting_warehouse_stock_check → stock_check_complete
→ po_sent → awaiting_supplier_so → supplier_acknowledged → so_sent_to_warehouse
→ dispatch_packed_awaiting_instruction → dispatch_instruction_sent
→ ready_for_dispatch → dispatched → delivered

COMMON QUESTIONS AND CONTEXT
=============================
- "Console" — Unicorn runs regular airfreight consolidation flights (consoles).
  When Sheldon asks "should I add to today's console or next week's?", he is
  asking whether to include the goods in the next available flight or wait.
  This requires an urgent response from SPM.
- "Promised date" — the delivery date Flexitallic committed to in their SO.
- "Change order" — Chevron sometimes updates a PO (e.g. quantity or price
  change). These arrive as a new notification for the same PO number with a
  suffix like -001. SPM's system overwrites the original record.
- Delays usually happen at: GEP acknowledgment (needs a human to log in),
  stock check interpretation, and freight booking with Unicorn.
- When something is "urgent", it typically means Unicorn needs a booking
  decision or Flexitallic is holding packed goods waiting for shipping instructions.
""".strip()


# ── Auth helpers ───────────────────────────────────────────────────────────────

def _check_rate_limit(ip: str) -> bool:
    now = time.time()
    attempts = [t for t in _LOGIN_ATTEMPTS.get(ip, []) if now - t < _RATE_LIMIT_WINDOW]
    _LOGIN_ATTEMPTS[ip] = attempts
    if len(attempts) >= _RATE_LIMIT_MAX:
        return False
    _LOGIN_ATTEMPTS[ip].append(now)
    return True


def _clear_rate_limit(ip: str) -> None:
    _LOGIN_ATTEMPTS.pop(ip, None)


def _make_token(user: dict) -> str:
    payload = {
        "sub":   str(user["id"]),
        "email": user["email"],
        "role":  user["role"],
        "name":  user.get("full_name") or user["email"],
        "exp":   datetime.now(timezone.utc) + timedelta(days=_JWT_DAYS),
    }
    return pyjwt.encode(payload, _JWT_SECRET, algorithm=_JWT_ALGO)


def _verify_token(token: str) -> dict | None:
    try:
        return pyjwt.decode(token, _JWT_SECRET, algorithms=[_JWT_ALGO])
    except pyjwt.PyJWTError:
        return None


def _initials_from_name(name: str) -> str:
    words = [w for w in re.sub(r"[^A-Za-z\s]", "", name).split() if w]
    if not words:
        return "OTH"
    return "".join(w[0].upper() for w in words)


# Per-field show/hide flags for the Terms & Conditions block, driven by the
# eye toggles on the quote form. Absent means shown — an older quote saved
# before these existed must keep rendering exactly as it always has.
_TC_VISIBILITY_FIELDS = (
    "show_lead_time", "show_delivery_dest", "show_country_import",
    "show_shipping_mode", "show_manufacturer", "show_weight", "show_currency",
)


def _tc_visibility(body: dict) -> dict:
    """Read the seven T&C visibility flags off a request body, defaulting to shown."""
    return {
        f: (True if body.get(f) is None else bool(body.get(f)))
        for f in _TC_VISIBILITY_FIELDS
    }


_COMPANY_PREFIXES = {"danmag": "DMLM", "spm": "SPM"}

def _quote_code(client: str, client_name: str = "") -> str:
    """The trailing part of a quote number: CNL, NLNG, or a one-off's initials."""
    if (client or "").lower() == "others" and (client_name or "").strip():
        return _initials_from_name(client_name)
    return _CLIENT_CODES.get((client or "").lower(), "OTH")


def _quote_customer_name(body: dict) -> str:
    """The typed name of a one-off customer.

    The form has a 'Client Company Name' box, but it sends its value as
    recipient_company — client_name was read here and never sent, so every
    'Others' quote was numbered -OTH instead of the customer's initials.
    Both keys are accepted so it works whichever the caller uses.
    """
    return str(body.get("client_name") or body.get("recipient_company") or "")


def _quote_number_for(seq: int, client: str, client_name: str = "",
                      company: str = "spm") -> str:
    """Rebuild a quote number around a sequence that has already been issued.

    The sequence never moves — it is the quote's identity, and it may already
    be on a document someone has been sent. Only the client code is rebuilt,
    so a draft saved as NLNG and later changed to another customer stops
    carrying NLNG's code on the paper.
    """
    prefix = _COMPANY_PREFIXES.get((company or "spm").lower(), "SPM")
    return f"{prefix}-{int(seq):05d}-{_quote_code(client, client_name)}"


def _next_quote_number(client: str, client_name: str = "", company: str = "spm") -> tuple[str, int]:
    """The next quote number, or a 503 — never a guess.

    This used to fall back to `last = 0` when the lookup failed, which restarts
    the numbering at 1 without a word. Six sequence numbers on file are used
    two to four times over, all created between 13 and 27 August — the weeks
    the server was dropping Supabase connections. Every one of those was this
    line quietly handing out a number that was already taken.

    Refusing is the right answer: a quote that did not save can be saved again
    a moment later, but two quotes sharing a number is discovered much later,
    by somebody holding two different documents with the same reference.
    """
    code = _quote_code(client, client_name)
    try:
        # NULLs sort first in a Postgres DESC order, so one row without a
        # sequence would otherwise come back as "the highest" and read as 0.
        res = (get_client().table("quotations").select("quote_seq")
               .not_.is_("quote_seq", "null")
               .order("quote_seq", desc=True).limit(1).execute())
    except Exception as exc:
        print(f"  [error] _next_quote_number: cannot read the last number ({exc})")
        raise HTTPException(
            status_code=503,
            detail="Could not read the last quote number, so no number could be "
                   "issued and nothing was saved. Your quote is still on screen "
                   "— please press Save again.",
        )

    rows = res.data or []
    last = int(rows[0].get("quote_seq") or 0) if rows else 0
    if last == 0 and rows:
        raise HTTPException(
            status_code=503,
            detail="The last quote number came back empty, so no number could "
                   "be issued and nothing was saved. Please press Save again.",
        )

    seq = last + 1
    prefix = _COMPANY_PREFIXES.get((company or "spm").lower(), "SPM")
    return f"{prefix}-{seq:05d}-{code}", seq


# ── FastAPI auth dependencies ──────────────────────────────────────────────────

# A token is valid for 7 days and carries the role baked in at login, so on
# its own it means a deactivated, demoted or deleted account keeps full access
# for up to a week — the exact window someone leaving the company would have.
# Re-reading the user on every request would be a database call per poll per
# tab, so the row is cached for a minute: revocation takes effect within 60s
# instead of 7 days, at one small query per user per minute.
_USER_STATE: dict[str, tuple[float, dict | None]] = {}
_USER_STATE_TTL = 60.0


# "The account is gone" and "the database did not answer" must not be the same
# value here. Folding both into None means a deleted user's token keeps working,
# because the caller cannot tell a real absence from a failed lookup.
_USER_UNKNOWN = object()


def _live_user(user_id: str):
    """Current users row, cached briefly.

    Returns the row; None when the account definitively no longer exists;
    _USER_UNKNOWN when the database could not be reached.
    """
    now = time.time()
    hit = _USER_STATE.get(user_id)
    if hit and now - hit[0] < _USER_STATE_TTL:
        return hit[1]
    try:
        res = get_client().table("users").select(
            "id,role,is_active").eq("id", user_id).execute()
        row = res.data[0] if res.data else None
        _USER_STATE[user_id] = (now, row)
        return row
    except Exception as exc:
        # The database being unreachable must not log the whole company out —
        # that is the failure we spent today fixing. Serve the last known row
        # if we have one, otherwise say so and let the token stand.
        print(f"  [warn] _live_user({user_id}) lookup failed: {exc}")
        return hit[1] if hit else _USER_UNKNOWN


# last_login_at doubles as "last active". Stamped only at sign-in, it froze for
# the whole 7-day life of a token: someone using the platform all day still
# showed "3 days ago" on the Team page. Every signed-in request now refreshes
# it, at most once per user per few minutes so polling tabs cost almost nothing.
_SEEN_AT: dict[str, float] = {}
_SEEN_EVERY = 300.0


def _note_activity(user_id: str) -> None:
    now = time.time()
    if not user_id or now - _SEEN_AT.get(user_id, 0.0) < _SEEN_EVERY:
        return
    _SEEN_AT[user_id] = now
    try:
        get_client().table("users").update(
            {"last_login_at": datetime.now(timezone.utc).isoformat()}).eq("id", user_id).execute()
    except Exception as exc:
        print(f"  [warn] could not record activity for {user_id}: {exc}")


def verify_jwt(request: Request) -> dict:
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        payload = _verify_token(auth_header[7:])
        if payload:
            row = _live_user(str(payload.get("sub", "")))
            if row is _USER_UNKNOWN:
                return payload           # database down — availability wins
            if row is None:
                raise HTTPException(status_code=401,
                                    detail="This account no longer exists.")
            if not row.get("is_active"):
                raise HTTPException(status_code=401,
                                    detail="This account is no longer active.")
            # The live role wins over the one in the token, so a demotion
            # takes effect without waiting for the token to expire.
            payload["role"] = row.get("role") or payload.get("role")
            _note_activity(str(payload.get("sub", "")))
            return payload
    raise HTTPException(status_code=401, detail="unauthorized")


def _invalidate_user_cache(user_id: str) -> None:
    """Drop a cached user row so a change to it applies on the next request."""
    _USER_STATE.pop(str(user_id), None)


def require_admin(user: dict = Depends(verify_jwt)) -> dict:
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="admin access required")
    return user


# ── Response helpers ───────────────────────────────────────────────────────────

def _ok(data) -> Response:
    return Response(
        content=json.dumps(data, default=str),
        media_type="application/json",
        headers={"Cache-Control": "no-cache"},
    )


def _sse_headers() -> dict:
    return {
        "Cache-Control": "no-cache",
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "X-Accel-Buffering": "no",
    }


_FILE_HEADERS = {
    "Cache-Control": "no-cache",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "strict-origin-when-cross-origin",
}

# ── App ────────────────────────────────────────────────────────────────────────

app = FastAPI(docs_url="/docs", redoc_url=None)

# ── SSE Broker ─────────────────────────────────────────────────────────────────
_sse_loop: asyncio.AbstractEventLoop | None = None
_sse_clients: set = set()  # set of asyncio.Queue

@app.on_event("startup")
async def _on_startup():
    global _sse_loop
    _sse_loop = asyncio.get_running_loop()

def _sse_broadcast(event_type: str, payload: dict) -> None:
    if not _sse_loop or not _sse_clients:
        return
    msg = f"event: {event_type}\ndata: {json.dumps(payload, default=str)}\n\n"
    for q in list(_sse_clients):
        try:
            _sse_loop.call_soon_threadsafe(q.put_nowait, msg)
        except Exception:
            pass


# ── Static / public routes ─────────────────────────────────────────────────────

@app.get("/health")
def health():
    return _ok({"ok": True})


@app.get("/")
@app.get("/index.html")
def index():
    return FileResponse(WEB_DIR / "index.html", media_type="text/html; charset=utf-8", headers=_FILE_HEADERS)


@app.get("/style.css")
def style_css():
    return FileResponse(WEB_DIR / "style.css", media_type="text/css; charset=utf-8", headers=_FILE_HEADERS)


@app.get("/script.js")
def script_js():
    return FileResponse(WEB_DIR / "script.js", media_type="application/javascript; charset=utf-8", headers=_FILE_HEADERS)


# The inventory feature is three files of its own — markup, styles and script —
# rather than more lines in index.html, style.css and script.js. inventory.js
# fetches inventory.html at start-up and injects the pages it contains.
@app.get("/inventory.html")
def inventory_html():
    return FileResponse(WEB_DIR / "inventory.html", media_type="text/html; charset=utf-8",
                        headers=_FILE_HEADERS)


@app.get("/inventory.css")
def inventory_css():
    return FileResponse(WEB_DIR / "inventory.css", media_type="text/css; charset=utf-8",
                        headers=_FILE_HEADERS)


@app.get("/inventory.js")
def inventory_js():
    return FileResponse(WEB_DIR / "inventory.js", media_type="application/javascript; charset=utf-8",
                        headers=_FILE_HEADERS)


# The new front end: a React app built by Vite from frontend/ into
# frontend/dist, served under /app while pages move over from the old one.
# Built files under assets/ carry a content hash in their names, so they can be
# cached for good; every other path gets the page itself and the app's router
# decides what to show.
APP_DIST = ROOT / "frontend" / "dist"


@app.get("/app")
@app.get("/app/{path:path}")
def new_app(path: str = ""):
    if path.startswith("assets/"):
        f = (APP_DIST / path).resolve()
        if APP_DIST.resolve() not in f.parents or not f.is_file():
            raise HTTPException(status_code=404)
        return FileResponse(f, headers={**_FILE_HEADERS, "Cache-Control": "public, max-age=31536000, immutable"})
    page = APP_DIST / "index.html"
    if not page.is_file():
        raise HTTPException(status_code=404, detail="The new front end has not been built (npm run build in frontend/).")
    return FileResponse(page, media_type="text/html; charset=utf-8", headers=_FILE_HEADERS)


@app.get("/reports.js")
def reports_js():
    return FileResponse(WEB_DIR / "reports.js", media_type="application/javascript; charset=utf-8", headers=_FILE_HEADERS)


@app.get("/sw.js")
def sw_js():
    return FileResponse(WEB_DIR / "sw.js", media_type="application/javascript; charset=utf-8", headers=_FILE_HEADERS)


# The logo and icons for the browser: small copies made from the full-size logo
# (which the quotation PDFs still use) - 4KB instead of 450KB, so the sign-in
# screen paints at once. Kept a week by the browser; rename the file to change it.
WEB_IMG = ROOT / "data_fl" / "web"
_IMG_CACHE = {"Cache-Control": "public, max-age=604800"}


@app.get("/logo.png")
def logo():
    return FileResponse(WEB_IMG / "logo-256.png", media_type="image/png", headers=_IMG_CACHE)


@app.get("/favicon.ico")
def favicon():
    return FileResponse(WEB_IMG / "favicon.ico", media_type="image/x-icon", headers=_IMG_CACHE)


@app.get("/apple-touch-icon.png")
def apple_touch_icon():
    return FileResponse(WEB_IMG / "apple-touch-icon.png", media_type="image/png", headers=_IMG_CACHE)


@app.get("/privacy")
def privacy_page():
    """Public, no sign-in: Google requires a privacy policy link before the
    Gmail API sign-in app (SPM Ask) can be published."""
    return FileResponse(WEB_DIR / "privacy.html", media_type="text/html; charset=utf-8", headers=_FILE_HEADERS)


@app.get("/messages")
def messages_page():
    fpath = WEB_DIR / "messages.html"
    if not fpath.exists():
        raise HTTPException(status_code=404)
    return FileResponse(fpath, media_type="text/html; charset=utf-8", headers={
        "Cache-Control": "no-cache",
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "SAMEORIGIN",  # SAMEORIGIN not DENY — served in iframe inside index.html
        "Referrer-Policy": "strict-origin-when-cross-origin",
    })


# ── Auth ───────────────────────────────────────────────────────────────────────

@app.post("/api/auth/login")
def login(request: Request, body: dict = Body(default={})):
    ip = request.client.host if request.client else "unknown"
    if not _check_rate_limit(ip):
        raise HTTPException(status_code=429, detail="Too many login attempts — try again in 15 minutes")
    try:
        department = str(body.get("department", "")).strip().lower()
        username   = str(body.get("username", "")).strip()
        password   = str(body.get("password", ""))

        if not password:
            raise HTTPException(status_code=400, detail="password required")

        if department in DEPT_EMAILS:
            result = get_client().table("users").select(
                "id,email,password_hash,role,full_name,is_active"
            ).eq("role", department).execute()
        else:
            email = str(body.get("email", "")).strip().lower()
            if not email:
                raise HTTPException(status_code=400, detail="email required for admin login")
            result = get_client().table("users").select(
                "id,email,password_hash,role,full_name,is_active"
            ).eq("email", email).execute()

        if not result.data:
            raise HTTPException(status_code=401, detail="Invalid credentials")

        matched: dict | None = None
        for candidate in result.data:
            if not candidate.get("is_active"):
                continue
            try:
                if bcrypt.checkpw(password.encode(), candidate["password_hash"].encode()):
                    matched = candidate
                    break
            except Exception:
                continue

        if not matched:
            raise HTTPException(status_code=401, detail="Invalid email or password")

        update: dict = {"last_login_at": datetime.now(timezone.utc).isoformat()}
        if username and not matched.get("full_name"):
            update["full_name"] = username
            matched["full_name"] = username
        get_client().table("users").update(update).eq("id", matched["id"]).execute()

        _clear_rate_limit(ip)
        display_name = matched.get("full_name") or username or matched.get("email", "")
        matched["full_name"] = display_name
        token = _make_token(matched)
        return _ok({
            "token": token,
            "user": {
                "id":    str(matched["id"]),
                "email": matched["email"],
                "role":  matched["role"],
                "name":  display_name,
            },
        })
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=500, detail="Server error — please try again")


# ── Orders ─────────────────────────────────────────────────────────────────────

_PAGE = 1000  # the most rows the database hands back for one request


def _all_rows(make_query) -> list:
    """Every row of a query, read a page at a time.

    A plain select stops at 1,000 rows without saying so. make_query builds a
    fresh query each call (a query can't be reused once .range() is set) and
    must give a stable order, or rows can repeat or go missing between pages.
    """
    rows: list = []
    start = 0
    while True:
        page = make_query().range(start, start + _PAGE - 1).execute().data or []
        rows.extend(page)
        if len(page) < _PAGE:
            return rows
        start += _PAGE


def _embed_so_line_items(orders: list) -> None:
    so_numbers = sorted({o["so_number"] for o in orders if o.get("so_number")})
    so_items_map: dict = {}
    items: list = []
    # Asked for in batches so the list of SO numbers never makes the request too long.
    for i in range(0, len(so_numbers), 150):
        batch = so_numbers[i:i + 150]
        items += _all_rows(lambda: (
            get_client()
            .table("so_line_items")
            .select("id,so_number,line_no,item_number,despatch_date,qty,uom,unit_price,extended_price")
            .in_("so_number", batch)
            .order("id")
        ))
    for li in items:
        li.pop("id", None)
        so_items_map.setdefault(li["so_number"], []).append(li)
    for sn in so_items_map:
        so_items_map[sn].sort(key=lambda x: int(x.get("line_no") or 0))
    for o in orders:
        o["so_line_items"] = so_items_map.get(o.get("so_number"), [])


@app.get("/api/orders")
def get_orders(user: dict = Depends(verify_jwt)):
    try:
        orders = _all_rows(lambda: (
            get_client().table("orders").select(ORDER_COLS)
            .order("notification_received_at", desc=True).order("id")
        ))
        _embed_so_line_items(orders)
        return _ok(orders)
    except Exception as exc:
        print(f"  [error] get_orders: {exc}")
        raise HTTPException(status_code=500, detail="Server error")


@app.get("/api/nlng_orders")
def get_nlng_orders(user: dict = Depends(verify_jwt)):
    try:
        orders = _all_rows(lambda: (
            get_client().table("nlng_orders").select(NLNG_ORDER_COLS)
            .order("notification_received_at", desc=True).order("id")
        ))
        _embed_so_line_items(orders)
        return _ok(orders)
    except Exception as exc:
        print(f"  [error] get_nlng_orders: {exc}")
        raise HTTPException(status_code=500, detail="Server error")


@app.get("/api/so_line_items")
def get_so_line_items(user: dict = Depends(verify_jwt)):
    try:
        rows = _all_rows(lambda: (
            get_client().table("so_line_items")
            .select("id,so_number,line_no,item_number,despatch_date,qty,uom,unit_price,extended_price")
            .order("id")
        ))
        for r in rows:
            r.pop("id", None)
        return _ok(rows)
    except Exception as exc:
        print(f"  [error] get_so_line_items: {exc}")
        raise HTTPException(status_code=500, detail="Server error")


# ── Users ──────────────────────────────────────────────────────────────────────

@app.get("/api/users")
def get_users(user: dict = Depends(require_admin)):
    try:
        result = get_client().table("users").select(
            "id,email,full_name,role,is_active,created_at,last_login_at"
        ).order("created_at").execute()
        return _ok(result.data or [])
    except Exception:
        raise HTTPException(status_code=500, detail="Server error")


@app.post("/api/users")
def create_user(body: dict = Body(default={}), user: dict = Depends(require_admin)):
    try:
        import uuid as _uuid
        name     = str(body.get("full_name", "")).strip()
        password = str(body.get("password", ""))
        role     = str(body.get("role", ""))
        valid_roles = ("admin", "procurement", "warehouse", "expeditor", "accounts")
        if not password or role not in valid_roles:
            raise HTTPException(status_code=400, detail="password and valid role are required")
        uid6     = str(_uuid.uuid4())[:6]
        username = (name + "_" + uid6) if name else (role + "_" + uid6)
        if role in DEPT_EMAILS:
            email    = f"{username}@spm.dept"
            existing = get_client().table("users").select("id").eq("role", role).eq("is_active", True).execute()
        else:
            email = str(body.get("email", "")).strip().lower()
            if not email:
                raise HTTPException(status_code=400, detail="email required for admin accounts")
            existing = get_client().table("users").select("id").eq("email", email).eq("is_active", True).execute()
        if len(existing.data or []) >= 7:
            raise HTTPException(status_code=400, detail="Maximum 7 users per department — deactivate one before adding another")
        pw_hash = bcrypt.hashpw(password.encode(), bcrypt.gensalt(rounds=12)).decode()
        result  = get_client().table("users").insert({
            "email":         email,
            "username":      username,
            "full_name":     name or None,
            "password_hash": pw_hash,
            "role":          role,
            "is_active":     True,
        }).execute()
        if not result.data:
            raise HTTPException(status_code=500, detail="Insert failed")
        u = result.data[0]
        return _ok({"id": u["id"], "email": u["email"], "role": u["role"]})
    except HTTPException:
        raise
    except Exception as exc:
        print(f"  [error] create_user: {exc}")
        raise HTTPException(status_code=500, detail="Server error")


@app.patch("/api/users/{user_id}")
def patch_user(user_id: str, body: dict = Body(default={}), user: dict = Depends(require_admin)):
    try:
        allowed = {"full_name", "role", "is_active", "password"}
        update: dict = {}
        valid_roles = ("admin", "procurement", "warehouse", "expeditor", "accounts")
        for key in allowed:
            if key not in body:
                continue
            if key == "role" and body[key] not in valid_roles:
                raise HTTPException(status_code=400, detail=f"invalid role: {body[key]}")
            if key == "password":
                update["password_hash"] = bcrypt.hashpw(
                    str(body[key]).encode(), bcrypt.gensalt(rounds=12)
                ).decode()
            elif key == "role":
                update["role"] = body[key]
            else:
                update[key] = body[key]
        if not update:
            raise HTTPException(status_code=400, detail="nothing to update")
        exists = get_client().table("users").select("id").eq("id", user_id).execute()
        if not exists.data:
            raise HTTPException(status_code=404, detail="user not found")
        get_client().table("users").update(update).eq("id", user_id).execute()
        _invalidate_user_cache(user_id)   # deactivation/demotion applies at once
        return _ok({"ok": True})
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=500, detail="Server error")


@app.delete("/api/users/{user_id}")
def delete_user(user_id: str, user: dict = Depends(require_admin)):
    try:
        res = get_client().table("users").select("id,role").eq("id", user_id).execute()
        if not res.data:
            raise HTTPException(status_code=404, detail="user not found")
        target = res.data[0]
        if target.get("role") == "admin":
            raise HTTPException(status_code=403, detail="cannot delete admin accounts")
        if str(target["id"]) == str(user.get("sub", "")):
            raise HTTPException(status_code=403, detail="cannot delete your own account")
        get_client().table("users").delete().eq("id", user_id).execute()
        _invalidate_user_cache(user_id)
        return _ok({"ok": True})
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=500, detail="Server error")


# ── Messages ───────────────────────────────────────────────────────────────────

@app.get("/api/messages/sent")
def get_sent_messages(user: dict = Depends(verify_jwt)):
    try:
        user_id = user.get("sub", "")
        result  = get_client().table("messages").select("*").eq("from_user_id", user_id).order("created_at", desc=True).execute()
        msgs = result.data or []
        threads: dict = {}
        for m in msgs:
            tid = m.get("thread_id") or m["id"]
            if tid not in threads:
                threads[tid] = []
            threads[tid].append(m)
        thread_list = []
        for tid, tmsg in threads.items():
            latest = tmsg[0]
            thread_list.append({
                "thread_id":      tid,
                "subject":        latest.get("subject") or "",
                "message_count":  len(tmsg),
                "unread_count":   0,
                "latest_at":      latest.get("created_at"),
                "latest_from":    latest.get("from_name"),
                "latest_to_role": latest.get("to_role"),
                "latest_body":    latest.get("body") or "",
            })
        return _ok(thread_list)
    except Exception:
        raise HTTPException(status_code=500, detail="Server error")


@app.get("/api/messages/unread_count")
def get_unread_count(request: Request, user: dict = Depends(verify_jwt)):
    try:
        import urllib.parse
        caller_role = user.get("role", "")
        user_id     = user.get("sub", "")
        role = caller_role
        if caller_role == "admin":
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(str(request.url)).query)
            req_role = (qs.get("role") or [None])[0]
            valid = ("admin", "procurement", "warehouse", "expeditor", "accounts")
            if req_role and req_role in valid:
                role = req_role
        result  = get_client().table("messages").select("id").eq("to_role", role).execute()
        all_ids = {m["id"] for m in (result.data or [])}
        if not all_ids:
            return _ok({"count": 0})
        read_res = get_client().table("message_reads").select("message_id").eq("user_id", user_id).execute()
        read_ids = {r["message_id"] for r in (read_res.data or [])}
        return _ok({"count": len(all_ids - read_ids)})
    except Exception:
        raise HTTPException(status_code=500, detail="Server error")


@app.get("/api/messages/thread/{thread_id}")
def get_thread_messages(thread_id: str, user: dict = Depends(verify_jwt)):
    try:
        user_id = user.get("sub", "")
        role    = user.get("role", "")
        result  = get_client().table("messages").select("*").eq("thread_id", thread_id).order("created_at", desc=False).execute()
        msgs = result.data or []
        if user_id and msgs:
            unread_ids = [m["id"] for m in msgs if m.get("to_role") == role]
            for mid in unread_ids:
                try:
                    get_client().table("message_reads").upsert(
                        {"message_id": mid, "user_id": user_id},
                        on_conflict="message_id,user_id"
                    ).execute()
                except Exception:
                    pass
        return _ok(msgs)
    except Exception:
        raise HTTPException(status_code=500, detail="Server error")


@app.get("/api/messages")
def get_messages(request: Request, user: dict = Depends(verify_jwt)):
    try:
        import urllib.parse
        caller_role = user.get("role", "")
        user_id     = user.get("sub", "")
        role = caller_role
        if caller_role == "admin":
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(str(request.url)).query)
            req_role = (qs.get("role") or [None])[0]
            valid = ("admin", "procurement", "warehouse", "expeditor", "accounts")
            if req_role and req_role in valid:
                role = req_role
        result = get_client().table("messages").select("*").eq("to_role", role).order("created_at", desc=True).execute()
        msgs = result.data or []
        read_ids: set = set()
        if user_id and msgs:
            read_res = get_client().table("message_reads").select("message_id").eq("user_id", user_id).execute()
            read_ids = {r["message_id"] for r in (read_res.data or [])}
        threads: dict = {}
        for m in msgs:
            tid = m.get("thread_id") or m["id"]
            m["is_read"] = m["id"] in read_ids
            if tid not in threads:
                threads[tid] = []
            threads[tid].append(m)
        thread_list = []
        for tid, tmsg in threads.items():
            latest = tmsg[0]
            unread = sum(1 for x in tmsg if not x["is_read"])
            thread_list.append({
                "thread_id":      tid,
                "subject":        latest.get("subject") or "",
                "message_count":  len(tmsg),
                "unread_count":   unread,
                "latest_at":      latest.get("created_at"),
                "latest_from":    latest.get("from_name"),
                "latest_to_role": latest.get("to_role"),
                "latest_body":    latest.get("body") or "",
            })
        return _ok(thread_list)
    except Exception:
        raise HTTPException(status_code=500, detail="Server error")


@app.post("/api/messages/upload")
async def upload_message_attachment(file: UploadFile = File(...), user: dict = Depends(verify_jwt)):
    try:
        data = await file.read()
        if len(data) > 10 * 1024 * 1024:
            raise HTTPException(status_code=400, detail="File too large — maximum is 10 MB")
        filename     = re.sub(r'[^\w\-_\.]', '_', file.filename or "attachment")
        folder_id    = secrets.token_hex(5)
        storage_path = f"msg-attachments/{folder_id}/{filename}"
        ctype        = file.content_type or mimetypes.guess_type(filename)[0] or "application/octet-stream"
        client       = get_client()
        try:
            client.storage.from_("spm-pdfs").upload(
                path=storage_path, file=data,
                file_options={"content-type": ctype, "upsert": "true"},
            )
        except Exception:
            client.storage.from_("spm-pdfs").update(
                path=storage_path, file=data,
                file_options={"content-type": ctype},
            )
        url = client.storage.from_("spm-pdfs").get_public_url(storage_path)
        return _ok({"url": url, "name": file.filename or filename})
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Upload failed: {exc}")


@app.post("/api/messages")
def send_message(body: dict = Body(default={}), user: dict = Depends(verify_jwt)):
    try:
        to_role  = str(body.get("to_role", ""))
        subject  = str(body.get("subject", "")).strip()
        msg_body = str(body.get("body", "")).strip()
        valid_roles = ("admin", "procurement", "warehouse", "expeditor", "accounts")
        if to_role not in valid_roles or not subject or not msg_body:
            raise HTTPException(status_code=400, detail="to_role, subject, and body are required")
        payload = {
            "from_user_id": user.get("sub"),
            "from_name":    user.get("name") or user.get("email", ""),
            "to_role":      to_role,
            "subject":      subject,
            "body":         msg_body,
            "message_type": str(body.get("message_type", "general")),
            "from_role":    user.get("role") or None,
            "order_id":     body.get("order_id") or None,
            "order_client": body.get("order_client") or None,
            "po_pdf_url":      body.get("po_pdf_url") or None,
            "attachment_url":  body.get("attachment_url") or None,
            "attachment_name": body.get("attachment_name") or None,
        }
        if body.get("thread_id"):
            payload["thread_id"] = str(body["thread_id"])
        result = get_client().table("messages").insert(payload).execute()
        if not result.data:
            raise HTTPException(status_code=500, detail="Insert failed")
        return _ok({"id": result.data[0]["id"]})
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=500, detail="Server error")


@app.post("/api/messages/{message_id}/read")
def mark_read(message_id: str, user: dict = Depends(verify_jwt)):
    try:
        user_id = user.get("sub", "")
        get_client().table("message_reads").upsert({
            "message_id": message_id,
            "user_id":    user_id,
        }, on_conflict="message_id,user_id").execute()
        return _ok({"ok": True})
    except Exception:
        raise HTTPException(status_code=500, detail="Server error")


# ── Gmail email viewer ─────────────────────────────────────────────────────────

def _get_po_number(order_id: str, order_type: str) -> tuple[str, str]:
    try:
        if order_type == "nlng":
            res = get_client().table("nlng_orders").select("po_number,so_number").eq("id", order_id).execute()
            row = (res.data or [{}])[0]
            return row.get("po_number") or "", row.get("so_number") or ""
        else:
            res = get_client().table("orders").select("buyer_po_number,so_number").eq("id", order_id).execute()
            row = (res.data or [{}])[0]
            return row.get("buyer_po_number") or "", row.get("so_number") or ""
    except Exception:
        return "", ""


def _fetch_gmail_emails(po_number: str, so_number: str = "") -> list:
    cache_key = f"{po_number}:{so_number}"
    cached = _EMAIL_CACHE.get(cache_key)
    if cached:
        fetched_at, data = cached
        if time.time() - fetched_at < _EMAIL_CACHE_TTL:
            return data

    try:
        import email as _eml
        from email.header import decode_header as _dh
        from imapclient import IMAPClient

        gmail_addr = os.environ.get("GMAIL_EMAIL", "")
        app_pw     = os.environ.get("GMAIL_APP_PASSWORD", "")
        spm_sender = os.environ.get("SPM_SENDER", "specialpiping@gmail.com")
        if not gmail_addr or not app_pw:
            return []

        global _imap_conn
        imap = None
        if _imap_conn is not None:
            try:
                _imap_conn.noop()
                imap = _imap_conn
            except Exception:
                _imap_conn = None
        if imap is None:
            imap = IMAPClient("imap.gmail.com", port=993, use_uid=True, ssl=True, timeout=20)
            imap.login(gmail_addr, app_pw)
            imap.select_folder("[Gmail]/All Mail", readonly=True)
            _imap_conn = imap

        stripped_po = po_number.lstrip("0")
        terms = [f'"{po_number}"']
        if stripped_po and stripped_po != po_number:
            terms.append(f'"{stripped_po}"')
        if so_number:
            terms.append(f'"{so_number}"')
        raw_query = " OR ".join(terms)

        try:
            seed_uids = set(imap.search(["X-GM-RAW", raw_query]))
        except Exception:
            seed_uids = set()

        if not seed_uids:
            try: imap.logout()
            except Exception: pass
            return []

        thread_data = imap.fetch(list(seed_uids), ["X-GM-THRID"])
        thread_ids  = list({v[b"X-GM-THRID"] for v in thread_data.values() if b"X-GM-THRID" in v})

        def _or_tree(items):
            if len(items) == 1:
                return items[0]
            return ["OR", items[0], _or_tree(items[1:])]

        all_uids: set[int] = set(seed_uids)
        if thread_ids:
            criteria = [["X-GM-THRID", str(tid)] for tid in thread_ids]
            try:
                all_uids.update(imap.search(_or_tree(criteria)))
            except Exception:
                for tid in thread_ids:
                    try:
                        all_uids.update(imap.search(["X-GM-THRID", str(tid)]))
                    except Exception:
                        pass

        def _dec(s) -> str:
            if not s: return ""
            parts = _dh(s)
            out = ""
            for part, enc in parts:
                out += part.decode(enc or "utf-8", errors="replace") if isinstance(part, bytes) else part
            return out

        try:
            all_data = imap.fetch(list(all_uids), ["RFC822"])
        except Exception:
            all_data = {}

        seen_mids: set[str] = set()
        results = []
        for uid in sorted(all_uids):
            try:
                raw = (all_data.get(uid) or {}).get(b"RFC822")
                if not raw:
                    continue
                msg  = _eml.message_from_bytes(raw)
                subj = _dec(msg.get("Subject", ""))
                if "SPM CNL Purchase Orders" in subj:
                    continue
                mid = (msg.get("Message-ID") or "").strip()
                if mid and mid in seen_mids:
                    continue
                if mid:
                    seen_mids.add(mid)
                body   = _get_email_body(msg)
                sender = _dec(msg.get("From", ""))
                results.append({
                    "message_id":   mid,
                    "direction":    "out" if spm_sender.lower() in sender.lower() else "in",
                    "from_address": sender,
                    "to_address":   _dec(msg.get("To", "")),
                    "subject":      subj,
                    "body_text":    body[:50_000],
                    "received_at":  sync.parse_email_date(msg),
                })
            except Exception:
                continue

        results.sort(key=lambda e: e["received_at"] or "")
        _EMAIL_CACHE[cache_key] = (time.time(), results)
        return results

    except Exception as e:
        print(f"  Gmail fetch non-fatal: {po_number}: {e}")
        return []


def _thread_for(order_id: str, order_type: str, po_number: str,
                so_number: str = "", refresh: bool = False) -> list:
    """This order's email thread: from the table, or from Gmail if it is empty.

    The table is kept current by email_thread_sync, running as a worker thread,
    so the normal case is a single indexed read instead of an IMAP login, a
    thread search and a few hundred full message fetches.

    The fallback is what makes that safe. An order the archiver has not reached
    yet - a new one, or any of them before the backfill has run - still gets
    its thread from Gmail, and is stored on the way past so the next telling is
    a read. No order is ever left without a story because of where its mail
    happens to live.

    `refresh` is the important half. WRITING a story goes to Gmail; READING a
    stored thread does not.

    A story is only ever written for one of three reasons: none has been
    written yet, mail has arrived since the last one, or somebody pressed
    Regenerate. All three mean "go and look". An earlier version preferred the
    table unconditionally, so a story rebuilt because new mail had arrived was
    built from the thread as it stood BEFORE that mail - the new message
    reached the table only if a listener recognised it, or when the background
    walk next came round, up to six hours later. The story would say nothing
    had happened while the email sat in Gmail.

    With refresh, the table is a cache of a conversation rather than the
    record of it, and the background walk stops being needed for correctness -
    it only warms orders nobody has opened yet.
    """
    try:
        import email_thread_sync as ets
    except Exception as exc:
        print(f"  [warn] email_thread_sync unavailable: {exc}")
        return _fetch_gmail_emails(po_number, so_number)

    def _store(emails):
        if emails and order_id:
            # Every message has just been fetched, so keeping them costs
            # nothing and the next read of this thread comes from the table.
            threading.Thread(target=ets.store_thread,
                             args=(order_id, order_type, emails),
                             daemon=True).start()

    if refresh:
        emails = _fetch_gmail_emails(po_number, so_number)
        if emails:
            _store(emails)
            return emails
        # Gmail had nothing to say, or could not be reached. A thread already
        # stored is better than no story at all.
        try:
            return ets.read_thread(order_id, order_type)
        except Exception as exc:
            print(f"  [warn] read_thread: {exc}")
            return []

    try:
        rows = ets.read_thread(order_id, order_type)
    except Exception as exc:
        print(f"  [warn] read_thread: {exc}")
        rows = []
    if rows:
        return rows

    emails = _fetch_gmail_emails(po_number, so_number)
    _store(emails)
    return emails


def _build_email_context(order_id: str, order_type: str,
                         po_number: str, so_number: str = "",
                         refresh: bool = False) -> str:
    BODY_LIMIT  = 1_500
    CHAR_BUDGET = 15_000
    emails = _thread_for(order_id, order_type, po_number, so_number, refresh=refresh)
    n = len(emails)
    if not n:
        return ""

    def _fmt(e: dict) -> str:
        date = (e.get("received_at") or "unknown")[:16].replace("T", " ")
        dir_ = "SENT" if e.get("direction") == "out" else "RECEIVED"
        frm  = e.get("from_address") or "unknown"
        subj = e.get("subject") or "(no subject)"
        body = (e.get("body_text") or "").strip()[:BODY_LIMIT]
        return f"[{date}] {dir_} | From: {frm} | Subject: {subj}\n{body}"

    formatted   = [_fmt(e) for e in emails]
    total_chars = sum(len(f) for f in formatted)

    if total_chars <= CHAR_BUDGET:
        return "\n\n---\n\n".join(formatted)

    # The thread does not fit. It used to be sampled at even spacing across the
    # whole history, which for a 270-email thread meant showing about 5% of it
    # with five-month gaps — and the newest developments were as likely to be
    # dropped as anything else. Questions asked of this are almost always about
    # where the order stands now, so keep the recent end intact and sample only
    # the older part.
    # Split the budget rather than fixing a count, so long and short threads
    # both keep a sensible balance: most of it on recent activity (what is
    # usually being asked about) while leaving room for the earlier history the
    # story still needs to cover.
    RECENT_SHARE = 0.6
    recent = []
    recent_chars = 0
    for f in reversed(formatted):
        if recent_chars + len(f) > CHAR_BUDGET * RECENT_SHARE and recent:
            break
        recent.insert(0, f)
        recent_chars += len(f)
    older = formatted[:len(formatted) - len(recent)]

    selected_older = []
    remaining = CHAR_BUDGET - recent_chars
    if older and remaining > 0:
        avg_len = sum(len(f) for f in older) / len(older)
        target  = min(len(older), max(1, int(remaining / avg_len)))
        if target > 1:
            step    = (len(older) - 1) / (target - 1)
            indices = sorted(set(round(i * step) for i in range(target)))
        else:
            indices = [0]
        selected_older = [older[i] for i in indices]

    shown = len(selected_older) + len(recent)
    # Say plainly what is and isn't here. The prompt used to claim the whole
    # thread had been read, which invited confident answers about emails that
    # were never shown — including getting the ordering of events wrong.
    header = (
        f"NOTE ON COVERAGE: this thread has {n} emails in total and is too long to include "
        f"in full. You are seeing {shown} of them: the {len(recent)} most recent in full, "
        f"plus {len(selected_older)} sampled from earlier in the thread. There are gaps in "
        f"the middle. Emails are in date order, oldest first — the LAST one below is the "
        f"most recent. Do not claim to have seen the whole thread, and do not assume an "
        f"event did not happen just because it is not shown here."
    )
    return header + "\n\n---\n\n" + "\n\n---\n\n".join(selected_older + recent)


def _build_order_context(order_id: str, order_type: str) -> str:
    try:
        def _d(s) -> str:
            return str(s)[:10] if s else "—"

        if order_type == "nlng":
            res = get_client().table("nlng_orders").select(
                "po_number,variation_number,document_date,net_value,currency,overall_status,"
                "required_delivery_date,enquiry_number,contact_name,contact_email,"
                "sent_to_warehouse_at,stock_check_completed_at,"
                "spm_po_number,spm_po_sent_at,so_number,so_received_at,promised_date,"
                "dispatch_instructions_sent_at,dispatched_at,delivered_at,"
                "nlng_order_line_items(item_no,mesc_code,description,quantity,uom,unit_price,net_amount,int_article_no)"
            ).eq("id", order_id).execute()
            if not res.data:
                return ""
            o = res.data[0]
            cur = o.get("currency") or "USD"
            lines = ["ORDER TYPE: NLNG (Nigeria LNG Limited)",
                     f"PO Number: {o.get('po_number') or '—'}"]
            if o.get("variation_number"):
                lines.append(f"Variation: {o['variation_number']}")
            lines += [
                f"Document Date: {_d(o.get('document_date'))}",
                f"Status: {o.get('overall_status') or '—'}",
                f"Net Value: {cur} {o.get('net_value') or '—'}",
                f"Required Delivery: {_d(o.get('required_delivery_date'))}",
            ]
            if o.get("enquiry_number"):
                lines.append(f"Enquiry#: {o['enquiry_number']}")
            if o.get("contact_name"):
                lines.append(f"Contact: {o['contact_name']} <{o.get('contact_email') or ''}>")
            lines.append("\nKEY DATES:")
            if o.get("sent_to_warehouse_at"):
                lines.append(f"  Sent to warehouse: {_d(o['sent_to_warehouse_at'])}")
            if o.get("stock_check_completed_at"):
                lines.append(f"  Stock check complete: {_d(o['stock_check_completed_at'])}")
            if o.get("spm_po_sent_at"):
                lines.append(f"  SPM PO sent: {_d(o['spm_po_sent_at'])} ({o.get('spm_po_number') or ''})")
            if o.get("so_number"):
                lines.append(f"  Supplier SO received: {_d(o.get('so_received_at'))} ({o['so_number']})")
            if o.get("promised_date"):
                lines.append(f"  Promised dispatch: {_d(o['promised_date'])}")
            if o.get("dispatch_instructions_sent_at"):
                lines.append(f"  Dispatch instructions sent: {_d(o['dispatch_instructions_sent_at'])}")
            if o.get("dispatched_at"):
                lines.append(f"  Dispatched: {_d(o['dispatched_at'])}")
            if o.get("delivered_at"):
                lines.append(f"  Delivered: {_d(o['delivered_at'])}")
            items = sorted(o.get("nlng_order_line_items") or [], key=lambda x: int(x.get("item_no") or 0))
            if items:
                lines.append(f"\nLINE ITEMS ({len(items)}):")
                for it in items:
                    mesc = f"MESC {it['mesc_code']}" if it.get("mesc_code") else ""
                    art  = f"Art# {it['int_article_no']}" if it.get("int_article_no") else ""
                    ref  = " | ".join(filter(None, [mesc, art]))
                    desc = it.get("description") or ""
                    qty  = f"Qty {it.get('quantity')} {it.get('uom') or ''}".strip()
                    up   = f"Unit {cur} {float(it['unit_price']):,.2f}" if it.get("unit_price") else ""
                    tot  = f"Total {cur} {float(it['net_amount']):,.2f}" if it.get("net_amount") else ""
                    parts = " | ".join(filter(None, [qty, up, tot]))
                    lines.append(f"  {it.get('item_no','')}. [{ref}] {desc} — {parts}")
        else:
            res = get_client().table("orders").select(
                "buyer_po_number,po_amount,po_currency,overall_status,req_number,buyer_name,"
                "required_delivery_date,po_destination,acknowledged_at,"
                "sent_to_warehouse_at,stock_check_completed_at,"
                "spm_po_number,spm_po_sent_at,so_number,so_received_at,promised_date,"
                "dispatch_instructions_sent_at,dispatched_at,delivered_at,"
                "order_line_items(line_no,description,quantity,buyer_part_code,required_delivery_date,promised_date)"
            ).eq("id", order_id).execute()
            if not res.data:
                return ""
            o = res.data[0]
            lines = ["ORDER TYPE: Chevron Nigeria Limited (CNL)",
                     f"PO Number: {o.get('buyer_po_number') or '—'}",
                     f"Status: {o.get('overall_status') or '—'}",
                     f"PO Value: {o.get('po_currency') or 'USD'} {o.get('po_amount') or '—'}"]
            if o.get("req_number"):
                lines.append(f"REQ#: {o['req_number']}")
            if o.get("buyer_name"):
                lines.append(f"Buyer: {o['buyer_name']}")
            if o.get("po_destination"):
                lines.append(f"Destination: {o['po_destination']}")
            lines.append(f"Required Delivery: {_d(o.get('required_delivery_date'))}")
            lines.append("\nKEY DATES:")
            if o.get("acknowledged_at"):
                lines.append(f"  Acknowledged on GEP: {_d(o['acknowledged_at'])}")
            if o.get("sent_to_warehouse_at"):
                lines.append(f"  Sent to warehouse: {_d(o['sent_to_warehouse_at'])}")
            if o.get("stock_check_completed_at"):
                lines.append(f"  Stock check complete: {_d(o['stock_check_completed_at'])}")
            if o.get("spm_po_sent_at"):
                lines.append(f"  SPM PO sent: {_d(o['spm_po_sent_at'])} ({o.get('spm_po_number') or ''})")
            if o.get("so_number"):
                lines.append(f"  Supplier SO received: {_d(o.get('so_received_at'))} ({o['so_number']})")
            if o.get("promised_date"):
                lines.append(f"  Promised dispatch: {_d(o['promised_date'])}")
            if o.get("dispatch_instructions_sent_at"):
                lines.append(f"  Dispatch instructions sent: {_d(o['dispatch_instructions_sent_at'])}")
            if o.get("dispatched_at"):
                lines.append(f"  Dispatched: {_d(o['dispatched_at'])}")
            if o.get("delivered_at"):
                lines.append(f"  Delivered: {_d(o['delivered_at'])}")
            items = sorted(o.get("order_line_items") or [], key=lambda x: int(x.get("line_no") or 0))
            if items:
                lines.append(f"\nLINE ITEMS ({len(items)}):")
                for it in items:
                    desc  = it.get("description") or ""
                    qty   = f"Qty {it.get('quantity')}" if it.get("quantity") else ""
                    pn    = f"Part# {it['buyer_part_code']}" if it.get("buyer_part_code") else ""
                    prom  = f"Promised {_d(it.get('promised_date'))}" if it.get("promised_date") else ""
                    parts = " | ".join(filter(None, [qty, pn, prom]))
                    lines.append(f"  {it.get('line_no','')}. {desc}" + (f" — {parts}" if parts else ""))
        return "\n".join(lines)
    except Exception as exc:
        print(f"  [warn] _build_order_context: {exc}")
        return ""


def _load_ai_memory(order_id: str, order_type: str) -> str:
    try:
        db    = get_client()
        parts = []
        mem   = db.table("ai_memory").select("summary,updated_at") \
                  .eq("order_id", order_id).eq("order_type", order_type).execute()
        if mem.data:
            row     = mem.data[0]
            updated = str(row.get("updated_at", ""))[:10]
            parts.append(f"STORED SUMMARY (last updated {updated}):\n{row['summary']}")
        table  = "nlng_orders" if order_type == "nlng" else "orders"
        po_col = "po_number"   if order_type == "nlng" else "buyer_po_number"
        spm_res = db.table(table).select("spm_po_number").eq("id", order_id).execute()
        if spm_res.data:
            spm_po = spm_res.data[0].get("spm_po_number")
            if spm_po:
                sib_res = db.table(table) \
                            .select(f"{po_col},overall_status,promised_date") \
                            .eq("spm_po_number", spm_po).neq("id", order_id).execute()
                if sib_res.data:
                    lines = []
                    for s in sib_res.data:
                        pn   = s.get(po_col) or "?"
                        stat = s.get("overall_status") or "?"
                        prom = str(s.get("promised_date") or "")[:10] or "—"
                        lines.append(f"  - PO {pn}: {stat} | promised {prom}")
                    parts.append(f"SIBLING ORDERS (same SPM PO {spm_po}):\n" + "\n".join(lines))
        return "\n\n".join(parts)
    except Exception as exc:
        print(f"  [warn] _load_ai_memory: {exc}")
        return ""


def _get_saved_story(order_id: str, order_type: str,
                     po_number: str = "", so_number: str = "") -> tuple[str, str]:
    """The last story written for this order, and when. ("", "") if there is none.

    Deliberately not _load_ai_memory: that one formats the summary together with
    sibling-order context to be fed BACK into a prompt. This returns the story
    itself, to be handed to the reader as it was written.

    Worth having because a finished story was already paid for. Regenerating it
    costs a Gmail thread search and a model call, and for all 25 stories on file
    at the time this was added, not one PO had received an email since its story
    was written - so every one of those was being paid for twice.

    A story is withheld once mail has arrived for the order since it was
    written: the listeners record every email they recognise, so in the normal
    case a reply lands in the emails table within one poll and the next person
    to open the drawer gets a story that includes it, without having to ask.

    That check is a floor, not a ceiling. The emails table holds only mail a
    listener recognised, while the story reads the whole Gmail thread, so a
    reply nobody parsed will not trigger it. Hence the date on screen and the
    Regenerate button: three ways to avoid reading a stale story, none of them
    relying on the other two.
    """
    try:
        db  = get_client()
        res = db.table("ai_memory").select("summary,updated_at") \
                .eq("order_id", order_id).eq("order_type", order_type).execute()
        if not res.data:
            return ("", "")
        row     = res.data[0]
        summary = row.get("summary") or ""
        written = str(row.get("updated_at") or "")
        if not summary:
            return ("", "")

        # Free check first: mail a listener recognised, already on file.
        newest = _newest_email_at(db, order_id, order_type)
        if newest and written and newest > written:
            return ("", "")        # mail has landed since - write a new one

        # Then ask Gmail, because the table cannot answer this on its own. It
        # only holds what a listener recognised - a tenth to a quarter of a
        # thread, measured - so a reply nobody parsed leaves the table looking
        # unchanged and this story would keep being served while the email sat
        # unread in Gmail. Nothing else in the system would notice.
        #
        # Cheap on purpose: latest_gmail_date asks for dates, not bodies, so it
        # is a search plus a few bytes a message rather than the 80 seconds a
        # 41-message thread takes to fetch in full.
        if written and po_number:
            try:
                import email_thread_sync as ets
                live = ets.latest_gmail_date(po_number, so_number)
            except Exception as exc:
                print(f"  [warn] latest_gmail_date: {exc}")
                live = None
            # None means "could not ask", never "nothing new". Serving the
            # saved story is right in that case - it arrives with its date on
            # screen and a Regenerate button, which is the honest fallback.
            if live and live > written:
                return ("", "")
        return (summary, written)
    except Exception as exc:
        print(f"  [warn] _get_saved_story: {exc}")
    return ("", "")


def _newest_email_at(db, order_id: str, order_type: str) -> str:
    """When the most recent recorded email for this order arrived, or "".

    Compared against a saved story's date to decide whether the story has been
    overtaken by events. Ordering and limiting server-side keeps this to one
    row however long the thread is.

    The undated rows have to be excluded explicitly. 222 of the 682 emails on
    file carry no received_at, and Postgres sorts NULLs FIRST on a descending
    order - so without the filter this returned the undated row, read it as "",
    and the staleness check quietly never fired for any order holding even one
    undated email. That was 21 of the 25 saved stories.
    """
    try:
        col = "nlng_order_id" if order_type == "nlng" else "order_id"
        res = db.table("emails").select("received_at").eq(col, order_id) \
                .not_.is_("received_at", "null") \
                .order("received_at", desc=True).limit(1).execute()
        if res.data:
            return str(res.data[0].get("received_at") or "")
    except Exception as exc:
        # A story slightly out of date beats no story at all, and the date on
        # screen still tells the reader how old it is.
        print(f"  [warn] _newest_email_at: {exc}")
    return ""


def _save_ai_memory(order_id: str, order_type: str, summary: str) -> None:
    try:
        get_client().table("ai_memory").upsert(
            {
                "order_id":   order_id,
                "order_type": order_type,
                "summary":    summary,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            },
            on_conflict="order_id,order_type",
        ).execute()
    except Exception as exc:
        print(f"  [warn] _save_ai_memory: {exc}")


def _ai_stream(messages: list, max_tokens: int = 400, system: str = ""):
    claude_key = os.environ.get("ANTHROPIC_API_KEY", "")
    if claude_key:
        try:
            import anthropic
            client = anthropic.Anthropic(api_key=claude_key)
            # Haiku 5.5, about a tenth of Haiku 4.5's price. It may think a
            # little first, so the cap has room for that on top of the answer;
            # text_stream carries only the answer.
            kwargs: dict = {
                "model":         "claude-haiku-5-5",
                "max_tokens":    max_tokens + 2000,
                "output_config": {"effort": "low"},
                "messages":      messages,
            }
            if system:
                kwargs["system"] = system
            with client.messages.stream(**kwargs) as stream:
                for text in stream.text_stream:
                    yield text
            return
        except Exception as exc:
            print(f"  [claude] failed ({type(exc).__name__}: {exc}) — trying Groq")

    groq_messages = ([{"role": "system", "content": system}] + messages) if system else messages
    yield from _groq_stream(groq_messages, max_tokens=max_tokens)


def _groq_stream(messages: list, max_tokens: int = 400, model: str = "llama-3.1-8b-instant"):
    groq_key     = os.environ.get("GROQ_API_KEY", "")
    payload_dict = {
        "model":       model,
        "messages":    messages,
        "max_tokens":  max_tokens,
        "temperature": 0.4,
        "stream":      True,
    }
    payload_bytes = json.dumps(payload_dict).encode()

    def _parse_sse_line(line: str):
        if not line.startswith("data: "):
            return None
        data = line[6:]
        if data == "[DONE]":
            return StopIteration
        try:
            chunk = json.loads(data)
            return chunk["choices"][0]["delta"].get("content", "") or None
        except (json.JSONDecodeError, KeyError, IndexError):
            return None

    try:
        import urllib.request as _urlreq
        import urllib.error  as _urlerr
        req = _urlreq.Request(
            "https://api.groq.com/openai/v1/chat/completions",
            data=payload_bytes,
            headers={
                "Authorization": f"Bearer {groq_key}",
                "Content-Type":  "application/json",
                "User-Agent":    "SPMProcure360/1.0",
            },
            method="POST",
        )
        with _urlreq.urlopen(req, timeout=30) as resp:
            buf = b""
            while True:
                raw = resp.read(512)
                if not raw:
                    break
                buf += raw
                while b"\n" in buf:
                    line_bytes, buf = buf.split(b"\n", 1)
                    result = _parse_sse_line(line_bytes.decode(errors="replace").strip())
                    if result is StopIteration:
                        return
                    if result:
                        yield result
        return
    except _urlerr.HTTPError as exc:
        if exc.code == 429:
            raise _GroqRateLimit("Groq rate limit (429)")
        print(f"  [groq] urllib HTTP {exc.code} — trying curl")
    except Exception as exc:
        print(f"  [groq] urllib failed ({type(exc).__name__}: {exc}) — trying curl")

    proc = subprocess.Popen(
        ["curl", "-s", "-N", "-X", "POST",
         "https://api.groq.com/openai/v1/chat/completions",
         "-H", f"Authorization: Bearer {groq_key}",
         "-H", "Content-Type: application/json",
         "-d", json.dumps(payload_dict)],
        stdout=subprocess.PIPE, text=True,
    )
    try:
        lines = proc.stdout.readlines()
    finally:
        proc.stdout.close()
        proc.wait()

    raw_body = "".join(lines).strip()
    if raw_body.startswith("{"):
        try:
            obj = json.loads(raw_body)
            if "error" in obj:
                err_type = obj["error"].get("type", "")
                err_msg  = obj["error"].get("message", "unknown")
                if "rate_limit" in err_type:
                    raise _GroqRateLimit("Groq rate limit (curl)")
                raise RuntimeError(f"Groq error: {err_msg}")
        except (json.JSONDecodeError, KeyError):
            pass

    for line in lines:
        result = _parse_sse_line(line.strip())
        if result is StopIteration:
            break
        if result:
            yield result


@app.get("/api/emails")
def get_emails(order_id: str, type: str = "chevron", user: dict = Depends(verify_jwt)):
    try:
        po_number, so_number = _get_po_number(order_id, type)
        emails = _fetch_gmail_emails(po_number, so_number) if po_number else []
        return _ok(emails)
    except Exception:
        raise HTTPException(status_code=500, detail="Server error")


# The same thread from the emails table, with no Gmail access at all. /api/emails
# above walks the live thread and downloads every message whole, attachments
# included, each time a story is opened - expensive against the mailbox's IMAP
# allowance. The new app's order panel reads this instead.
@app.get("/api/emails/stored")
def get_stored_emails(order_id: str, type: str = "chevron", user: dict = Depends(verify_jwt)):
    from email_thread_sync import read_thread
    return _ok(read_thread(order_id, "nlng" if type == "nlng" else "chevron"))


@app.get("/api/emails/summarize")
def email_summarize(order_id: str, type: str = "chevron", fresh: int = 0,
                    user: dict = Depends(verify_jwt)):
    # Needed before the staleness check, which asks Gmail about this PO's
    # thread. It used to sit below, and moving the check above it without
    # moving this read UnboundLocalError on every non-fresh request.
    po_number, so_number = _get_po_number(order_id, type)

    # A story already written is served as it stands - no model call, and only
    # a dates-only Gmail query to confirm nothing has arrived since. It carries
    # the date it was written, so its age is on screen rather than implied.
    #
    # That Gmail query is the part that makes this honest. The emails table
    # cannot answer "has new mail arrived?" by itself: it only holds what a
    # listener recognised, a tenth to a quarter of a thread, so a reply nobody
    # parsed leaves the table looking unchanged. Without asking Gmail, a saved
    # story would keep being served while the email sat unread, and nothing in
    # the system would notice.
    if not fresh:
        saved, saved_at = _get_saved_story(order_id, type, po_number, so_number)
        if saved:
            def _saved_gen():
                yield f"data: {json.dumps({'saved_at': saved_at})}\n\n"
                yield f"data: {json.dumps({'c': saved})}\n\n"
                yield "data: [DONE]\n\n"
            return StreamingResponse(_saved_gen(), media_type="text/event-stream",
                                     headers=_sse_headers())

    # Only writing a new story needs a model, so the key is checked here rather
    # than on the way in - a saved story stays readable if the key is missing.
    if not os.environ.get("ANTHROPIC_API_KEY") and not os.environ.get("GROQ_API_KEY"):
        raise HTTPException(status_code=503, detail="No AI key configured (ANTHROPIC_API_KEY or GROQ_API_KEY)")

    summary_key = f"{order_id}:{type}"
    # Rewrite (fresh) skips this copy too. It used to be checked either way, so
    # pressing Rewrite within 10 minutes of a story being written handed back
    # the same story - usually just when someone wanted the new email in it.
    cached = None if fresh else _SUMMARY_CACHE.get(summary_key)
    if cached:
        cached_at, cached_text = cached
        if time.time() - cached_at < _SUMMARY_CACHE_TTL:
            cached_iso = datetime.fromtimestamp(cached_at, timezone.utc).isoformat()
            def _cached_gen():
                yield f"data: {json.dumps({'saved_at': cached_iso})}\n\n"
                yield f"data: {json.dumps({'c': cached_text})}\n\n"
                yield "data: [DONE]\n\n"
            return StreamingResponse(_cached_gen(), media_type="text/event-stream", headers=_sse_headers())

    def _gen():
        try:
            yield f"data: {json.dumps({'status': 'Searching Gmail thread, please wait…'})}\n\n"

            ctx_result    = [None]
            email_result  = [None]
            memory_result = [None]
            def _f_ctx():    ctx_result[0]    = _build_order_context(order_id, type)
            def _f_emails(): email_result[0]  = _build_email_context(order_id, type, po_number, so_number, refresh=True)
            def _f_memory(): memory_result[0] = _load_ai_memory(order_id, type)
            t1 = threading.Thread(target=_f_ctx,    daemon=True)
            t2 = threading.Thread(target=_f_emails, daemon=True)
            t3 = threading.Thread(target=_f_memory, daemon=True)
            t1.start(); t2.start(); t3.start()
            t1.join();  t2.join();  t3.join()

            order_ctx   = ctx_result[0]   or ""
            thread_text = email_result[0] or ""
            memory_text = memory_result[0] or ""

            yield f"data: {json.dumps({'status': 'Analysing emails…'})}\n\n"

            if not thread_text and not order_ctx:
                yield f"data: {json.dumps({'c': 'No data found for this PO yet.'})}\n\n"
                yield "data: [DONE]\n\n"
                return

            order_section  = f"=== ORDER RECORD ===\n{order_ctx}\n\n" if order_ctx else ""
            thread_section = f"=== EMAIL THREAD ===\n{thread_text}" if thread_text else "=== EMAIL THREAD ===\n(No emails captured yet)"
            memory_section = f"=== PRIOR KNOWLEDGE FROM MEMORY ===\n{memory_text}\n\n" if memory_text else ""

            prompt = (
                f"{_SPM_CONTEXT}\n\n"
                f"{memory_section}"
                f"{order_section}"
                f"{thread_section}\n\n"
                "Write a proportional story of what happened, like condensing a long article into 500-600 words maximum.\n"
                "Rules:\n"
                "1. Write in plain flowing paragraphs. No headers, bullets, subheadings, or tables.\n"
                "2. Do NOT repeat what is already in the ORDER RECORD (buyer name, PO value, status, line items, dates). The user can already see those.\n"
                "3. Cover the full arc — beginning, middle, and end. Budget your words before you start writing: early routine exchanges get 1-2 sentences each, problems and decisions get a paragraph, the most recent activity gets the most detail.\n"
                "4. Use real names, dates, and short direct quotes from emails where they make the story clearer.\n"
                "5. End with the current state — what just happened and what is still open or unresolved.\n"
                "6. Emails are in date order, oldest first. Check the dates before saying what happened when: the LAST email shown is the most recent, and a later date is never 'before' an earlier one.\n"
                "7. If a COVERAGE NOTE says the thread was sampled, you have NOT seen every email. Say so where it matters rather than implying the record is complete, and never state that nothing has happened since a given date — an email you were not shown may say otherwise.\n"
                "8. You must finish within 600 words. Always end with a complete sentence."
            )

            chunks = []
            for chunk in _ai_stream([{"role": "user", "content": prompt}], max_tokens=1000):
                yield f"data: {json.dumps({'c': chunk})}\n\n"
                chunks.append(chunk)
            # Sent after the text, not before: this story is being written now,
            # so its date is now, and the footer updates once it is complete.
            yield f"data: {json.dumps({'saved_at': datetime.now(timezone.utc).isoformat()})}\n\n"
            yield "data: [DONE]\n\n"

            if chunks:
                full_summary = "".join(chunks)
                _SUMMARY_CACHE[summary_key] = (time.time(), full_summary)
                threading.Thread(
                    target=_save_ai_memory,
                    args=(order_id, type, full_summary),
                    daemon=True,
                ).start()

        except Exception as exc:
            print(f"  [error] email_summarize: {exc}")
            try:
                yield "data: [DONE]\n\n"
            except Exception:
                pass

    return StreamingResponse(_gen(), media_type="text/event-stream", headers=_sse_headers())


# Ask reads the whole inbox - every client, every price. It is open to every
# role except the warehouse (Oct 2026: accounts and expeditor were added).
# Enforced here as well as hidden in the sidebar, because hiding a menu item
# stops nobody calling this.
_ASK_ROLES = {"admin", "procurement", "accounts", "expeditor"}


def _ask_guard(user: dict) -> None:
    if (user or {}).get("role") not in _ASK_ROLES:
        raise HTTPException(status_code=403, detail="SPM Ask is not available to this account.")


_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


def _ask_can_edit(chat: dict, user: dict) -> bool:
    """Chats are shared for reading; renaming or deleting one is for whoever
    started it, or an admin."""
    return user.get("role") == "admin" or \
        str(chat.get("created_by_id") or "") == str(user.get("sub") or "")


def _ask_chat_owner_or_admin(chat_id: str, user: dict) -> None:
    # A mangled link is not a uuid, and the database would throw on it.
    res = get_client().table("ask_chats").select("id,created_by_id").eq("id", chat_id).execute() \
        if _UUID_RE.match(chat_id) else None
    if not res or not res.data:
        raise HTTPException(status_code=404, detail="Chat not found")
    if not _ask_can_edit(res.data[0], user):
        raise HTTPException(status_code=403, detail="Only the person who started this chat, or an admin, can change it.")


def _ask_title(question: str) -> str:
    """A chat is named after its first question, cut at a word near 70 characters."""
    q = re.sub(r"\s+", " ", question).strip()
    if len(q) <= 70:
        return q
    cut = q[:70].rsplit(" ", 1)[0]
    return (cut or q[:70]).rstrip(" ,.;:") + "…"


@app.get("/api/ask/chats")
def ask_chats(user: dict = Depends(verify_jwt)):
    """Every Ask conversation, most recently active first. Shared by all Ask users."""
    _ask_guard(user)
    try:
        res = get_client().table("ask_chats") \
            .select("id,title,created_by_id,created_by_name,created_at,updated_at") \
            .order("updated_at", desc=True).limit(500).execute()
        rows = res.data or []
        for r in rows:
            r["can_edit"] = _ask_can_edit(r, user)
        return _ok(rows)
    except Exception as exc:
        print(f"  [error] ask_chats: {exc}")
        gap = _schema_gap(exc)
        if gap:
            raise HTTPException(status_code=503, detail=gap)
        raise HTTPException(status_code=500, detail="Server error")


@app.get("/api/ask/chats/{chat_id}")
def ask_chat(chat_id: str, user: dict = Depends(verify_jwt)):
    _ask_guard(user)
    if not _UUID_RE.match(chat_id):
        raise HTTPException(status_code=404, detail="Chat not found")
    try:
        res = get_client().table("ask_chats").select("*").eq("id", chat_id).execute()
        if not res.data:
            raise HTTPException(status_code=404, detail="Chat not found")
        chat = res.data[0]
        chat["can_edit"] = _ask_can_edit(chat, user)
        msgs = get_client().table("ask_messages") \
            .select("id,role,content,sources,steps,secs,asked_by,created_at") \
            .eq("chat_id", chat_id).order("created_at").execute()
        chat["messages"] = msgs.data or []
        return _ok(chat)
    except HTTPException:
        raise
    except Exception as exc:
        print(f"  [error] ask_chat: {exc}")
        gap = _schema_gap(exc)
        if gap:
            raise HTTPException(status_code=503, detail=gap)
        raise HTTPException(status_code=500, detail="Server error")


@app.patch("/api/ask/chats/{chat_id}")
def rename_ask_chat(chat_id: str, body: dict = Body(default={}), user: dict = Depends(verify_jwt)):
    _ask_guard(user)
    title = re.sub(r"\s+", " ", str(body.get("title") or "")).strip()[:120]
    if not title:
        raise HTTPException(status_code=400, detail="Give the chat a name.")
    try:
        _ask_chat_owner_or_admin(chat_id, user)
        get_client().table("ask_chats").update({"title": title}).eq("id", chat_id).execute()
        return _ok({"ok": True, "title": title})
    except HTTPException:
        raise
    except Exception as exc:
        print(f"  [error] rename_ask_chat: {exc}")
        raise HTTPException(status_code=500, detail="Server error")


@app.delete("/api/ask/chats/{chat_id}")
def delete_ask_chat(chat_id: str, user: dict = Depends(verify_jwt)):
    _ask_guard(user)
    try:
        _ask_chat_owner_or_admin(chat_id, user)
        get_client().table("ask_messages").delete().eq("chat_id", chat_id).execute()
        get_client().table("ask_chats").delete().eq("id", chat_id).execute()
        return _ok({"ok": True})
    except HTTPException:
        raise
    except Exception as exc:
        print(f"  [error] delete_ask_chat: {exc}")
        raise HTTPException(status_code=500, detail="Server error")


class _AskRecord:
    """Saving one exchange of a chat as it streams: the question before the
    answer starts, the answer (with its steps and cited emails) once it is done.

    Saving is never allowed to cost the answer. Each write is tried on its own;
    a failure is printed and reported once as a 'saved' event, and the answer
    carries on regardless.
    """

    def __init__(self, chat_id: str | None, question: str, user: dict):
        self.chat_id, self.question, self.user = chat_id, question, user
        self.text, self.steps, self.sources, self.secs = "", {}, [], None
        self.problem: str | None = None

    def _fail(self, where: str, exc: Exception) -> None:
        print(f"  [warn] ask chat not saved ({where}): {exc}")
        if not self.problem:
            self.problem = _schema_gap(exc) or "This chat could not be saved, so it will not appear in the history."

    def start(self) -> str | None:
        try:
            db = get_client()
            if self.chat_id and not _UUID_RE.match(self.chat_id):
                self.chat_id = None              # a mangled link: start a fresh one
            if self.chat_id:
                if not db.table("ask_chats").select("id").eq("id", self.chat_id).execute().data:
                    self.chat_id = None          # a deleted chat: start a fresh one
            if not self.chat_id:
                res = db.table("ask_chats").insert({
                    "title": _ask_title(self.question),
                    "created_by_id": str(self.user.get("sub") or "") or None,
                    "created_by_name": self.user.get("name") or self.user.get("email"),
                }).execute()
                self.chat_id = res.data[0]["id"]
            db.table("ask_messages").insert({
                "chat_id": self.chat_id, "role": "user", "content": self.question,
                "asked_by": self.user.get("name") or self.user.get("email"),
            }).execute()
        except Exception as exc:
            self._fail("question", exc)
        return self.chat_id

    def see(self, ev: dict) -> None:
        t = ev.get("t")
        if t == "text":
            self.text += ev.get("d") or ""
        elif t == "reset":
            self.text = ""
        elif t == "step" and ev.get("id"):
            self.steps[ev["id"]] = {k: ev.get(k) for k in ("id", "label", "state", "detail", "secs")}
        elif t == "sources":
            self.sources = ev.get("items") or []
        elif t == "done":
            self.secs = ev.get("secs")

    def finish(self) -> None:
        if not self.chat_id or not self.text.strip():
            return
        try:
            db = get_client()
            db.table("ask_messages").insert({
                "chat_id": self.chat_id, "role": "assistant", "content": self.text,
                "sources": self.sources or None, "steps": list(self.steps.values()) or None,
                "secs": self.secs,
            }).execute()
            db.table("ask_chats").update({"updated_at": datetime.now(timezone.utc).isoformat()}) \
                .eq("id", self.chat_id).execute()
        except Exception as exc:
            self._fail("answer", exc)


ASK_MAX_CHARS = 20_000


def _ask_saved_history(chat_id: str | None) -> list:
    """Every question and answer saved in this chat, oldest first, as
    [{"role", "content"}]. Empty when there's no chat yet or it can't be read."""
    if not chat_id or not _UUID_RE.match(chat_id):
        return []
    try:
        rows = get_client().table("ask_messages").select("role,content") \
            .eq("chat_id", chat_id).order("created_at").execute().data or []
        return [{"role": r["role"], "content": r.get("content") or ""} for r in rows
                if isinstance(r, dict) and r.get("role") in ("user", "assistant")]
    except Exception as exc:
        print(f"  [warn] ask history not loaded: {exc}")
        return []


@app.get("/api/ask/memory")
def ask_memory_list(user: dict = Depends(verify_jwt)):
    """What Ask remembers: this person's own notes and the team's."""
    _ask_guard(user)
    try:
        mine = get_client().table("ask_memory").select("id,about,note,user_id,user_name,created_at") \
            .eq("about", "person").eq("user_id", str(user.get("sub") or "")).order("created_at", desc=True).execute().data or []
        team = get_client().table("ask_memory").select("id,about,note,user_id,user_name,created_at") \
            .eq("about", "team").order("created_at", desc=True).execute().data or []
        return _ok({"mine": mine, "team": team})
    except Exception as exc:
        print(f"  [error] ask_memory_list: {exc}")
        gap = _schema_gap(exc)
        raise HTTPException(status_code=503 if gap else 500,
                            detail=gap or "Ask's memory couldn't be loaded. If it's new, run migrations/create_ask_memory.sql.")


@app.delete("/api/ask/memory/{note_id}")
def ask_memory_delete(note_id: str, user: dict = Depends(verify_jwt)):
    """Delete a note: your own, or a team one. Admins may delete any."""
    _ask_guard(user)
    if not _UUID_RE.match(note_id):
        raise HTTPException(status_code=404, detail="Note not found")
    rows = get_client().table("ask_memory").select("id,about,user_id").eq("id", note_id).execute().data or []
    if not rows:
        raise HTTPException(status_code=404, detail="Note not found")
    n = rows[0]
    if not (user.get("role") == "admin" or n["about"] == "team" or str(n.get("user_id")) == str(user.get("sub"))):
        raise HTTPException(status_code=403, detail="That note is someone else's.")
    get_client().table("ask_memory").delete().eq("id", note_id).execute()
    return _ok({"ok": True})


@app.post("/api/ask")
def ask(body: dict = Body(default={}), user: dict = Depends(verify_jwt)):
    """SPM Ask: answer a question from the whole inbox and the tracker.

    Streams server-sent events from ask_agent.run - steps as they happen, the
    answer as it is written, then the sources. Spending is not tracked here;
    the monthly cap belongs on the API key, in the Anthropic Console.
    """
    _ask_guard(user)
    question = str(body.get("question") or "").strip()
    if not question:
        raise HTTPException(status_code=400, detail="Type a question first.")
    # Long enough for a client's whole enquiry pasted in to be priced (44 items
    # ran to about 9,000 characters); longer than this, paste it in parts.
    if len(question) > ASK_MAX_CHARS:
        raise HTTPException(status_code=400,
                            detail=f"That question is too long - keep it under {ASK_MAX_CHARS:,} characters, or paste it in parts.")
    scope = body.get("scope") if body.get("scope") in ("both", "mail", "tracker") else "both"
    history = body.get("history") if isinstance(body.get("history"), list) else []
    if not os.environ.get("ANTHROPIC_API_KEY"):
        raise HTTPException(status_code=503, detail="No ANTHROPIC_API_KEY is configured.")

    import ask_agent
    chat_id = str(body.get("chat_id") or "").strip() or None
    # The whole saved chat is Ask's memory of this conversation - not just the
    # page's copy, which a reopened or long chat may only partly hold. The
    # page's copy stands in when the chat isn't saved (or can't be read).
    saved = _ask_saved_history(chat_id)
    if saved:
        history = saved

    def _gen():
        # The chat is saved as it goes (see _AskRecord); the first event says
        # which chat this exchange belongs to, so the page can show it.
        record = _AskRecord(chat_id, question, user)
        cid = record.start()
        if cid:
            yield f"data: {json.dumps({'t': 'chat', 'id': cid})}\n\n"
        # The asker's own saved formula, for gasket prices (price roles only).
        asker = {**user, "price_formula": _saved_formula(user)} if user.get("role") in _PRICE_ROLES else user
        try:
            for ev in ask_agent.run(question, history, scope, asker):
                record.see(ev)
                yield f"data: {json.dumps(ev, default=str)}\n\n"
        except Exception as exc:
            print(f"  [error] ask: {exc}")
            yield f"data: {json.dumps({'t': 'error', 'message': 'Something went wrong on the server.'})}\n\n"
        record.finish()
        if record.problem:
            yield f"data: {json.dumps({'t': 'saved', 'ok': False, 'message': record.problem})}\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(_gen(), media_type="text/event-stream", headers=_sse_headers())


@app.post("/api/emails/chat")
def email_chat(body: dict = Body(default={}), user: dict = Depends(verify_jwt)):
    order_id   = body.get("order_id", "")
    order_type = body.get("type", "chevron")
    messages   = body.get("messages", [])

    if not order_id or not messages:
        raise HTTPException(status_code=400, detail="order_id and messages required")
    if not os.environ.get("ANTHROPIC_API_KEY") and not os.environ.get("GROQ_API_KEY"):
        raise HTTPException(status_code=503, detail="No AI key configured (ANTHROPIC_API_KEY or GROQ_API_KEY)")

    summary_ctx = ""
    if messages and messages[0].get("role") == "assistant":
        summary_ctx = "\n\nINITIAL PO SUMMARY:\n" + messages[0]["content"]
        messages = messages[1:]
    messages = messages[-10:]

    po_number, so_number = _get_po_number(order_id, order_type)

    def _gen():
        try:
            ctx_result    = [None]
            email_result  = [None]
            memory_result = [None]
            def _f_ctx():    ctx_result[0]    = _build_order_context(order_id, order_type)
            def _f_emails(): email_result[0]  = _build_email_context(order_id, order_type, po_number, so_number)
            def _f_memory(): memory_result[0] = _load_ai_memory(order_id, order_type)
            t1 = threading.Thread(target=_f_ctx,    daemon=True)
            t2 = threading.Thread(target=_f_emails, daemon=True)
            t3 = threading.Thread(target=_f_memory, daemon=True)
            t1.start(); t2.start(); t3.start()
            t1.join();  t2.join();  t3.join()

            order_ctx   = ctx_result[0]   or ""
            thread_text = email_result[0] or ""
            memory_text = memory_result[0] or ""
            order_section  = f"=== ORDER RECORD ===\n{order_ctx}\n\n" if order_ctx else ""
            thread_section = f"=== EMAIL THREAD ===\n{thread_text}" if thread_text else "=== EMAIL THREAD ===\n(No emails captured yet)"
            memory_section = f"\n\n=== PRIOR KNOWLEDGE FROM MEMORY ===\n{memory_text}" if memory_text else ""

            system_content = (
                f"{_SPM_CONTEXT}\n\n"
                "You are a procurement assistant for the SPM team.\n"
                "Rules:\n"
                "- Answer in plain, simple English. No jargon. Short sentences.\n"
                "- The EMAIL THREAD is the ground truth for what is actually happening — always use it first when answering questions about current state, where goods are, what was said, or what is unresolved.\n"
                "- The ORDER RECORD is reliable for reference data only: PO numbers, MESC codes, PO value, line item quantities, and key milestone dates stamped by the system.\n"
                "- If the email trail contradicts the ORDER RECORD status, trust the emails — the DB status is often behind reality.\n"
                "- Only state facts visible in the EMAIL THREAD or ORDER RECORD. If the answer is not there, say so — do not guess.\n"
                "- Keep replies short. Two or three sentences is usually enough.\n\n"
                f"{order_section}"
                f"{thread_section}"
                f"{memory_section}"
                f"{summary_ctx}"
            )

            for chunk in _ai_stream(messages, system=system_content):
                yield f"data: {json.dumps({'c': chunk})}\n\n"
            yield "data: [DONE]\n\n"

        except _GroqRateLimit:
            yield f"data: {json.dumps({'c': '__RATE_LIMIT__'})}\n\n"
            yield "data: [DONE]\n\n"
        except Exception as exc:
            print(f"  [error] email_chat: {exc}")
            yield "data: [DONE]\n\n"

    return StreamingResponse(_gen(), media_type="text/event-stream", headers=_sse_headers())


# ── SSE stream ─────────────────────────────────────────────────────────────────

@app.get("/api/sse")
async def sse_stream(token: str = Query(default="")):
    user = _verify_token(token) if token else None
    if not user:
        raise HTTPException(status_code=401, detail="unauthorized")
    q: asyncio.Queue = asyncio.Queue(maxsize=100)
    _sse_clients.add(q)
    async def _gen():
        try:
            yield f"data: {json.dumps({'type': 'connected'})}\n\n"
            while True:
                try:
                    msg = await asyncio.wait_for(q.get(), timeout=25.0)
                    yield msg
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            _sse_clients.discard(q)
    return StreamingResponse(_gen(), media_type="text/event-stream", headers=_sse_headers())


# ── Mention notifications ───────────────────────────────────────────────────────

@app.get("/api/notifications/mentions")
def get_mention_notifs(since: str = "", user: dict = Depends(verify_jwt)):
    try:
        user_id  = user.get("sub", "")
        user_res = get_client().table("users").select("role").eq("id", user_id).execute()
        role     = (user_res.data[0].get("role") if user_res.data else None) or "user"
        q = (
            get_client().table("po_comments")
            .select("id,order_id,nlng_order_id,author_name,body,created_at")
            .filter("mentioned_roles", "cs", "{" + role + "}")
        )
        if since:
            q = q.gt("created_at", since)
        result = q.order("created_at", desc=True).limit(20).execute()
        return _ok(result.data or [])
    except Exception:
        raise HTTPException(status_code=500, detail="Server error")


# ── Comments ───────────────────────────────────────────────────────────────────

@app.get("/api/comments")
def get_comments(order_id: str, type: str = "chevron", user: dict = Depends(verify_jwt)):
    try:
        col    = "nlng_order_id" if type == "nlng" else "order_id"
        result = get_client().table("po_comments").select(
            "id,user_id,author_name,author_role,body,mentioned_roles,is_system_event,created_at"
        ).eq(col, order_id).order("created_at", desc=False).execute()
        return _ok(result.data or [])
    except Exception:
        raise HTTPException(status_code=500, detail="Server error")


@app.post("/api/comments")
def post_comment(body: dict = Body(default={}), user: dict = Depends(verify_jwt)):
    try:
        order_id   = str(body.get("order_id", "")).strip()
        order_type = str(body.get("type", "chevron")).strip()
        text       = str(body.get("body", "")).strip()
        if not order_id or not text:
            raise HTTPException(status_code=400, detail="order_id and body required")
        user_id  = user.get("sub", "")
        user_res = get_client().table("users").select("full_name,role").eq("id", user_id).execute()
        if not user_res.data:
            raise HTTPException(status_code=404, detail="user not found")
        u           = user_res.data[0]
        author_name = u.get("full_name") or "Unknown"
        author_role = u.get("role") or "user"
        import re as _re
        _valid_roles = {"admin","procurement","warehouse","expeditor","accounts"}
        mentions = list({m.lower() for m in _re.findall(r'@(\w+)', text) if m.lower() in _valid_roles})
        col  = "nlng_order_id" if order_type == "nlng" else "order_id"
        row  = {col: order_id, "user_id": user_id,
                "author_name": author_name, "author_role": author_role,
                "body": text, "mentioned_roles": mentions, "is_system_event": False}
        result = get_client().table("po_comments").insert(row).execute()
        inserted = result.data[0] if result.data else {"ok": True}
        _sse_broadcast("new_comment", {"order_id": order_id, "order_type": order_type, "comment": inserted})
        return _ok(inserted)
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=500, detail="Server error")


@app.patch("/api/comments/{comment_id}")
def patch_comment(comment_id: str, body: dict = Body(default={}), user: dict = Depends(verify_jwt)):
    try:
        text = str(body.get("body", "")).strip()
        if not text:
            raise HTTPException(status_code=400, detail="body required")
        user_id = user.get("sub", "")
        exists  = get_client().table("po_comments").select("id,user_id").eq("id", comment_id).execute()
        if not exists.data:
            raise HTTPException(status_code=404, detail="comment not found")
        if exists.data[0].get("user_id") != user_id and user.get("role") != "admin":
            raise HTTPException(status_code=403, detail="cannot edit another user's comment")
        get_client().table("po_comments").update({"body": text}).eq("id", comment_id).execute()
        return _ok({"ok": True})
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=500, detail="Server error")


@app.delete("/api/comments/{comment_id}")
def delete_comment(comment_id: str, user: dict = Depends(verify_jwt)):
    try:
        user_id = user.get("sub", "")
        exists  = get_client().table("po_comments").select("id,user_id").eq("id", comment_id).execute()
        if not exists.data:
            raise HTTPException(status_code=404, detail="comment not found")
        if exists.data[0].get("user_id") != user_id and user.get("role") != "admin":
            raise HTTPException(status_code=403, detail="cannot delete another user's comment")
        get_client().table("po_comments").delete().eq("id", comment_id).execute()
        return _ok({"ok": True})
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=500, detail="Server error")


# ── Order field patches ────────────────────────────────────────────────────────

def _patch_field_logic(table: str, row_id: str, field: str, body: dict) -> Response:
    try:
        if field not in body:
            raise HTTPException(status_code=400, detail=f"{field} key required")
        value = body[field]
        if value is not None:
            value = str(value).strip() or None
        exists = get_client().table(table).select("id").eq("id", row_id).execute()
        if not exists.data:
            raise HTTPException(status_code=404, detail="not found")
        result = get_client().table(table).update({field: value}).eq("id", row_id).execute()
        if not result.data:
            raise HTTPException(status_code=500, detail="update failed — no rows affected")
        return _ok({"ok": True})
    except HTTPException:
        raise
    except Exception as exc:
        print(f"  [error] _patch_field_logic: {exc}")
        raise HTTPException(status_code=500, detail="Server error")


@app.patch("/api/orders/{order_id}/req_number")
def patch_order_req_number(order_id: str, body: dict = Body(default={}), user: dict = Depends(verify_jwt)):
    return _patch_field_logic("orders", order_id, "req_number", body)


@app.patch("/api/nlng_orders/{order_id}/enquiry_number")
def patch_nlng_enquiry_number(order_id: str, body: dict = Body(default={}), user: dict = Depends(verify_jwt)):
    return _patch_field_logic("nlng_orders", order_id, "enquiry_number", body)


# ── Alerts ─────────────────────────────────────────────────────────────────────

# Known-good processed_emails results — anything else (including a value
# never seen before) counts as suspicious, so a brand-new typo or misroute
# in one of the email listeners surfaces on its own instead of needing
# another manual patch every time a new one is discovered.
_EMAIL_OK_RESULTS = {
    "created_order", "spm_po_sent", "so_acknowledged", "so_sent_to_warehouse",
    "flex_dispatch_ready", "ready_for_dispatch", "dispatched", "duplicate_so",
    "nlng_po_created", "nlng_spm_po_stamped", "flexitallic_so_stamped",
    "delivery_requested", "dispatch_instructions_sent", "freight_forwarder_received",
    "delivered", "processed", "followup",  # warehouse_reply_parser.py successes
    # Explicit "nothing to do here" markers — not a bare default fallback,
    # so they don't belong in the report (unlike a bare "no_match", which
    # can also mean a handler genuinely failed to find its match).
    "rescan_checked_no_match", "skipped_irrelevant",
    # A Chevron cancellation for a PO with no order yet, kept for when it has
    # one (imap_listener). Usually an old PO that never will - not a problem.
    "cancellation_parked",
}
# Even a "good" result value counts as suspicious if its own notes admit
# nothing actually got stamped — the exact shape a subject-matching typo
# produces: lands in the right-looking category, but zero real effect.
_EMAIL_ZERO_EFFECT_RE = re.compile(r"\b0\s+(order|Chevron PO|line item)", re.IGNORECASE)


def _suspicious_emails(hours: int = 24) -> list[dict]:
    """Emails processed in the last `hours` whose outcome doesn't look clean."""
    since = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    rows = (
        get_client().table("processed_emails")
        .select("id,sender,subject,processing_result,raw_notes,processed_at")
        .gte("processed_at", since)
        .order("processed_at", desc=True)
        .execute().data or []
    )
    out = []
    for r in rows:
        result = r.get("processing_result") or ""
        notes = r.get("raw_notes") or ""
        if result not in _EMAIL_OK_RESULTS or _EMAIL_ZERO_EFFECT_RE.search(notes):
            out.append({
                "id": r["id"], "sender": r.get("sender"), "subject": r.get("subject"),
                "result": result, "notes": notes, "at": r.get("processed_at"),
            })
    return out


@app.get("/api/flexitallic_history")
def get_flexitallic_history(user: dict = Depends(verify_jwt)):
    """Historical SPM -> Flexitallic purchase orders with their sales orders.

    Reads scratch_flexitallic_history, reconstructed from Flexitallic's own
    acknowledgement emails back to 2024. Separate from the orders tables on
    purpose: this is a point-in-time reconstruction for the Flexitallic
    investment review, not live pipeline data.
    """
    try:
        rows: list[dict] = []
        start = 0
        while True:
            page = (get_client().table("scratch_flexitallic_history")
                    .select("so_number,so_date,order_value,currency,spm_po_ref,"
                            "spm_po_reference,customer,customer_po_numbers,"
                            "line_item_count,line_items,po_value,po_currency,"
                            "po_date,po_line_items,po_pdf_url,so_pdf_url")
                    .order("so_date")
                    .range(start, start + 999).execute().data or [])
            rows.extend(page)
            if len(page) < 1000:
                break
            start += 1000
        # Sterling sales orders are stored in GBP. Convert each at the rate on
        # its own SO date (ECB reference rate) so a 2024 order is not valued at
        # 2026's exchange rate. The page falls back to today's live rate for any
        # row left without usd_value.
        try:
            from fx_history import rate_on
            for r in rows:
                cur = (r.get("currency") or "USD").upper()
                if cur != "USD" and r.get("order_value") is not None:
                    rate = rate_on(cur, r.get("so_date"))
                    r["usd_value"] = round(float(r["order_value"]) / rate, 2) if rate else None
        except Exception as fx_exc:
            print(f"  [warn] dated conversion for Flexitallic history failed: {fx_exc}")
        return rows
    except Exception as exc:
        print(f"  [error] get_flexitallic_history: {exc}")
        raise HTTPException(status_code=500, detail="Could not load Flexitallic history")


@app.get("/api/flexitallic_status")
def get_flexitallic_status(user: dict = Depends(verify_jwt)):
    """How fresh the Suppliers page is.

    last_checked is the listener's heartbeat - it re-saves its cursor on every
    pass, so this stops moving if the listener stops. newest_so_date is the
    latest acknowledgement actually loaded. Showing both on the page is what
    stops anyone reading a stale snapshot as live figures.
    """
    try:
        cur = (get_client().table("sync_state").select("updated_at")
               .eq("account", "gmail_flex_history").execute().data or [])
        newest = (get_client().table("scratch_flexitallic_history").select("so_date")
                  .order("so_date", desc=True).limit(1).execute().data or [])
        return {
            "last_checked": cur[0]["updated_at"] if cur else None,
            "newest_so_date": newest[0]["so_date"] if newest else None,
        }
    except Exception as exc:
        print(f"  [error] get_flexitallic_status: {exc}")
        raise HTTPException(status_code=500, detail="Could not load Flexitallic status")


@app.get("/api/client_po_values")
def get_client_po_values(user: dict = Depends(verify_jwt)):
    """What the end client paid SPM, keyed by the client's own PO number.

    Kept separate from the Flexitallic history rather than folded into it:
    one SPM purchase order regularly bundles several client POs, and the same
    client PO can appear on more than one sales order, so a value stored per
    row would be double counted. The page sums them per PO number.

    Returns an empty list if the scratch table has not been created yet, so
    the Suppliers page still renders without it.
    """
    try:
        rows: list[dict] = []
        start = 0
        while True:
            page = (get_client().table("scratch_client_po_values")
                    .select("po_number,client,po_value,currency,po_date,req_number,source")
                    .range(start, start + 999).execute().data or [])
            rows.extend(page)
            if len(page) < 1000:
                break
            start += 1000
        return rows
    except Exception as exc:
        print(f"  [warn] get_client_po_values: {exc}")
        return []


@app.get("/api/alerts")
def get_alerts(user: dict = Depends(verify_jwt)):
    CLOSED = {"delivered", "cancelled", "closed"}
    try:
        now       = datetime.now(timezone.utc)
        two_h_ago = (now - timedelta(hours=2)).isoformat()
        today     = now.date()
        SKIP      = CLOSED | {"paid", "invoiced", "waybill_received"}

        chev_all = (get_client().table("orders")
                    .select("id,buyer_po_number,buyer_name,promised_date,required_delivery_date,"
                            "delivered_at,overall_status,created_at,delivery_requested_at")
                    .execute().data or [])
        nlng_all = (get_client().table("nlng_orders")
                    .select("id,po_number,promised_date,required_delivery_date,"
                            "delivered_at,overall_status,created_at")
                    .execute().data or [])

        chev_new    = [o for o in chev_all if (o.get("created_at") or "") >= two_h_ago]
        chev_delreq = [o for o in chev_all if (o.get("delivery_requested_at") or "") >= two_h_ago]
        nlng_new    = [o for o in nlng_all if (o.get("created_at") or "") >= two_h_ago]

        critical: list = []
        new_pos: list  = []
        del_reqs: list = []

        def _days_left(o: dict) -> int | None:
            d = o.get("promised_date") or o.get("required_delivery_date")
            if not d:
                return None
            try:
                return (datetime.fromisoformat(d[:10]).date() - today).days
            except Exception:
                return None

        for o in chev_all:
            if o.get("delivered_at") or o.get("overall_status") in SKIP:
                continue
            dl = _days_left(o)
            if dl is not None and dl < 7:
                critical.append({"id": "chev-" + str(o["id"]), "po": o.get("buyer_po_number"), "buyer": o.get("buyer_name"), "days_left": dl})

        for o in chev_new:
            new_pos.append({"id": "chev-" + str(o["id"]), "po": o.get("buyer_po_number"), "buyer": o.get("buyer_name")})

        for o in chev_delreq:
            del_reqs.append({"id": "chev-" + str(o["id"]), "po": o.get("buyer_po_number")})

        for o in nlng_all:
            if o.get("delivered_at") or o.get("overall_status") in CLOSED:
                continue
            dl = _days_left(o)
            if dl is not None and dl < 7:
                critical.append({"id": "nlng-" + str(o["id"]), "po": o.get("po_number"), "buyer": "NLNG", "days_left": dl})

        for o in nlng_new:
            new_pos.append({"id": "nlng-" + str(o["id"]), "po": o.get("po_number"), "buyer": "NLNG"})

        return _ok({
            "critical": critical, "new_pos": new_pos, "delivery_requests": del_reqs,
            "suspicious_emails": _suspicious_emails(),
        })
    except Exception:
        raise HTTPException(status_code=500, detail="Server error")


# ── Quotations ─────────────────────────────────────────────────────────────────

_UOM_MAP = {
    "EA": "EA", "EACH": "EA", "RL": "ROLL", "ROLL": "ROLL",
    "ST": "SET", "SET": "SET", "PK": "PACK", "PACK": "PACK",
    "MTR": "MTR", "METER": "MTR", "GL": "GL", "GALLON": "GL", "BOX": "BOX",
    "GA": "GL", "GAL": "GL", "RE": "ROLL", "REEL": "ROLL", "PC": "PC", "PCS": "PC",
    "PIECE": "PC",
}


def _norm_uom(raw) -> str:
    if not raw:
        return "EA"
    code = str(raw).split(":")[0].strip().upper()
    return _UOM_MAP.get(code, code[:4])


# Which client a quote is ultimately for. Only used to preselect the dropdown -
# the same supplier quote can be raised for any customer, so an unrecognised
# name leaves the field blank for the user to choose rather than guessing.
_END_USER_CLIENTS = [
    ("chevron", r"\bCHEVRON\b|\bC\.?N\.?L\.?\b"),
    ("nlng",    r"\bN\.?L\.?N\.?G\.?\b"),
    ("seplat",  r"\bSEPLAT\b"),
    ("exxon",   r"\bEXXON\b|\bMOBIL\b"),
    ("total",   r"\bTOTAL\s*ENERGIES\b|\bTOTALENERGIES\b"),
]

_CHARGE_RE = re.compile(
    r"\b(CRATE|CRATING|PACKING|PACKAGING|FREIGHT|CARRIAGE|SHIPPING|DELIVERY|HANDLING)\b",
    re.IGNORECASE)
_TOTAL_ROW_RE = re.compile(r"\b(SUB\s*TOTAL|SUBTOTAL|TOTAL|GRAND\s*TOTAL|TOTAL\s*PCS)\b",
                           re.IGNORECASE)


def _num(value):
    """A number from a spreadsheet cell, or None. Tolerates '1,234.50' and '£12'."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = re.sub(r"[^\d.\-]", "", str(value).replace(",", ""))
    try:
        return float(text) if text not in ("", "-", ".") else None
    except ValueError:
        return None


def _parse_supplier_quote_xlsx(rows: list, original_filename: str = "") -> dict | None:
    """Parse a supplier's priced quotation workbook.

    The shape is a title block, then a table:

        Rollstud Limited - Quotation SEPNU-696691-BOLTS
        Ref: QABD05693EF | End user: Seplat Energy | Prices in GBP (£), Ex-Works
        S/N | DESCRIPTION | SIZE (IN) | QTY | UoM | UNIT PRICE (£) | AMOUNT (£)

    The header is NOT on the first row, which is what separates this from the
    S/N enquiry sheet handled above - that one keys off row 1 and returns None
    here. Size is folded into the description because the quote form has no
    size column, and a trailing charge line such as "FUMIGATED CRATE (£) 150"
    is carried through as its own item so the imported total still matches the
    supplier's.

    Returns None when the sheet is not this shape.
    """
    if not rows:
        return None

    header_idx = col = None
    for idx, row in enumerate(rows[:15]):
        cells = [str(c or "").strip().upper() for c in row]
        if not any(cells):
            continue
        found = {
            "desc":  next((i for i, h in enumerate(cells) if "DESC" in h), None),
            "qty":   next((i for i, h in enumerate(cells) if h.startswith("QTY") or "QUANTITY" in h), None),
            "price": next((i for i, h in enumerate(cells)
                           if "UNIT PRICE" in h or "UNIT COST" in h or h.startswith("PRICE")), None),
            "amount": next((i for i, h in enumerate(cells)
                            if "AMOUNT" in h or h.startswith("TOTAL")), None),
            "size":  next((i for i, h in enumerate(cells) if h.startswith("SIZE")), None),
            "uom":   next((i for i, h in enumerate(cells) if h in ("UOM", "U.O.M", "UOM.") or "UNIT OF" in h), None),
            "sn":    next((i for i, h in enumerate(cells) if h in ("S/N", "SN", "#", "ITEM", "ITEM NO")), None),
        }
        if found["desc"] is not None and found["qty"] is not None and (
                found["price"] is not None or found["amount"] is not None):
            header_idx, col = idx, found
            break
    if header_idx is None:
        return None
    if header_idx == 0:
        return None          # row-1 headers belong to the S/N enquiry parser

    head_text = " ".join(str(c or "") for r in rows[:header_idx] for c in r)
    header_text = " ".join(str(c or "") for c in rows[header_idx])
    hay = head_text + " " + header_text

    currency = "USD"
    if re.search(r"£|\bGBP\b", hay):
        currency = "GBP"
    elif re.search(r"₦|\bNGN\b|\bNAIRA\b", hay):
        currency = "NGN"

    client = ""
    end_user = re.search(r"End\s*user\s*[:\-]\s*([^|•\n]+)", head_text, re.IGNORECASE)
    if end_user:
        for key, pattern in _END_USER_CLIENTS:
            if re.search(pattern, end_user.group(1), re.IGNORECASE):
                client = key
                break

    line_items, charges = [], []
    for row in rows[header_idx + 1:]:
        cell = lambda k: row[col[k]] if col[k] is not None and col[k] < len(row) else None
        desc = str(cell("desc") or "").strip()
        qty, price = _num(cell("qty")), _num(cell("price"))
        amount = _num(cell("amount"))
        joined = " ".join(str(c or "") for c in row)

        if desc and qty and (price is not None or amount is not None):
            size = str(cell("size") or "").strip()
            unit = price if price is not None else (amount / qty if qty else 0)
            line_items.append({
                "description": f"{desc} - {size}" if size else desc,
                "quantity": qty,
                "uom": _norm_uom(cell("uom")) if col["uom"] is not None else "PC",
                "unit_price": round(unit, 4),
                "tax_rate": 0,
                "line_total": round(amount if amount is not None else unit * qty, 2),
            })
            continue

        # Past the items: a charge line keeps the total honest, a totals line
        # ends the table.
        if _CHARGE_RE.search(joined):
            value = next((v for v in (_num(c) for c in row) if v), None)
            if value:
                label = next((str(c).strip() for c in row
                              if c and _CHARGE_RE.search(str(c))), "Charge")
                charges.append({
                    "description": re.sub(r"\s*\([^)]*\)\s*$", "", label).strip().title(),
                    "quantity": 1, "uom": "EA", "unit_price": round(value, 2),
                    "tax_rate": 0, "line_total": round(value, 2),
                })
        elif line_items and _TOTAL_ROW_RE.search(joined):
            continue

    if not line_items:
        return None
    line_items.extend(charges)

    title = str(rows[0][0] or "").strip() if rows and rows[0] else ""
    supplier = re.split(r"\s+[-–—]\s+|\s+Quotation\b", title)[0].strip() if title else ""
    reference = ""
    for candidate in (title, original_filename):
        m = re.search(r"\b([A-Z]{2,6}[A-Z0-9]*-\d{4,}[A-Z0-9\-]*)\b", str(candidate or ""))
        if m:
            reference = m.group(1)
            break
    lead = re.search(r"Delivery\s*[:\-]\s*([^•|\n]+)", head_text + " " +
                     " ".join(str(c or "") for r in rows[header_idx + 1:] for c in r),
                     re.IGNORECASE)

    return {
        "client": client,
        "reference_po": reference,
        "subject": f"QUOTATION FOR {reference}" if reference else "",
        "manufacturer": supplier,
        "lead_time": lead.group(1).strip()[:60] if lead else "",
        "currency": currency,
        "count": len(line_items),
        "line_items": line_items,
    }


def _parse_chevron_catalog_xlsx(rows: list, original_filename: str = "") -> dict | None:
    """Parse Chevron's "Catalog Review" price-request workbook.

    A third Chevron shape, alongside the GEP bid sheet and the S/N-description
    enquiry. Chevron sends their catalogue extract and asks SPM to price it:

        S/N | Item Number | JDE Description | Manufacturer | Part Number |
        UoM | Category | Currency

    There is no quantity and no price column - those are what SPM fills in -
    so every row imports at qty 1 and price 0, ready to be priced.

    The Item Number is Chevron's catalogue number and is the thing they match
    a quote back against. It goes into product_no, but that column is hidden
    on non-NLNG quotes, so it is also prefixed onto the description where it
    stays visible.

    Returns None if the sheet is not this format.
    """
    if not rows:
        return None

    header = [str(c or "").strip().upper() for c in rows[0]]
    if not header:
        return None

    def _find(*needles, exact=False):
        for i, h in enumerate(header):
            for n in needles:
                if (h == n) if exact else (n in h):
                    return i
        return None

    col_sn = _find("S/N", "SN", "#", exact=True)
    col_item = _find("ITEM NUMBER", "ITEM NO", "ITEM #")
    col_desc = _find("DESCRIPTION")
    # All three are required: the S/N-plus-description enquiry format has no
    # Item Number column, and the GEP bid sheet has no plain header row, so
    # demanding all three keeps the three Chevron shapes apart.
    if col_sn is None or col_item is None or col_desc is None:
        return None

    col_mfr = _find("MANUFACTURER", "MFR")
    col_part = _find("PART NUMBER", "PART NO")
    col_uom = _find("UOM", "UNIT OF")
    col_cur = _find("CURRENCY")
    col_cat = _find("CATEGORY")

    def _cell(row, idx):
        if idx is None or idx >= len(row):
            return ""
        v = row[idx]
        return "" if v is None else str(v).strip()

    def _meaningful(v):
        # Chevron writes a literal 0 in Manufacturer / Part Number when there
        # is nothing to say, so a bare zero is not a part number.
        return v and v not in ("0", "0.0", "-", "N/A", "NA")

    currency = "USD"
    line_items = []
    for row in rows[1:]:
        if not row or not any(row):
            continue
        sn_raw = _cell(row, col_sn)
        try:
            item_no = int(float(sn_raw))
        except (TypeError, ValueError):
            continue          # header repeats, notes and totals all land here

        item_number = _cell(row, col_item)
        desc = _cell(row, col_desc)
        part = _cell(row, col_part)
        mfr = _cell(row, col_mfr)

        parts = []
        if item_number:
            parts.append(item_number)
        if desc:
            parts.append(desc)
        # Only add these when they say something the description does not.
        if _meaningful(mfr) and mfr.upper() not in desc.upper():
            parts.append(f"MFR: {mfr}")
        if _meaningful(part) and part.upper() not in desc.upper():
            parts.append(f"P/N: {part}")
        full_desc = "  ".join(parts).strip()

        cur = _cell(row, col_cur).upper()
        if cur in ("USD", "NGN", "GBP", "EUR"):
            currency = cur

        line_items.append({
            "item_no":     item_no,
            "product_no":  item_number,
            "description": full_desc,
            "manufacturer": mfr if _meaningful(mfr) else "",
            "part_number": part if _meaningful(part) else "",
            "category":    _cell(row, col_cat),
            "uom":         _norm_uom(_cell(row, col_uom)) if col_uom is not None else "EA",
            "quantity":    1,
            "unit_price":  0,
            "tax_rate":    0,
            "line_total":  0,
        })

    if not line_items:
        return None

    reference = ""
    if original_filename:
        base = original_filename.rsplit(".", 1)[0]
        base = re.sub(r"\s*\(\d+\)\s*$", "", base).strip()   # "Catalog Review (1)"
        reference = base
    subject = f"QUOTATION FOR {reference.upper()}" if reference else "QUOTATION"

    return {
        "client":          "chevron",
        "client_name":     "Chevron Nigeria Limited",
        "reference_po":    reference,
        "subject":         subject,
        "bill_to_company": "Chevron Nigeria Limited",
        "currency":        currency,
        "count":           len(line_items),
        "line_items":      line_items,
    }


def _parse_sn_desc_xlsx(rows: list, original_filename: str = "") -> dict | None:
    """Parse enquiry files with S/N · DESCRIPTION · UoM · QTY · UNIT PRICE · TOTAL format.

    The spec text lines that follow each item row (after "Specifications:") are joined
    and used as the description. Prices are carried over from the file.
    Returns None if the sheet doesn't match this format.
    """
    if not rows:
        return None

    # Detect by header row: col 0 = "S/N" or "#", col 1 contains "DESC"
    h0 = str(rows[0][0] or "").strip().upper()
    h1 = str(rows[0][1] or "").strip().upper() if len(rows[0]) > 1 else ""
    if h0 not in ("S/N", "#", "SN") or "DESC" not in h1:
        return None

    header = [str(c or "").strip().upper() for c in rows[0]]
    col_sn    = next((i for i, h in enumerate(header) if h in ("S/N", "#", "SN")), None)
    col_desc  = next((i for i, h in enumerate(header) if "DESC" in h), None)
    col_uom   = next((i for i, h in enumerate(header) if "UOM" in h or "UNIT OF" in h), None)
    col_qty   = next((i for i, h in enumerate(header) if "QTY" in h or "QUANTITY" in h), None)
    col_price = next((i for i, h in enumerate(header) if "UNIT PRICE" in h or "UNIT COST" in h), None)
    col_total = next((i for i, h in enumerate(header) if "TOTAL" in h), None)

    if col_sn is None or col_desc is None:
        return None

    currency = "USD"
    if col_price is not None:
        ph = header[col_price]
        if "NGN" in ph or "₦" in ph:
            currency = "NGN"
        elif "GBP" in ph or "£" in ph:
            currency = "GBP"

    client_name = ""
    if original_filename:
        base = original_filename.rsplit(".", 1)[0]
        for suffix in ("QUOTATION", "QUOTE", "RFQ", "ENQUIRY", "INQUIRY", "ORDER"):
            if base.upper().endswith(suffix):
                base = base[:-(len(suffix))].strip(" -_")
                break
        client_name = base.strip()

    line_items = []
    current: dict | None = None
    spec_lines: list[str] = []

    def _flush():
        if current is None:
            return
        spec_text = " ".join(spec_lines).strip()
        desc = spec_text if spec_text else current["short_desc"]
        line_items.append({
            "item_no":     current["sn"],
            "description": desc,
            "uom":         current["uom"],
            "quantity":    current["qty"],
            "unit_price":  current["unit_price"],
            "tax_rate":    0,
            "line_total":  current["line_total"],
        })

    for row in rows[1:]:
        if not row or not any(row):
            continue
        first = row[0]
        # Stop at footer rows
        if isinstance(first, str) and any(kw in first.upper() for kw in ("TOTAL", "VAT", "SUB")):
            break

        # Item row: numeric S/N in col 0
        try:
            sn = int(float(first))
            _flush()
            spec_lines = []

            short_desc = str(row[col_desc] or "").strip() if col_desc is not None and len(row) > col_desc else ""
            uom = "EA"
            if col_uom is not None and len(row) > col_uom and row[col_uom]:
                uom = _norm_uom(row[col_uom])
            qty = 1.0
            if col_qty is not None and len(row) > col_qty and row[col_qty] is not None:
                try:
                    qty = float(row[col_qty]) or 1.0
                except (TypeError, ValueError):
                    pass
            unit_price = 0.0
            if col_price is not None and len(row) > col_price and row[col_price] is not None:
                try:
                    unit_price = float(row[col_price])
                except (TypeError, ValueError):
                    pass
            line_total = round(qty * unit_price, 2)
            if col_total is not None and len(row) > col_total and row[col_total] is not None:
                try:
                    line_total = float(row[col_total])
                except (TypeError, ValueError):
                    pass
            current = {"sn": sn, "short_desc": short_desc, "uom": uom,
                       "qty": qty, "unit_price": unit_price, "line_total": line_total}

        except (TypeError, ValueError):
            # Spec / continuation row — col 0 is None
            if current is None:
                continue
            if col_desc is not None and len(row) > col_desc:
                text = str(row[col_desc] or "").strip()
                if text and text.lower() != "specifications:":
                    spec_lines.append(text)

    _flush()

    subject = f"QUOTATION FOR {client_name}" if client_name else "QUOTATION"
    return {
        "client":          "others",
        "client_name":     client_name,
        "reference_po":    "",
        "subject":         subject,
        "bill_to_company": client_name,
        "currency":        currency,
        "count":           len(line_items),
        "line_items":      line_items,
    }


@app.get("/api/quotations")
def get_quotations(user: dict = Depends(verify_jwt)):
    try:
        res = get_client().table("quotations").select("*").order("created_at", desc=True).execute()
        return _ok(res.data or [])
    except Exception as exc:
        print(f"  [error] get_quotations: {exc}")
        raise HTTPException(status_code=500, detail="Server error")


# ── Paste a table into a quote ───────────────────────────────────────────────
# A table copied from an email, Word or Excel arrives with its structure and
# the quote form reads it itself. Text copied out of a PDF loses the table:
# columns run together and each description wraps over several lines. This
# asks Claude to rebuild the table - headings and rows, the words unchanged -
# and the form then matches the columns exactly as it does for a real table.
PASTE_MODEL = os.environ.get("PASTE_MODEL", "claude-opus-5-5")
_PASTE_MAX_CHARS = 30_000

_PASTE_SCHEMA = {
    "type": "object",
    "properties": {
        "headers": {"type": "array", "items": {"type": "string"}},
        "rows": {"type": "array", "items": {"type": "array", "items": {"type": "string"}}},
    },
    "required": ["headers", "rows"],
    "additionalProperties": False,
}

_PASTE_PROMPT = """This text was copied out of a PDF, an enquiry or quotation listing items to buy. Copying from a PDF loses the table: columns run together, and one item's description wraps over several lines. Rebuild the table.

- headers: the column headings as the document has them (e.g. "Material", "Description", "Qty", "UOM", "Unit Price"). If there are none, name the columns plainly: Item, Product No, Description, UOM, Qty, Unit Price.
- rows: one row per item, one cell per heading, in the same order.
- Join all the lines that belong to one item's description into its Description cell, keeping each original line on its own line (separate them with a newline).
- Copy the words and numbers exactly. Never invent, correct or fill in a value; leave a cell empty if the item has none.
- Leave out anything that isn't an item row: letter text, page headers and footers, totals.

The copied text:
"""


@app.post("/api/quotations/parse-paste")
def parse_paste(body: dict = Body(default={}), user: dict = Depends(verify_jwt)):
    text = str(body.get("text") or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="Nothing was pasted.")
    if len(text) > _PASTE_MAX_CHARS:
        raise HTTPException(status_code=400, detail="That's too much text to read at once - paste the table in two parts.")
    if not os.environ.get("ANTHROPIC_API_KEY"):
        raise HTTPException(status_code=503, detail="No ANTHROPIC_API_KEY is configured.")
    import anthropic
    try:
        res = anthropic.Anthropic().messages.create(
            model=PASTE_MODEL, max_tokens=16000,
            output_config={"effort": "low", "format": {"type": "json_schema", "schema": _PASTE_SCHEMA}},
            # The fixed instructions are cached; the pasted text follows them.
            messages=[{"role": "user", "content": [
                {"type": "text", "text": _PASTE_PROMPT, "cache_control": {"type": "ephemeral"}},
                {"type": "text", "text": text}]}],
        )
    except anthropic.APIError as exc:
        print(f"  [error] parse_paste: {exc}")
        raise HTTPException(status_code=502, detail="The table reader didn't answer. Try again in a moment.")
    if res.stop_reason == "refusal":
        raise HTTPException(status_code=422, detail="The table reader declined this text.")
    if res.stop_reason == "max_tokens":
        raise HTTPException(status_code=422, detail="That table is too long to read at once - paste it in two parts.")
    try:
        data = json.loads(next(b.text for b in res.content if b.type == "text"))
    except Exception:
        raise HTTPException(status_code=502, detail="The table reader's answer couldn't be read. Try again.")
    headers = [str(h) for h in data.get("headers") or []]
    rows = [[str(c) for c in r] for r in data.get("rows") or [] if any(str(c).strip() for c in r)]
    if not headers or not rows:
        raise HTTPException(status_code=422, detail="No table could be found in what was pasted.")
    return _ok({"headers": headers, "rows": rows})


# ── Gasket price lists ───────────────────────────────────────────────────────
# Flexitallic's 2022 list and SPM's 2026 list, with the weights workbook, loaded
# by scripts/load_price_book.py. A client's description is read into its fields
# (size, class, grade...) and looked up - see scripts/price_book.py. These are
# buying prices, so only the people who quote see them.
_PRICE_ROLES = ("admin", "procurement")
_PRICE_MAX_LINES = 80


def _price_access(user: dict) -> None:
    if user.get("role") not in _PRICE_ROLES:
        raise HTTPException(status_code=403, detail="The price lists are for admin and procurement only.")


def _saved_formula(user: dict) -> dict:
    """This person's own changes to the selling-price formula ({} = the default).
    Quietly {} if the column isn't there yet (migrations/add_user_price_formula.sql)."""
    try:
        rows = get_client().table("users").select("price_formula").eq("id", user.get("sub")).limit(1).execute().data
        return (rows[0].get("price_formula") or {}) if rows else {}
    except Exception as exc:
        print(f"  [warn] saved price formula: {exc}")
        return {}


@app.get("/api/price-book/formula")
def price_formula_get(user: dict = Depends(verify_jwt)):
    _price_access(user)
    import price_book
    try:
        mine = price_book.formula_overrides(_saved_formula(user))
    except ValueError:
        mine = {}
    return _ok({"defaults": price_book.formula_defaults(), "mine": mine})


# One real line per list, so a formula being typed shows what it would charge.
_FORMULA_EXAMPLE = {"flex_2022": {"what": "R24 soft iron", "price": 2.85, "kg": 0.4},
                    "spm_2026": {"what": '12" 300# CGI 304', "price": 62.83, "kg": 1.46}}


@app.post("/api/price-book/formula/check")
def price_formula_check(body: dict = Body(default={}), user: dict = Depends(verify_jwt)):
    """Check a formula as it's typed: whether it reads, and its price for an example line."""
    _price_access(user)
    import price_book
    src = body.get("source") if body.get("source") in price_book.DEFAULT_FORMULAS else "flex_2022"
    ex = _FORMULA_EXAMPLE[src]
    try:
        price_book.check_formula(str(body.get("text") or ""), src)
        usd = price_book.formula_usd(str(body.get("text")), ex["price"], ex["kg"])
    except ValueError as exc:
        return _ok({"error": str(exc).capitalize() + "."})
    default = price_book.formula_usd(price_book.DEFAULT_FORMULAS[src], ex["price"], ex["kg"])
    return _ok({"error": None, "example": {**ex, "usd": usd, "default_usd": default}})


@app.put("/api/price-book/formula")
def price_formula_save(body: dict = Body(default={}), user: dict = Depends(verify_jwt)):
    """Save this person's formula: only the parts that differ from the default
    are kept, so a later change to the default still reaches the rest."""
    _price_access(user)
    import price_book
    try:
        mine = price_book.formula_overrides(body.get("formula") or {})
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc).capitalize() + ".")
    try:
        get_client().table("users").update({"price_formula": mine or None}).eq("id", user.get("sub")).execute()
    except Exception as exc:
        print(f"  [error] save price formula: {exc}")
        raise HTTPException(status_code=500, detail="The formula couldn't be saved. If this is new, run "
                            "migrations/add_user_price_formula.sql.")
    return _ok({"mine": mine})


@app.post("/api/price-book/check")
def price_book_check(body: dict = Body(default={}), user: dict = Depends(verify_jwt)):
    _price_access(user)
    lines = [str(x or "") for x in (body.get("lines") or [])]
    if not any(x.strip() for x in lines):
        raise HTTPException(status_code=400, detail="Nothing to look up.")
    if len(lines) > _PRICE_MAX_LINES:
        raise HTTPException(status_code=400, detail=f"Check up to {_PRICE_MAX_LINES} lines at a time.")
    import price_book
    # Blank lines keep their place in the answer, so results line up with the rows.
    keep = [i for i, x in enumerate(lines) if x.strip()]
    try:
        found = price_book.check([lines[i] for i in keep], formula=_saved_formula(user))
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    except Exception as exc:
        print(f"  [error] price_book_check: {exc}")
        raise HTTPException(status_code=500, detail="The price lists couldn't be read. If they're new, run "
                            "migrations/create_price_book.sql and scripts/load_price_book.py.")
    out: list = [None] * len(lines)
    for i, r in zip(keep, found):
        out[i] = r
    return _ok({"results": out})


@app.post("/api/quotations/parse-enquiry")
def parse_enquiry(body: dict = Body(default={}), user: dict = Depends(verify_jwt)):
    try:
        b64              = body.get("data", "")
        original_fname   = body.get("filename", "")
        filename         = original_fname.lower()
        if not b64:
            raise HTTPException(status_code=400, detail="No file data received")
        file_bytes = base64.b64decode(b64)

        if len(file_bytes) > 20 * 1024 * 1024:
            raise HTTPException(status_code=413, detail="File too large — maximum 20 MB")

        if filename.endswith(".pdf"):
            spm = _parse_spm_quotation_pdf(file_bytes)
            if spm is not None:
                return _ok(spm)
            total = _parse_total_rfq_pdf(file_bytes)
            if total is not None:
                return _ok(total)
            return _ok(_parse_nlng_pdf(file_bytes))

        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(file_bytes), data_only=True)
        _skip = {"Instructions", "teehsecirP", "Sheet"}
        data_ws = None
        for name in wb.sheetnames:
            if name not in _skip:
                data_ws = wb[name]
                break
        if data_ws is None:
            raise HTTPException(status_code=400, detail="No data sheet found in workbook")

        rows = [tuple(r) for r in data_ws.iter_rows(values_only=True)]

        # ── Try S/N · DESCRIPTION format first (other companies like SEMIIFE) ──
        sn_result = _parse_sn_desc_xlsx(rows, original_fname)
        if sn_result is not None:
            return _ok(sn_result)

        # ── Chevron "Catalog Review" price request ────────────────────────────
        # Runs before the GEP branch below: the GEP parser keys off a
        # "Column Name:" marker row, which this workbook does not have, so it
        # would fall through and produce an empty import instead of an error.
        cat_result = _parse_chevron_catalog_xlsx(rows, original_fname)
        if cat_result is not None:
            return _ok(cat_result)

        # ── Supplier quotation (Rollstud and the like) ────────────────────────
        # A priced quote coming back from a manufacturer, with its own title
        # block above the table, so the header is not on row 1.
        sup_result = _parse_supplier_quote_xlsx(rows, original_fname)
        if sup_result is not None:
            return _ok(sup_result)

        # ── Chevron GEP format: has a "Column Name:" row ───────────────────────
        title = ""
        if rows and len(rows[0]) > 2 and rows[0][2]:
            title = str(rows[0][2]).strip()

        reference_po = ""
        subject      = ""
        parts      = [p.strip() for p in title.split(" - ") if p.strip()]
        bid_number = parts[0] if parts else ""
        req_match  = re.search(r"REQ\d+", title)
        if req_match:
            reference_po = req_match.group(0)
            subject      = "QUOTATION FOR " + reference_po
        else:
            rest         = title[len(bid_number):].strip().lstrip("- ").strip()
            reference_po = rest
            subject      = "QUOTATION FOR " + rest if rest else ""

        col_map    = {}
        data_start = -1
        currency   = "USD"
        for idx, row in enumerate(rows):
            if len(row) > 2 and row[2] == "Column Name:":
                for j, val in enumerate(row):
                    if val and isinstance(val, str):
                        clean = val.strip().lstrip("*")
                        col_map[clean] = j
                        if "Price per unit" in val:
                            if "NGN" in val:
                                currency = "NGN"
                            elif "GBP" in val:
                                currency = "GBP"
                data_start = idx + 1
                break

        if data_start < 0:
            raise HTTPException(status_code=400, detail="Could not find column headers in file")

        intent_col    = col_map.get("Intent to Bid")
        unit_col      = col_map.get("Unit")
        volume_col    = col_map.get("Volume")
        po_text_col   = col_map.get("PO Text")
        item_name_col = col_map.get("Item name")

        line_items = []
        for row in rows[data_start:]:
            if not row or not any(row):
                continue
            if intent_col is not None and len(row) > intent_col:
                intent = row[intent_col]
                if intent not in ("Yes", "No"):
                    continue
                if intent == "No":
                    continue
            desc = ""
            if po_text_col is not None and len(row) > po_text_col and row[po_text_col]:
                desc = str(row[po_text_col]).strip()
            if not desc and item_name_col is not None and len(row) > item_name_col and row[item_name_col]:
                desc = str(row[item_name_col]).strip()
            if not desc:
                continue
            qty = 1.0
            if volume_col is not None and len(row) > volume_col and row[volume_col] is not None:
                try:
                    qty = float(row[volume_col]) or 1.0
                except (TypeError, ValueError):
                    qty = 1.0
            uom = "EA"
            if unit_col is not None and len(row) > unit_col and row[unit_col]:
                uom = _norm_uom(row[unit_col])
            line_items.append({
                "description": desc, "quantity": qty, "uom": uom,
                "unit_price": 0, "tax_rate": 0, "line_total": 0,
            })

        return _ok({
            "client":          "chevron",
            "reference_po":    reference_po,
            "subject":         subject,
            "bill_to_company": "Chevron Nigeria Limited",
            "department":      "Procurement",
            "currency":        currency,
            "count":           len(line_items),
            "line_items":      line_items,
        })
    except HTTPException:
        raise
    except Exception as exc:
        import traceback; traceback.print_exc()
        print(f"  [error] parse_enquiry: {exc}")
        raise HTTPException(status_code=500, detail="Could not parse file — check format and try again")


def _parse_spm_quotation_pdf(pdf_bytes: bytes) -> dict | None:
    """
    Parse an SPM-issued quotation PDF (letterhead + terms + line-items table).
    Returns a field dict for the quote form, or None if not an SPM quote.
    """
    import pdfplumber
    from datetime import datetime as _dt

    pages_text: list[str] = []
    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        for page in pdf.pages:
            pages_text.append(page.extract_text() or "")

    full_text = "\n".join(pages_text)

    # Detect: must look like an SPM outbound quotation
    is_spm = (
        ("Special Piping Materials" in full_text or "S.P.M" in full_text)
        and (
            "QUOTE NUMBER" in full_text
            or "S.P.M.-" in full_text
            or "SPM-0" in full_text                                          # new grid: "Our Ref: SPM-00002-MPN"
            or bool(re.search(r'QUOTATION FOR RFX', full_text, re.IGNORECASE))  # NLNG offer layout
            or bool(re.search(r'^QUOTATION\s*\n', full_text, re.MULTILINE))     # new grid heading
        )
    )
    if not is_spm:
        return None

    result: dict = {}

    # ── Subject ───────────────────────────────────────────────────────────
    m = re.search(r'Subject:\s*(.+)', full_text)
    if m:
        result["subject"] = m.group(1).strip()

    # ── Recipient block (To:\nName\nDept\nCompany\nTel:\nEmail:) ─────────
    to_m = re.search(
        r'To:\s*\n([^\n]+)\n([^\n]+)\n([^\n]+)\nTel:\s*([^\n]+)\nEmail:\s*(\S+)',
        full_text, re.IGNORECASE
    )
    if to_m:
        result["recipient_name"]  = to_m.group(1).strip()
        result["recipient_dept"]  = to_m.group(2).strip()
        result["bill_to_company"] = to_m.group(3).strip()
        result["recipient_tel"]   = to_m.group(4).strip()
        result["recipient_email"] = to_m.group(5).strip()
    else:
        em = re.search(r'Email:\s*(\S+@\S+)', full_text, re.IGNORECASE)
        if em:
            result["recipient_email"] = em.group(1).strip()

    # ── Terms & Conditions ────────────────────────────────────────────────
    m = re.search(r'Manufacturer:\s*(.+)', full_text, re.IGNORECASE)
    if m:
        result["manufacturer"] = m.group(1).strip()

    m = re.search(r'Delivery:\s*(.+)', full_text, re.IGNORECASE)
    if m:
        result["delivery_dest"] = m.group(1).strip()

    m = re.search(r'Lead\s+time:\s*(.+)', full_text, re.IGNORECASE)
    if m:
        result["lead_time"] = m.group(1).strip()

    m = re.search(r'Offer\s+Validity\s*:\s*(\d+)\s*days?', full_text, re.IGNORECASE)
    if m:
        result["validity_days"] = int(m.group(1))

    m = re.search(r'Payment\s+Terms:\s*(.+)', full_text, re.IGNORECASE)
    if m:
        result["payment_terms"] = m.group(1).strip()

    # ── Quote number ──────────────────────────────────────────────────────
    m = re.search(r'QUOTE NUMBER:\s*(S\.P\.M\.[^\n\r]+)', full_text, re.IGNORECASE)
    if m:
        result["original_quote_number"] = m.group(1).strip()
        result["reference_po"] = result["original_quote_number"]

    # ── Quote date ────────────────────────────────────────────────────────
    m = re.search(r'DATE:\s*(\d{1,2}\s+\w+\s+\d{4})', full_text, re.IGNORECASE)
    if m:
        try:
            result["quote_date"] = _dt.strptime(m.group(1).strip(), "%d %B %Y").strftime("%Y-%m-%d")
        except ValueError:
            pass

    # ── Prepared by (FROM: section, two-column layout) ────────────────────
    from_m = re.search(r'FROM:\s+(\w[\w\s\.]+?)(?=Procurement|I\.C\.T|Dept|Km3|Tel:|\n)', full_text, re.IGNORECASE)
    if from_m:
        result["prepared_by"] = from_m.group(1).strip()

    # ── New grid layout: BILL TO block ────────────────────────────────────
    # Pattern: BILL TO\nCompany\nName — Department\nemail@domain
    if not result.get("recipient_email"):
        bt_m = re.search(r'BILL\s+TO\s*\n(.+)\n(.+)\n(\S+@\S+)', full_text, re.IGNORECASE)
        if bt_m:
            result["bill_to_company"] = bt_m.group(1).strip()
            namepart = bt_m.group(2).strip()
            sep = " — " if " — " in namepart else (" - " if " - " in namepart else None)
            if sep:
                parts = namepart.split(sep, 1)
                result["recipient_name"] = parts[0].strip()
                result["recipient_dept"] = parts[1].strip()
            else:
                result["recipient_name"] = namepart
            result["recipient_email"] = bt_m.group(3).strip()

    # ── New grid layout: QUOTE DATE block ─────────────────────────────────
    if not result.get("quote_date"):
        m = re.search(r'QUOTE\s+DATE\s+(\d{1,2}\s+\w+,?\s+\d{4})', full_text, re.IGNORECASE)
        if m:
            try:
                result["quote_date"] = _dt.strptime(
                    m.group(1).strip().replace(",", ""), "%d %B %Y"
                ).strftime("%Y-%m-%d")
            except ValueError:
                pass

    # ── New grid layout: quote number from "Our Ref:" or QUOTATION heading ─
    if not result.get("original_quote_number"):
        m = re.search(r'Our\s+Ref:\s*([A-Z0-9][\w\.\-]+)', full_text, re.IGNORECASE)
        if m:
            result["original_quote_number"] = m.group(1).strip()
        else:
            m2 = re.search(r'^QUOTATION\s+(S\.P\.M\.[^\n]+)', full_text, re.MULTILINE)
            if m2:
                result["original_quote_number"] = m2.group(1).strip()

    # ── New grid layout: PREPARED BY block ───────────────────────────────
    if not result.get("prepared_by"):
        m = re.search(r'PREPARED\s+BY\s+(.+)', full_text, re.IGNORECASE)
        if m:
            result["prepared_by"] = m.group(1).strip()

    # ── New grid layout: REFERENCE REQ # / REFERENCE PO # ────────────────
    if not result.get("reference_po"):
        m = re.search(r'REFERENCE\s+(?:REQ|PO)\s*#\s+([^\n]+)', full_text, re.IGNORECASE)
        if m:
            result["reference_po"] = m.group(1).strip()

    # ── New grid layout: LEAD TIME block (no colon) ───────────────────────
    if not result.get("lead_time"):
        m = re.search(r'LEAD\s+TIME\s+([^\n]+)', full_text, re.IGNORECASE)
        if m:
            result["lead_time"] = m.group(1).strip().rstrip(",")

    # ── New grid layout: OFFER VALIDITY block (no colon) ─────────────────
    if not result.get("validity_days"):
        m = re.search(r'OFFER\s+VALIDITY\s+(\d+)\s*days?', full_text, re.IGNORECASE)
        if m:
            result["validity_days"] = int(m.group(1))

    # ── Client ────────────────────────────────────────────────────────────
    company   = (result.get("bill_to_company") or "").lower()
    subj_low  = (result.get("subject") or "").lower()
    email_low = (result.get("recipient_email") or "").lower()
    full_low  = full_text.lower()
    _lookup   = company + " " + subj_low + " " + email_low
    if "chevron" in _lookup or "cnl" in company:
        result["client"] = "chevron"
    elif "nlng" in _lookup or "nigeria lng" in _lookup:
        result["client"] = "nlng"
    elif "seplat" in _lookup:
        result["client"] = "seplat"
    elif (
        "exxon" in _lookup or "mobil" in _lookup
        or "exxonmobil" in email_low
        or "m.p.n.u" in full_low or "mpnu" in full_low
    ):
        result["client"] = "exxon"
    elif "total" in _lookup:
        result["client"] = "total"
    else:
        result["client"] = "others"

    # ── Currency ──────────────────────────────────────────────────────────
    result["currency"] = "NGN" if ("₦" in full_text or "NGN" in full_text) else (
        "GBP" if ("£" in full_text or "GBP" in full_text) else "USD"
    )

    # ── Line items via text-based state machine ───────────────────────────
    def _num(s: str) -> float:
        try:
            return float(str(s).replace(",", "").strip())
        except (TypeError, ValueError):
            return 0.0

    _UOM_RE = re.compile(r'\b(EA|PC|PCS|SET|ROLL|MTR|GL|BOX|KIT|EACH|LF|Mtr)\b', re.IGNORECASE)

    def _extract_trail(line):
        """Locate the UOM keyword and extract QTY / unit-price / line-total from the
        surrounding digit tokens.  Handles any number format: missing decimals ("2,046"),
        leading-dot blanks (". 34.46"), currency prefixes, extra spaces — all ignored."""
        m = _UOM_RE.search(line)
        if not m:
            return None
        uom      = m.group(1).upper()
        pre_text = line[:m.start()].rstrip()
        post     = re.findall(r'[\d,]+(?:\.\d+)?', line[m.end():])
        if not post:
            return None
        # QTY-first layout when a number ends the text immediately before the UOM
        is_qty_first = bool(pre_text) and pre_text[-1].isdigit()
        if is_qty_first:
            pre_iter = list(re.finditer(r'[\d,]+(?:\.\d+)?', pre_text))
            qty_mi   = pre_iter[-1] if pre_iter else None
            qty      = _num(qty_mi.group()) if qty_mi else 1.0
            up       = _num(post[0])
            lt       = _num(post[1]) if len(post) > 1 else up
            desc_end = qty_mi.start() if qty_mi else m.start()
        else:
            if len(post) < 2:
                return None
            qty      = _num(post[0])
            up       = _num(post[1])
            lt       = _num(post[2]) if len(post) > 2 else up
            desc_end = m.start()
        return {"uom": uom, "qty": qty, "unit_price": up, "line_total": lt, "uom_pos": desc_end}
    _PROD_CODE = re.compile(r'^[A-Z][A-Z0-9]{4,}$')

    # Find where the item table starts — try several header patterns
    hdr_m = (
        re.search(r'ITEM\s+No\s+ITEM\s+DESCRIPTION', full_text, re.IGNORECASE)
        or re.search(r'#\s+Item\s+Description\s+QTY', full_text, re.IGNORECASE)
        or re.search(r'S/N\s+DESCRIPTION\s+UOM', full_text, re.IGNORECASE)
        or re.search(r'Item\s+No\s+Part\s+No', full_text, re.IGNORECASE)
    )
    table_text = full_text[hdr_m.end():] if hdr_m else full_text

    line_items: list[dict] = []
    cur: dict | None = None

    def _flush():
        nonlocal cur
        if cur is None:
            return
        desc_parts = [
            l for l in cur["desc_lines"]
            if l and not re.match(r'Manufacturer\s+is\s+', l, re.IGNORECASE)
        ]
        desc_body = "\n".join(desc_parts)
        # Prepend the product/item code so it appears in the description field
        # of the quote form and the generated PDF (e.g. CHC08200876M1Y13G).
        if cur["product_no"]:
            full_desc = cur["product_no"] + ("\n" + desc_body if desc_body else "")
        else:
            full_desc = desc_body
        line_items.append({
            "item_no":     cur["item_no"],
            "product_no":  cur["product_no"],
            "description": full_desc,
            "uom":         cur["uom"],
            "quantity":    cur["qty"],
            "unit_price":  cur["unit_price"],
            "tax_rate":    0,
            "line_total":  cur["line_total"],
        })
        cur = None

    for raw in table_text.splitlines():
        line = raw.strip()
        if not line:
            continue

        if re.match(r'^(Sub\s+Total|TOTAL)\b', line, re.IGNORECASE) and not re.search(r'DESCRIPTION|ITEM', line, re.IGNORECASE):
            _flush()
            break

        t = _extract_trail(line)

        # New item: bare integer OR integer + space + product-code (A-Z start, 5+ alphanum)
        int_prefix = re.match(r'^(\d{1,2})(?:\s+([A-Z][A-Z0-9]{4,})(.*)|(\s*)$)', line)
        if int_prefix and (int_prefix.group(4) is not None or int_prefix.group(2)):
            _flush()
            item_no = int(int_prefix.group(1))
            pcode   = (int_prefix.group(2) or "").strip()
            rest    = (int_prefix.group(3) or "").strip()

            # If pcode is all-alpha (e.g. GASKET, COMPONENT) OR looks like a size-suffixed
            # description word (e.g. ELBOW12, PIPE16) rather than a real product code,
            # move it back into the description text.
            if pcode and (
                not any(c.isdigit() for c in pcode)  # pure word: PIPE, ELBOW, PLUG
                or re.match(r'^[A-Z]+\d+$', pcode)   # word+size suffix: ELBOW12, PIPE16
            ):
                rest  = (pcode + (" " + rest if rest else "")).strip()
                pcode = ""

            if t:
                mid = line[:t["uom_pos"]].strip()
                mid = re.sub(r'^\d{1,2}\s+', '', mid).strip()
                if pcode and mid.startswith(pcode):
                    mid = mid[len(pcode):].strip()
                cur = {"item_no": item_no, "product_no": pcode,
                       "desc_lines": [mid] if mid else [],
                       "uom": t["uom"], "qty": t["qty"],
                       "unit_price": t["unit_price"], "line_total": t["line_total"],
                       "numbers_done": True}
            else:
                cur = {"item_no": item_no, "product_no": pcode,
                       "desc_lines": [rest] if rest else [],
                       "uom": "EA", "qty": 1.0, "unit_price": 0.0, "line_total": 0.0,
                       "numbers_done": False}
            continue

        # Broad fallback: catches item lines whose first word is too short for int_prefix
        # (PIPE=4 chars, PLUG=4, RED.=3, TEE=3, mixed-case like "Manufacturer") — requires
        # a UOM keyword + numbers on the same line so continuation lines don't trigger this.
        elif t and re.match(r'^(\d{1,2})\s+\S', line):
            _flush()
            item_no = int(re.match(r'^(\d{1,2})', line).group(1))
            mid = line[:t["uom_pos"]].strip()
            mid = re.sub(r'^\d{1,2}\s+', '', mid).strip()
            cur = {"item_no": item_no, "product_no": "",
                   "desc_lines": [mid] if mid else [],
                   "uom": t["uom"], "qty": t["qty"],
                   "unit_price": t["unit_price"], "line_total": t["line_total"],
                   "numbers_done": True}
            continue

        if cur is not None:
            if t and not cur["numbers_done"]:
                cur["uom"]        = t["uom"]
                cur["qty"]        = t["qty"]
                cur["unit_price"] = t["unit_price"]
                cur["line_total"] = t["line_total"]
                cur["numbers_done"] = True
                prefix = line[:t["uom_pos"]].strip()
                if _PROD_CODE.match(prefix) and not cur["product_no"]:
                    cur["product_no"] = prefix
                elif prefix:
                    cur["desc_lines"].append(prefix)
            else:
                if _PROD_CODE.match(line) and not cur["product_no"]:
                    cur["product_no"] = line
                else:
                    cur["desc_lines"].append(line)

    _flush()

    # ── Fallback: pdfplumber table extraction for formats with a Part No. column ──
    # Used when the text state machine gets 0 items (e.g. old CNL format where
    # product codes start with digits like "20033K" and don't match the int_prefix regex)
    if not line_items and re.search(r'Part\s+No', full_text, re.IGNORECASE):
        with pdfplumber.open(io.BytesIO(pdf_bytes)) as _pdf:
            for _page in _pdf.pages:
                for _tbl in (_page.extract_tables() or []):
                    for _row in _tbl:
                        if not _row or len(_row) < 5:
                            continue
                        _cells = [str(c or "").strip() for c in _row]
                        if re.match(r'Item|#|S/N|No', _cells[0], re.IGNORECASE):
                            continue
                        try:
                            _ino = int(_cells[0])
                        except ValueError:
                            continue
                        # Expected columns: Item No | Part No | Description | UOM | QTY | Unit Price | Total
                        line_items.append({
                            "item_no":     _ino,
                            "product_no":  _cells[1] if len(_cells) > 1 else "",
                            "description": _cells[2] if len(_cells) > 2 else "",
                            "uom":         _cells[3] if len(_cells) > 3 else "EA",
                            "quantity":    _num(_cells[4]) if len(_cells) > 4 else 1.0,
                            "unit_price":  _num(_cells[5]) if len(_cells) > 5 else 0.0,
                            "tax_rate":    0,
                            "line_total":  _num(_cells[6]) if len(_cells) > 6 else 0.0,
                        })

    result["line_items"] = line_items
    result["count"]      = len(line_items)

    # ── Grand total ───────────────────────────────────────────────────────
    tot_m = re.search(r'TOTAL\s*(?:\(\$\)|\(USD\)|:)?\s*\$?\s*([\d,]+\.[\d]{2})', full_text, re.IGNORECASE)
    if tot_m:
        result["sub_total"] = float(tot_m.group(1).replace(",", ""))
        result["total"]     = result["sub_total"]

    result["source"] = "spm_quote_pdf"
    print(f"  [parse_spm_quote] client={result.get('client')} items={result['count']} qnum={result.get('original_quote_number')}")
    return result


# TOTALENERGIES RFQ — an SAP/Ariba print-out, so the line items are a fixed-width
# table rather than a spreadsheet:
#
#     Item  Material/Description        Delivery Date   Quantity   Unit
#     1     1745107                     22.12.2026      16.00      Piece
#           BELT
#           TYPE : WEDGE
#           ...
#           Manufacturer Part No : SPB-2650
#           Manufacturer : DRB HOLDING CO. LTD
#     ______________________________________________________________________
#
# Three things make this harder than it looks, and each is handled below:
#
#   * A description runs over a page break, so the page footer, the repeated
#     column header and the "n / 8" page number all appear in the middle of an
#     item and have to be dropped rather than treated as spec text.
#   * Item numbers are not contiguous — this RFQ jumps 4 → 7 — so they cannot be
#     used to detect a missing row.
#   * The first page is an SAP spool banner with no items on it at all.
#
# The Material number (1745107) is what TotalEnergies matches a quote back
# against. It goes in product_no, but that column is hidden on non-NLNG quotes,
# so it is prefixed onto the description too, the same as the Chevron catalogue
# import does.

_TOTAL_ITEM_RE = re.compile(
    r"^(\d{1,3})\s+(\d{6,})\s+(\d{2}\.\d{2}\.\d{4})\s+([\d,]+(?:\.\d+)?)\s+([A-Za-z]+)\s*$"
)

# Page furniture that can land inside an item's description at a page break.
_TOTAL_NOISE_RE = re.compile(
    r"^(?:"
    r"REQUEST FOR QUOTATION"
    r"|Item\s+Material"
    r"|Description\s+Date\s*$"
    r"|Description\s*$"
    r"|Delivery\s*$"
    r"|Date\s*$"
    r"|Quantity\s+Unit\s*$"
    r"|TOTALENERGIES UPSTREAM NIGERIA"
    r"|Registered Office"
    r"|Lagos Office"
    r"|Port-Harcourt Office"
    r"|Tel\.?\s*\+?234"
    r"|Directors\s*:"
    r"|Michael Sangster"
    r"|Management\)"
    r"|Pauline Le-Gouez"
    r"|_{5,}"
    r"|\d+\s*/\s*\d+\s*$"
    r")",
    re.IGNORECASE,
)


def _parse_total_rfq_pdf(pdf_bytes: bytes) -> dict | None:
    """Parse a TotalEnergies "REQUEST FOR QUOTATION" PDF.

    Returns None when the document is not this format, so the caller can fall
    through to the next parser.
    """
    import pdfplumber

    # SAP positions every glyph individually and the inter-word gaps come out
    # below pdfplumber's default x_tolerance of 3, which runs whole words
    # together ("TYPE:WEDGE", "REQUESTFORQUOTATION"). 1.5 separates words
    # without splitting them — at 0.5 words start breaking apart instead.
    text_parts: list[str] = []
    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        for page in pdf.pages:
            text_parts.append(page.extract_text(x_tolerance=1.5) or "")
    full_text = "\n".join(text_parts)

    rfq = re.search(r"REQUEST FOR QUOTATION\s+(\d{6,})", full_text)
    if not rfq or "TOTALENERGIES" not in full_text.upper():
        return None
    rfq_number = rfq.group(1)

    curr = re.search(r"Currency\s*:\s*([A-Z]{3})", full_text)
    currency = curr.group(1) if curr else "USD"

    email = ""
    em = re.search(r"Email\s*:\s*([^\s]+@[^\s]+)", full_text)
    if em:
        email = em.group(1).strip()

    # The buyer's name sits on its own line inside the contact block, written
    # in SURNAME-capitals ("Paul EGBEDI"). The search is confined to that
    # block: page 1 is an SAP spool banner whose "Device LOCL" line has the
    # same shape and would otherwise win, being first in the document.
    contact = ""
    block = ""
    bm = re.search(r"Contact details(.*?)Email\s*:", full_text, re.DOTALL)
    if bm:
        block = bm.group(1)
    # [^\S\n] is "whitespace but not a newline" - a plain \s+ here runs past
    # the end of the line and pulls the next address line into the name.
    cm = re.search(r"^([A-Z][a-z]+(?:[^\S\n]+[A-Z][A-Z'-]+)+)[^\S\n]*$", block, re.MULTILINE)
    if cm:
        contact = cm.group(1).strip()
    elif email:
        # Fall back to the address itself: paul.egbedi@… -> "Paul Egbedi".
        contact = email.split("@")[0].replace(".", " ").title()

    items: list[dict] = []
    current: dict | None = None

    for raw_line in full_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue

        m = _TOTAL_ITEM_RE.match(line)
        if m:
            if current:
                items.append(current)
            current = {
                "item_no":    int(m.group(1)),
                "product_no": m.group(2),
                "qty":        float(m.group(4).replace(",", "")) or 1.0,
                "uom":        _norm_uom(m.group(5)),
                "specs":      [],
            }
            continue

        if current is None or _TOTAL_NOISE_RE.match(line):
            continue
        current["specs"].append(line)

    if current:
        items.append(current)
    if not items:
        return None

    line_items = []
    for it in items:
        desc = " ".join(it["specs"]).strip()
        line_items.append({
            "product_no":  it["product_no"],
            "description": f"{it['product_no']} - {desc}" if desc else it["product_no"],
            "quantity":    it["qty"],
            "uom":         it["uom"],
            "unit_price":  0,
            "tax_rate":    0,
            "line_total":  0,
        })

    return {
        "client":          "total",
        "reference_po":    rfq_number,
        "subject":         f"QUOTATION FOR RFQ {rfq_number}",
        "bill_to_company": "TotalEnergies Upstream Nigeria Limited",
        "recipient_name":  contact,
        "recipient_email": email,
        "currency":        currency,
        "count":           len(line_items),
        "line_items":      line_items,
    }


def _parse_nlng_pdf(pdf_bytes: bytes) -> dict:
    import pdfplumber

    text_parts: list[str] = []
    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        for page in pdf.pages:
            text_parts.append(page.extract_text() or "")
    full_text = "\n".join(text_parts)

    rfx_match  = re.search(r"RFx\s*number[:\s]+(\d+)", full_text)
    rfx_number = rfx_match.group(1).strip() if rfx_match else ""

    curr_match = re.search(r"RFx\s*currency[:\s]+([A-Z]{3})", full_text)
    currency   = curr_match.group(1) if curr_match else "USD"

    items: list[dict] = []
    current: dict | None = None
    state = "SEEK_ITEM"
    in_rfx_section = False

    _item_row = re.compile(r"^(\d{1,3})\s+((?:[A-Z]{1,3})?\d{4,})")
    # Quantities over 999 print with a thousands comma ("1,133 PC").
    _qty_line = re.compile(r"^(\d[\d,]*(?:\.\d+)?)\s+([A-Z]{1,5})$")
    _spec_noise = re.compile(
        r"^("
        r"Page \d+/\d+"
        r"|LNG Complex"
        r"|River State"
        r"|\+234"
        r"|Item\s+Product\s+no"
        r"|Quantity\s*$"
        r")",
        re.IGNORECASE,
    )

    for raw_line in full_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if "RFx details" in line:
            in_rfx_section = True
            continue
        if not in_rfx_section:
            continue
        if "Terms and Conditions" in line or "TERMS AND" in line:
            break

        if state == "SEEK_ITEM":
            m = _item_row.match(line)
            if m:
                current = {"item_no": int(m.group(1)), "product_no": m.group(2), "qty": 1.0, "uom": "PC", "specs": []}
                state = "IN_HEADER"
        elif state == "IN_HEADER":
            if re.match(r"^Specifications\s*:?\s*$", line, re.IGNORECASE):
                state = "IN_SPECS"
            else:
                m = _qty_line.match(line)
                if m:
                    current["qty"] = float(m.group(1).replace(",", ""))
                    current["uom"] = m.group(2)
        elif state == "IN_SPECS":
            m = _item_row.match(line)
            if m:
                if current:
                    items.append(current)
                current = {"item_no": int(m.group(1)), "product_no": m.group(2), "qty": 1.0, "uom": "PC", "specs": []}
                state = "IN_HEADER"
            elif _spec_noise.match(line):
                pass
            else:
                current["specs"].append(line)

    if current:
        items.append(current)

    line_items = [
        {
            "product_no":  it["product_no"],
            "description": " ".join(it["specs"]).strip(),
            "quantity":    it["qty"],
            "uom":         it["uom"],
            "unit_price":  0,
            "tax_rate":    0,
            "line_total":  0,
        }
        for it in items
    ]

    return {
        "client":          "nlng",
        "reference_po":    rfx_number,
        "subject":         f"QUOTATION FOR RFx {rfx_number}",
        "bill_to_company": "Nigeria LNG Limited",
        "delivery_dest":   "Your N.L.N.G. Warehouse",
        "currency":        currency,
        "count":           len(line_items),
        "line_items":      line_items,
    }


_QUOTE_BUILTIN_COLS = {"description", "product_no", "uom", "quantity", "unit_price", "line_total"}
_QUOTE_MAX_ADDED   = 4


def _quote_columns(raw) -> list | None:
    """A quote's own line-item columns, checked: [{key, label}], or None for
    the standard layout. Keys are the built-in fields or x1, x2... for added
    text columns; at most four added, and the columns the figures come from
    are always there."""
    if not isinstance(raw, list) or not raw:
        return None
    out, seen, added = [], set(), 0
    for c in raw:
        if not isinstance(c, dict):
            continue
        key = str(c.get("key") or "")
        if key in seen or not (key in _QUOTE_BUILTIN_COLS or re.fullmatch(r"x\d{1,3}", key)):
            continue
        if key not in _QUOTE_BUILTIN_COLS:
            if added >= _QUOTE_MAX_ADDED:
                continue
            added += 1
        seen.add(key)
        col = {"key": key, "label": str(c.get("label") or "").strip()[:40]}
        # A second price (FCA and DDP side by side): a 'price' column typed per
        # line and a 'total' column worked out from it.
        if key not in _QUOTE_BUILTIN_COLS and c.get("kind") in ("price", "total"):
            col["kind"] = c["kind"]
            if c["kind"] == "total":
                col["of"] = str(c.get("of") or "")
        out.append(col)
    # Only one complete pair counts; anything else is a plain text column.
    total = next((c for c in out if c.get("kind") == "total"
                  and any(p["key"] == c["of"] and p.get("kind") == "price" for p in out)), None)
    for c in out:
        if c.get("kind") and not (total and c["key"] in (total["key"], total["of"])):
            c.pop("kind", None)
            c.pop("of", None)
    for key in ("description", "quantity", "unit_price", "line_total"):
        if key not in seen:
            out.append({"key": key, "label": ""})
    return out


def _quote_line_rows(qid: str, items: list) -> list[dict]:
    """Line items as rows for quotation_line_items. `extra` (the added
    columns' values) is only sent when some line has one, so standard quotes
    don't depend on that column existing."""
    def extra(item) -> dict | None:
        raw = item.get("extra")
        if not isinstance(raw, dict):
            return None
        vals = {str(k): str(v or "").strip()[:200] for k, v in raw.items()
                if re.fullmatch(r"x\d{1,3}", str(k))}
        return vals or None
    rows = [{
        "quotation_id": qid,
        "item_no":      item.get("item_no") or idx + 1,
        "product_no":   item.get("product_no") or None,
        "description":  item.get("description"),
        "uom":          item.get("uom") or "EA",
        "quantity":     float(item.get("quantity") or 0),
        "unit_price":   float(item.get("unit_price") or 0),
        "tax_rate":     float(item.get("tax_rate") or 0),
        "line_total":   float(item.get("line_total") or 0),
        "extra":        extra(item),
    } for idx, item in enumerate(items)]
    # Every row in one insert must carry the same keys, so it's all or none.
    if not any(r["extra"] for r in rows):
        for r in rows:
            del r["extra"]
    return rows


def _columns_missing(exc: Exception) -> None:
    """Custom columns saved before migrations/add_quote_columns.sql was run:
    say that, rather than a bare "Server error"."""
    msg = str(exc)
    if ("line_columns" in msg or "'extra'" in msg or '"extra"' in msg) and "column" in msg.lower():
        raise HTTPException(
            status_code=503,
            detail="This quote's own columns can't be saved yet - the database "
                   "needs a one-time update (migrations/add_quote_columns.sql). "
                   "Everything is still on screen.",
        )


@app.post("/api/quotations")
def create_quotation(body: dict = Body(default={}), user: dict = Depends(verify_jwt)):
    try:
        client      = str(body.get("client") or "chevron").lower()
        client_name = _quote_customer_name(body)
        company     = str(body.get("company") or "spm").lower()
        items       = body.get("line_items") or []
        qnum, qseq  = _next_quote_number(client, client_name, company)
        record = {
            "quote_number":      qnum,
            "quote_seq":         qseq,
            "company":           company,
            "client":            client,
            "status":            body.get("status") or "draft",
            "reference_po":      body.get("reference_po"),
            "recipient_name":    body.get("recipient_name"),
            "recipient_dept":    body.get("recipient_dept"),
            "recipient_company": body.get("recipient_company"),
            "recipient_tel":     body.get("recipient_tel"),
            "recipient_email":   body.get("recipient_email"),
            "prepared_by":       body.get("prepared_by") or user.get("name"),
            "subject":           body.get("subject"),
            "quote_date":        body.get("quote_date"),
            "validity_days":     int(body.get("validity_days") or 30),
            "lead_time":         body.get("lead_time"),
            "delivery_dest":     body.get("delivery_dest"),
            "country_import":    body.get("country_import"),
            "shipping_mode":     body.get("shipping_mode") or "Sea",
            "manufacturer":      body.get("manufacturer"),
            "weight":            body.get("weight"),
            "currency":          body.get("currency") or "USD",
            "discount_pct":      float(body.get("discount_pct") or 0),
            "markup_pct":        float(body.get("markup_pct") or 0),
            "markup_visible":    bool(body.get("markup_visible") if body.get("markup_visible") is not None else True),
            "vat_pct":           float(body.get("vat_pct") or 0),
            "vat_visible":       bool(body.get("vat_visible") if body.get("vat_visible") is not None else True),
            "shipping_charges":  float(body.get("shipping_charges") or 0),
            "sub_total":         float(body.get("sub_total") or 0),
            "total":             float(body.get("total") or 0),
            "notes":             body.get("notes"),
            "sig_name":          body.get("sig_name"),
            "created_by":        user.get("name") or user.get("email"),
            **_tc_visibility(body),
        }
        if body.get("line_columns"):
            record["line_columns"] = _quote_columns(body.get("line_columns"))
        res = get_client().table("quotations").insert(record).execute()
        if not res.data:
            raise HTTPException(status_code=500, detail="Insert failed")
        new_q = res.data[0]
        qid   = new_q["id"]
        if items:
            # The header is already committed, and PostgREST gives us no
            # transaction spanning both tables. If the line items fail to land
            # we undo the header rather than leave a quote that has a total but
            # nothing to total up — that half-saved state is invisible in the
            # list and the work looks saved when it is gone.
            try:
                get_client().table("quotation_line_items").insert(
                    _quote_line_rows(qid, items)).execute()
            except Exception as li_exc:
                print(f"  [error] create_quotation line items ({qnum}): {li_exc}")
                try:
                    get_client().table("quotations").delete().eq("id", qid).execute()
                except Exception as undo_exc:
                    print(f"  [error] could not roll back {qnum}: {undo_exc}")
                _columns_missing(li_exc)
                raise HTTPException(
                    status_code=503,
                    detail="Could not save the line items — nothing was saved. "
                           "Your quote is still on screen, please press Save again.",
                )
        return _ok({"ok": True, "id": qid, "quote_number": qnum})
    except HTTPException:
        raise
    except Exception as exc:
        print(f"  [error] create_quotation: {exc}")
        _columns_missing(exc)
        raise HTTPException(status_code=500, detail="Server error")


@app.get("/api/quotations/{quote_id}/pdf")
def get_quotation_pdf(quote_id: str, user: dict = Depends(verify_jwt)):
    try:
        res = get_client().table("quotations").select("*").eq("id", quote_id).execute()
        if not res.data:
            raise HTTPException(status_code=404, detail="Quotation not found")
        q  = res.data[0]
        li = get_client().table("quotation_line_items").select("*").eq("quotation_id", quote_id).order("item_no").execute()
        from quotation_pdf import generate_quotation_pdf
        pdf_bytes = generate_quotation_pdf(q, li.data or [])
        raw_name  = q.get("subject") or q.get("quote_number") or quote_id
        fname     = re.sub(r"[^\w\s\-]", "", raw_name).strip().replace(" ", "_") + ".pdf"
        if not fname or fname == ".pdf":
            fname = f"SPM_Quotation_{quote_id}.pdf"
        return Response(
            content=pdf_bytes,
            media_type="application/pdf",
            headers={
                "Content-Disposition": f'attachment; filename="{fname}"',
                "Cache-Control": "no-cache",
            },
        )
    except HTTPException:
        raise
    except Exception as exc:
        print(f"  [error] get_quotation_pdf: {exc}")
        raise HTTPException(status_code=500, detail="PDF generation failed")


def _plain_description(html: str) -> str:
    """Flatten a rich-text description to plain text for Excel.

    Descriptions are stored as the editor's raw innerHTML, so pasting from
    Word puts markup in the cell - a spreadsheet showed the literal string
    '<span style="color: rgb(0,0,0); ...">OEM Ex Works Cost</span>'.
    """
    if not html:
        return ""
    import html as _htmlmod
    txt = re.sub(r"</(?:p|div|li|tr|h[1-6]|blockquote)\s*>", "\n", str(html), flags=re.IGNORECASE)
    txt = re.sub(r"<br\s*/?>", "\n", txt, flags=re.IGNORECASE)
    txt = re.sub(r"<[^>]+>", "", txt)
    txt = _htmlmod.unescape(txt).replace("\xa0", " ")
    txt = re.sub(r"[ \t]{2,}", " ", txt)
    return re.sub(r"\n{3,}", "\n\n", txt).strip()

@app.get("/api/quotations/{quote_id}/export_xlsx")
def get_quotation_xlsx(quote_id: str, user: dict = Depends(verify_jwt)):
    try:
        import openpyxl
        from openpyxl.styles import Font, PatternFill, Alignment

        res = get_client().table("quotations").select("*").eq("id", quote_id).execute()
        if not res.data:
            raise HTTPException(status_code=404, detail="Quotation not found")
        q  = res.data[0]
        li = get_client().table("quotation_line_items").select("*").eq("quotation_id", quote_id).order("item_no").execute()
        line_items = li.data or []
        is_nlng = (q.get("client") or "") == "nlng"
        sym     = "₦" if q.get("currency") == "NGN" else "$"

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Line Items"

        if is_nlng:
            headers = ["#", "Product No.", "Description", "UOM", "Qty",
                       f"Unit Price ({sym})", "Tax %", f"Total ({sym})"]
        else:
            headers = ["#", "Description", "UOM", "Qty",
                       f"Unit Price ({sym})", "Tax %", f"Total ({sym})"]

        hdr_fill = PatternFill("solid", fgColor="1E3A5F")
        hdr_font = Font(bold=True, color="FFFFFF")
        for col, h in enumerate(headers, 1):
            cell = ws.cell(row=1, column=col, value=h)
            cell.font = hdr_font
            cell.fill = hdr_fill
            cell.alignment = Alignment(horizontal="center")

        for idx, item in enumerate(line_items):
            row_num = idx + 2
            if is_nlng:
                values = [
                    item.get("item_no") or idx + 1,
                    item.get("product_no") or "",
                    _plain_description(item.get("description")),
                    item.get("uom") or "EA",
                    item.get("quantity") or 0,
                    item.get("unit_price") or 0,
                    item.get("tax_rate") or 0,
                    item.get("line_total") or 0,
                ]
            else:
                values = [
                    item.get("item_no") or idx + 1,
                    _plain_description(item.get("description")),
                    item.get("uom") or "EA",
                    item.get("quantity") or 0,
                    item.get("unit_price") or 0,
                    item.get("tax_rate") or 0,
                    item.get("line_total") or 0,
                ]
            for col, v in enumerate(values, 1):
                ws.cell(row=row_num, column=col, value=v)

        ws.column_dimensions["A"].width = 5
        ws.column_dimensions["B"].width = 55 if not is_nlng else 18
        ws.column_dimensions["C"].width = 8  if not is_nlng else 55

        buf        = io.BytesIO()
        wb.save(buf)
        xlsx_bytes = buf.getvalue()

        ref   = q.get("reference_po") or q.get("quote_number") or quote_id
        fname = "line_items_" + re.sub(r"[^\w\-]", "_", str(ref)) + ".xlsx"

        return Response(
            content=xlsx_bytes,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={
                "Content-Disposition": f'attachment; filename="{fname}"',
                "Cache-Control": "no-cache",
            },
        )
    except HTTPException:
        raise
    except Exception as exc:
        print(f"  [error] get_quotation_xlsx: {exc}")
        raise HTTPException(status_code=500, detail="XLSX generation failed")


# A plain number Excel can add up. A leading zero is NOT one: Chevron PO
# numbers (0061419934) have to stay text, or Excel drops the zeros - which is
# what the old CSV export did.
_XLSX_NUMBER_RE = re.compile(r"^-?(0|[1-9]\d{0,14})(\.\d+)?$")


@app.post("/api/export_table_xlsx")
def export_table_xlsx(body: dict = Body(default={}), user: dict = Depends(verify_jwt)):
    """A table the page already has on screen, as a real .xlsx.

    The page sends {filename, headers, rows} built from its own columns, so the
    file holds exactly what the table shows. Everything arrives as text and is
    written as text, except plain numbers.
    """
    try:
        import openpyxl
        from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
        from openpyxl.styles import Font

        headers = [str(h) for h in (body.get("headers") or [])][:200]
        rows = body.get("rows") or []
        if not headers or not isinstance(rows, list) or len(rows) > 50000:
            raise HTTPException(status_code=400, detail="headers and up to 50,000 rows are required")

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Export"
        ws.append(headers)
        for c in ws[1]:
            c.font = Font(bold=True)

        widths = [len(h) for h in headers]
        for r, row in enumerate(rows, start=2):
            for col, raw in enumerate((row or [])[:len(headers)], start=1):
                v = ILLEGAL_CHARACTERS_RE.sub("", "" if raw is None else str(raw))
                cell = ws.cell(row=r, column=col)
                if _XLSX_NUMBER_RE.match(v):
                    cell.value = float(v) if "." in v else int(v)
                else:
                    cell.value = v
                    # Text that starts like a formula stays text.
                    cell.data_type = "s"
                widths[col - 1] = max(widths[col - 1], min(len(v), 60))
        for i, w in enumerate(widths, start=1):
            ws.column_dimensions[openpyxl.utils.get_column_letter(i)].width = w + 2
        ws.freeze_panes = "A2"

        buf = io.BytesIO()
        wb.save(buf)
        name = re.sub(r"[^\w\-]", "_", str(body.get("filename") or "export"))[:80] + ".xlsx"
        return Response(
            content=buf.getvalue(),
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-cache"},
        )
    except HTTPException:
        raise
    except Exception as exc:
        print(f"  [error] export_table_xlsx: {exc}")
        raise HTTPException(status_code=500, detail="Excel export failed")


@app.post("/api/quotations/{quote_id}/import_prices")
def import_prices(quote_id: str, body: dict = Body(default={}), user: dict = Depends(verify_jwt)):
    try:
        file_b64   = body.get("file_data", "")
        file_bytes = base64.b64decode(file_b64.split(",")[-1])

        rows  = []
        magic = file_bytes[:4]
        print(f"  [import_prices] file_bytes={len(file_bytes)} magic={magic!r}")
        if magic == b"PK\x03\x04":
            import openpyxl
            wb = openpyxl.load_workbook(io.BytesIO(file_bytes), data_only=True)
            print(f"  [import_prices] sheets={wb.sheetnames}")
            _skip = {"Instructions", "teehsecirP", "Sheet"}
            ws = None
            for name in wb.sheetnames:
                if name not in _skip:
                    candidate = wb[name]
                    if candidate.max_row and candidate.max_row > 1:
                        ws = candidate
                        break
            if ws is None:
                ws = wb.active
            print(f"  [import_prices] using sheet={ws.title} max_row={ws.max_row}")
            for row in ws.iter_rows(values_only=True):
                rows.append([str(c) if c is not None else "" for c in row])
        else:
            import re as _re
            html_text   = file_bytes.decode("utf-8", errors="replace")
            _strip_tags = lambda s: _re.sub(r"<[^>]+>", "", s).strip()
            for tr in _re.findall(r"<tr[^>]*>(.*?)</tr>", html_text, _re.IGNORECASE | _re.DOTALL):
                cells = _re.findall(r"<(?:td|th)[^>]*>(.*?)</(?:td|th)>", tr, _re.IGNORECASE | _re.DOTALL)
                row   = [_strip_tags(c) for c in cells]
                if any(row):
                    rows.append(row)
            print(f"  [import_prices] HTML parse rows={len(rows)}")

        if len(rows) < 2:
            raise HTTPException(status_code=400, detail="No data rows found in file")

        header    = [h.lower() for h in rows[0]]
        print(f"  [import_prices] sheet rows={len(rows)}, headers={rows[0]}")
        idx_no    = next((i for i, h in enumerate(header) if h == "#"), None)
        idx_price = next((i for i, h in enumerate(header) if h.startswith("unit price")), None)
        idx_tax   = next((i for i, h in enumerate(header) if h.startswith("tax")), None)

        if idx_no is None or idx_price is None:
            raise HTTPException(status_code=400, detail=f"Required columns not found — headers found: {rows[0][:8]}")

        updates: list[tuple[int, float, float]] = []
        for row in rows[1:]:
            try:
                item_no    = int(float(row[idx_no]))
                unit_price = float(row[idx_price]) if row[idx_price] else 0.0
                tax_rate   = float(row[idx_tax]) if idx_tax is not None and len(row) > idx_tax and row[idx_tax] else 0.0
                updates.append((item_no, unit_price, tax_rate))
            except (ValueError, IndexError):
                continue

        if not updates:
            raise HTTPException(status_code=400, detail="No valid rows to import")

        li_res   = get_client().table("quotation_line_items").select("id,item_no,quantity").eq("quotation_id", quote_id).execute()
        existing = {r["item_no"]: r for r in (li_res.data or [])}

        for item_no, unit_price, tax_rate in updates:
            if item_no not in existing:
                continue
            row_data   = existing[item_no]
            qty        = float(row_data.get("quantity") or 0)
            line_total = round(qty * unit_price * (1 + tax_rate / 100), 2)
            get_client().table("quotation_line_items").update({
                "unit_price": unit_price,
                "tax_rate":   tax_rate,
                "line_total": line_total,
            }).eq("id", row_data["id"]).execute()

        li_all    = get_client().table("quotation_line_items").select("line_total").eq("quotation_id", quote_id).execute()
        sub_total = round(sum(r.get("line_total") or 0 for r in (li_all.data or [])), 2)
        q_res     = get_client().table("quotations").select("discount_pct,markup_pct,shipping_charges").eq("id", quote_id).execute()
        q_meta    = q_res.data[0] if q_res.data else {}
        discount  = float(q_meta.get("discount_pct") or 0)
        markup    = float(q_meta.get("markup_pct") or 0)
        shipping  = float(q_meta.get("shipping_charges") or 0)
        grand     = round(sub_total - sub_total * discount / 100 + sub_total * markup / 100 + shipping, 2)
        get_client().table("quotations").update({"sub_total": sub_total, "total": grand}).eq("id", quote_id).execute()

        li_updated = get_client().table("quotation_line_items").select("*").eq("quotation_id", quote_id).order("item_no").execute()
        return _ok({"line_items": li_updated.data or [], "sub_total": sub_total, "total": grand})
    except HTTPException:
        raise
    except Exception as exc:
        print(f"  [error] import_prices: {exc}")
        raise HTTPException(status_code=500, detail="Server error")


@app.get("/api/quotations/{quote_id}")
def get_quotation(quote_id: str, user: dict = Depends(verify_jwt)):
    try:
        res = get_client().table("quotations").select("*").eq("id", quote_id).execute()
        if not res.data:
            raise HTTPException(status_code=404, detail="Quotation not found")
        q  = res.data[0]
        li = get_client().table("quotation_line_items").select("*").eq("quotation_id", quote_id).order("item_no").execute()
        q["line_items"] = li.data or []
        return _ok(q)
    except HTTPException:
        raise
    except Exception as exc:
        print(f"  [error] get_quotation: {exc}")
        raise HTTPException(status_code=500, detail="Server error")


@app.put("/api/quotations/{quote_id}")
def update_quotation(quote_id: str, body: dict = Body(default={}), user: dict = Depends(verify_jwt)):
    try:
        exists = get_client().table("quotations") \
            .select("id,quote_seq,quote_number,company").eq("id", quote_id).execute()
        if not exists.data:
            raise HTTPException(status_code=404, detail="Quotation not found")
        before = exists.data[0]
        items  = body.get("line_items") or []
        update = {
            "company":           str(body.get("company") or "spm").lower(),
            "client":            str(body.get("client") or "chevron").lower(),
            "status":            body.get("status") or "draft",
            "reference_po":      body.get("reference_po"),
            "recipient_name":    body.get("recipient_name"),
            "recipient_dept":    body.get("recipient_dept"),
            "recipient_company": body.get("recipient_company"),
            "recipient_tel":     body.get("recipient_tel"),
            "recipient_email":   body.get("recipient_email"),
            "prepared_by":       body.get("prepared_by"),
            "subject":           body.get("subject"),
            "quote_date":        body.get("quote_date"),
            "validity_days":     int(body.get("validity_days") or 30),
            "lead_time":         body.get("lead_time"),
            "delivery_dest":     body.get("delivery_dest"),
            "country_import":    body.get("country_import"),
            "shipping_mode":     body.get("shipping_mode") or "Sea",
            "manufacturer":      body.get("manufacturer"),
            "weight":            body.get("weight"),
            "currency":          body.get("currency") or "USD",
            "discount_pct":      float(body.get("discount_pct") or 0),
            "markup_pct":        float(body.get("markup_pct") or 0),
            "markup_visible":    bool(body.get("markup_visible") if body.get("markup_visible") is not None else True),
            "vat_pct":           float(body.get("vat_pct") or 0),
            "vat_visible":       bool(body.get("vat_visible") if body.get("vat_visible") is not None else True),
            "shipping_charges":  float(body.get("shipping_charges") or 0),
            "sub_total":         float(body.get("sub_total") or 0),
            "total":             float(body.get("total") or 0),
            "notes":             body.get("notes"),
            "sig_name":          body.get("sig_name"),
            **_tc_visibility(body),
        }
        if body.get("status") == "sent":
            update["sent_at"] = datetime.now(timezone.utc).isoformat()
        # Only a quote with its own columns sends these, so a standard quote
        # saves exactly as before (and still saves if the migration is missing).
        if "line_columns" in body:
            update["line_columns"] = _quote_columns(body.get("line_columns"))

        # The number used to be built once, on create, and never touched again.
        # Change the client on a saved draft and the number kept the old code:
        # SPM-00002-NLNG went out to a customer who was not NLNG. The sequence
        # is left exactly as issued; only the code after it follows the client.
        seq = before.get("quote_seq")
        if seq:
            rebuilt = _quote_number_for(seq, update["client"],
                                        _quote_customer_name(body), update["company"])
            if rebuilt != (before.get("quote_number") or ""):
                update["quote_number"] = rebuilt
        # Existing rows are read BEFORE anything is touched, for the two
        # guards below. This used to delete every line item and then insert
        # the replacements, which meant any failure in between — a dropped
        # connection, a restart mid-request — destroyed a quote that had been
        # saved correctly, leaving a header with a total and nothing under it.
        existing = (
            get_client().table("quotation_line_items")
            .select("id").eq("quotation_id", quote_id).execute()
        ).data or []

        # Guard 1: never let an empty payload erase a priced quote. A failed
        # price import blanks the form on screen and the next Save then sends
        # zero items, which is how a good quote gets wiped without anyone
        # touching a delete button. Clearing every line is not a real edit —
        # deleting the quote is the way to do that.
        if not items and existing:
            raise HTTPException(
                status_code=409,
                detail=(f"This would remove all {len(existing)} line items and "
                        "nothing was sent to replace them, so the quote was left "
                        "as it was. Reload it to get your lines back. To remove "
                        "the quote entirely, delete it instead."),
            )

        get_client().table("quotations").update(update).eq("id", quote_id).execute()

        # Guard 2: insert the replacements first, delete the old rows by id
        # afterwards. There is no transaction across two PostgREST calls, so
        # the order is the protection: if the insert fails the old rows are
        # still there, and the worst case is duplicates rather than an empty
        # quote. item_no carries no unique constraint, so both sets can coexist
        # for the moment in between.
        if items:
            get_client().table("quotation_line_items").insert(
                _quote_line_rows(quote_id, items)).execute()
        if existing:
            get_client().table("quotation_line_items") \
                .delete().in_("id", [r["id"] for r in existing]).execute()
        return _ok({"ok": True, "quote_number": update.get("quote_number")
                    or before.get("quote_number")})
    except HTTPException:
        raise
    except Exception as exc:
        print(f"  [error] update_quotation: {exc}")
        _columns_missing(exc)
        raise HTTPException(status_code=500, detail="Server error")


@app.delete("/api/quotations/{quote_id}")
def delete_quotation(quote_id: str, user: dict = Depends(verify_jwt)):
    try:
        exists = get_client().table("quotations").select("id").eq("id", quote_id).execute()
        if not exists.data:
            raise HTTPException(status_code=404, detail="Quotation not found")
        get_client().table("quotation_line_items").delete().eq("quotation_id", quote_id).execute()
        get_client().table("quotations").delete().eq("id", quote_id).execute()
        return _ok({"ok": True})
    except HTTPException:
        raise
    except Exception as exc:
        print(f"  [error] delete_quotation: {exc}")
        raise HTTPException(status_code=500, detail="Server error")


# ══════════════════════════════════════════════════════════════════════════════
# SPM PURCHASE ORDERS — the POs Special Piping raises on its own suppliers.
#
# Filled in by hand, not parsed from email: the material comes from a different
# supplier almost every time, so there is nothing stable to parse. Stored in
# spm_pos / spm_po_line_items, which are deliberately NOT the spm_purchase_orders
# table the listeners own — see migrations/create_spm_pos.sql.
# ══════════════════════════════════════════════════════════════════════════════

# PostgREST reports a column the code expects but the table does not have as
# PGRST204 (or 42703 straight from Postgres), and the generic handler turned
# that into a bare "Server error" 500 — which says nothing about the one thing
# that fixes it. A migration that has not been run is the most likely reason a
# new page fails on its first use, so it gets named.
_SCHEMA_ERRORS = ("PGRST204", "42703", "PGRST205", "42P01")


# Which migration creates which table, so the message names the file to run
# rather than a generic "check your database".
_TABLE_MIGRATIONS = {
    "spm_pos":           "create_spm_pos.sql",
    "spm_po_line_items": "create_spm_pos.sql",
    "stock_items":       "create_stock.sql",
    "stock_movements":   "create_stock.sql",
    "quotations":        "create_quotations.sql",
    "ask_chats":         "create_ask_chats.sql",
    "ask_messages":      "create_ask_chats.sql",
    "ask_memory":        "create_ask_memory.sql",
}


def _migration_for(table: str) -> str:
    return "migrations/" + _TABLE_MIGRATIONS.get(table, "the migration for it")


class _Flipped:
    """A match whose two groups are the other way round.

    Postgres writes "column <table>.<column>", PostgREST writes "'<column>'
    column of '<table>'". Swapping here keeps one code path for both.
    """

    def __init__(self, match):
        self._groups = (match.group(2), match.group(1))

    def group(self, n: int) -> str:
        return self._groups[n - 1]


def _flip(match):
    return _Flipped(match) if match else None


def _schema_gap(exc: Exception) -> str | None:
    """The missing column or table named in a PostgREST error, or None."""
    text = str(exc)
    if not any(code in text for code in _SCHEMA_ERRORS):
        return None

    # Two shapes again. PostgREST's schema cache says "the 'x' column of 'y'";
    # Postgres itself says "column y.x does not exist" — and only the first was
    # being read, so a missing stock_seq produced a message that named neither
    # the column nor the migration.
    found = (re.search(r"'([A-Za-z_][A-Za-z0-9_]*)' column of '([A-Za-z_][A-Za-z0-9_]*)'", text)
             or _flip(re.search(r"column ([A-Za-z_][A-Za-z0-9_]*)\.([A-Za-z_][A-Za-z0-9_]*) "
                                r"does not exist", text)))
    if found:
        column, table = found.group(1), found.group(2)
        return (f"The database is missing the '{column}' column on {table}. Run "
                f"{_migration_for(table)} in Supabase — it has the exact "
                f"statements at the bottom.")

    # Two shapes reach here: Postgres' own 'relation "x" does not exist' and
    # PostgREST's "Could not find the table 'public.x' in the schema cache".
    # Reading the name out of BOTH matters — defaulting to a guess once told
    # somebody their spm_pos table was missing when it was stock_items.
    # The table named after "Could not find", never the hint's guess: PostgREST
    # adds "Perhaps you meant the table 'public.parked_emails'", and the hint can
    # come first in the error text.
    missing = (re.search(r'relation "?([A-Za-z_][A-Za-z0-9_.]*)"? does not exist', text)
               or re.search(r"Could not find the table '(?:public\.)?([A-Za-z_][A-Za-z0-9_]*)'", text)
               or re.search(r"table '(?:public\.)?([A-Za-z_][A-Za-z0-9_]*)'", text))
    if missing:
        table = missing.group(1).split(".")[-1]
        return (f"The database has no {table} table yet, so nothing was saved. "
                f"Run {_migration_for(table)} in Supabase.")

    return ("The database does not match what this page expects, so nothing was "
            "saved. Run the migration for this page in Supabase.")


_PO_STATUSES = {"draft", "issued", "cancelled"}

# The client code that goes into the PO number. Chevron's is taken from the
# real orders — every one of the 45 SPM POs on file reads "S.P.M.-C.N.L.-…",
# not "CNL". The rest follow the quotation codes.
_PO_CLIENT_CODES = {
    "chevron": "C.N.L.",
    "nlng":    "NLNG",
    "seplat":  "SEP",
    "exxon":   "MPN",
    "total":   "TEN",
    "gca":     "GCA",
    "others":  "OTH",
}

# Trailing company forms are dropped before the supplier name goes into the
# number: the POs on file end "-FLEXITALLIC", not "-FLEXITALLICLIMITED".
_CO_SUFFIX_RE = re.compile(
    r"\b(LIMITED|LTD|INCORPORATED|INC|LLC|PLC|COMPANY|CO|CORP|CORPORATION|GMBH|BV|SA|NIG)\b\.?",
    re.IGNORECASE)


def _supplier_slug(company: str) -> str:
    """'Rollstud Limited' → 'ROLLSTUD'. 'MetalsDepot' → 'METALSDEPOT'."""
    name = _CO_SUFFIX_RE.sub(" ", str(company or ""))
    return re.sub(r"[^A-Za-z0-9]", "", name).upper()


def _pad_client_po(value: str) -> str:
    """Restore the leading zeros a client PO loses when it is typed.

    Chevron POs are ten digits beginning 006, and on the line-item table people
    write them the short way — the blueprint workbook has '61484185' against a
    PO filed as '0061484185'. The number on the paper has to match the one the
    client uses, so a bare 8- or 9-digit number is padded back to ten.

    Only that length is touched. A ten-digit number is already whole (NLNG's
    4200089xxx, Mobil's 4501xxxxxx), and anything carrying a letter or a slash
    is somebody's own reference — 'SS/29/01/25/SPM/6113' — and is left exactly
    as written.
    """
    text = str(value or "").strip()
    return text.zfill(10) if text.isdigit() and 8 <= len(text) <= 9 else text


def _client_pos_from_items(items: list) -> list[str]:
    """The client POs an order covers, read off its line items.

    There is no separate field for these: the P.O. No. column on the table is
    the one place they are typed, so the number cannot drift from what the
    supplier is actually being asked to ship against. Repeats collapse and the
    order typed is kept — the people reading the number expect their own
    ordering, not a sorted one.
    """
    seen, out = set(), []
    for item in items or []:
        po = _pad_client_po(item.get("client_po_no"))
        if po and po not in seen:
            seen.add(po)
            out.append(po)
    return out


def _po_client_code(client: str, client_name: str = "") -> str:
    """The code that sits after S.P.M. in the number.

    A client off the list has a fixed code. "Others" is a one-off customer who
    has none, so the code is built from the name typed for them — the same
    initials rule the quotations already use, so the two documents name the
    same customer the same way.
    """
    key = (client or "").lower()
    if key == "others" and (client_name or "").strip():
        return _initials_from_name(client_name)
    return _PO_CLIENT_CODES.get(key, "OTH")


def _po_number(client: str, client_name: str, client_pos: list,
               supplier: str, ref: int) -> str:
    """Build the standard SPM purchase order number.

        S.P.M.-C.N.L.-3101-0061451715-0061451710-0061448744-FLEXITALLIC

    Company · client code · the running reference · every client PO the order
    covers · the supplier. This is the shape of all 62 SPM POs already on
    file, Chevron and NLNG alike, so a PO raised here is indistinguishable
    from one typed by hand.
    """
    parts = ["S.P.M.", _po_client_code(client, client_name), str(ref)]
    parts += list(client_pos or [])
    slug = _supplier_slug(supplier)
    if slug:
        parts.append(slug)
    return "-".join(parts)


def _next_po_seq() -> int:
    """The next running reference, shared across every client.

    The counter is one sequence for the whole company, not one per client:
    the NLNG orders on file run 3039-3111 and the Chevron ones 3037-3130, and
    they interleave. So the next number is taken from the highest reference
    anywhere — the Chevron pipeline, the NLNG pipeline, and the orders raised
    on this page — and never from one of them alone, which would hand out a
    number another pipeline had already used.
    """
    highest = 0
    client = get_client()

    try:
        res = client.table("spm_purchase_orders").select("spm_po_ref").limit(2000).execute()
        for row in res.data or []:
            ref = str(row.get("spm_po_ref") or "").strip()
            if ref.isdigit():
                highest = max(highest, int(ref))
    except Exception as exc:
        print(f"  [warn] _next_po_seq: chevron refs unreadable ({exc})")

    try:
        res = client.table("nlng_orders").select("spm_po_number") \
            .not_.is_("spm_po_number", "null").limit(2000).execute()
        for row in res.data or []:
            found = re.search(r"S\.?P\.?M\.?[-\s]*(?:[A-Z.]+[-\s]+)?(\d{3,5})\b",
                              str(row.get("spm_po_number") or ""), re.IGNORECASE)
            if found:
                highest = max(highest, int(found.group(1)))
    except Exception as exc:
        print(f"  [warn] _next_po_seq: nlng refs unreadable ({exc})")

    try:
        res = client.table("spm_pos").select("po_seq") \
            .order("po_seq", desc=True).limit(1).execute()
        highest = max(highest, int((res.data or [{}])[0].get("po_seq") or 0))
    except Exception as exc:
        print(f"  [warn] _next_po_seq: own refs unreadable ({exc})")

    # Refusing to guess beats handing out a duplicate reference: if every
    # source above failed, the highest is still 0 and the caller gets told.
    if not highest:
        raise HTTPException(
            status_code=503,
            detail="Could not read the last PO reference, so no number could be "
                   "issued and nothing was saved. Your order is still on screen — "
                   "please press Save again.",
        )
    return highest + 1


def _po_line_rows(po_id: str, items: list) -> list[dict]:
    return [{
        "spm_po_id":    po_id,
        "item_no":      item.get("item_no") or idx + 1,
        "client_po_no": _pad_client_po(item.get("client_po_no")) or None,
        "quote_ref":    (item.get("quote_ref") or "").strip() or None,
        "description":  item.get("description"),
        "quantity":     float(item.get("quantity") or 0),
        "unit_price":   float(item.get("unit_price") or 0),
        "line_total":   float(item.get("line_total") or 0),
    } for idx, item in enumerate(items)]


def _po_record(body: dict) -> dict:
    status = str(body.get("status") or "draft").lower()
    return {
        "client":              (body.get("client") or "").strip().lower() or None,
        "client_name":        (body.get("client_name") or "").strip() or None,
        "status":             status if status in _PO_STATUSES else "draft",
        "po_date":            body.get("po_date") or None,
        "vendor_name":        body.get("vendor_name"),
        "vendor_role":        body.get("vendor_role"),
        "vendor_company":     body.get("vendor_company"),
        "vendor_address":     body.get("vendor_address"),
        "vendor_email":       body.get("vendor_email"),
        "deliver_to":         body.get("deliver_to"),
        "shipping_terms":     body.get("shipping_terms"),
        "shipping_method":    body.get("shipping_method"),
        "delivery_date":      body.get("delivery_date"),
        "manager":            body.get("manager"),
        "sales_person":       body.get("sales_person"),
        "currency":           (body.get("currency") or "USD").upper(),
        "discount_pct":       float(body.get("discount_pct") or 0),
        "markup_pct":         float(body.get("markup_pct") or 0),
        "discount_visible":   body.get("discount_visible", True),
        "markup_visible":     body.get("markup_visible", True),
        "total":              float(body.get("total") or 0),
        "notes":              body.get("notes"),
        # Stored so the form can detect on load that a manual override is active.
        "po_number_override": (body.get("po_number_override") or "").strip() or None,
    }


@app.get("/api/spm_pos")
def list_spm_pos(user: dict = Depends(verify_jwt)):
    try:
        res = get_client().table("spm_pos").select("*").order("created_at", desc=True).execute()
        return _ok(res.data or [])
    except Exception as exc:
        print(f"  [error] list_spm_pos: {exc}")
        gap = _schema_gap(exc)
        if gap:
            raise HTTPException(status_code=503, detail=gap)
        raise HTTPException(status_code=500, detail="Server error")


@app.get("/api/spm_pos/{po_id}")
def get_spm_po(po_id: str, user: dict = Depends(verify_jwt)):
    try:
        res = get_client().table("spm_pos").select("*").eq("id", po_id).execute()
        if not res.data:
            raise HTTPException(status_code=404, detail="Purchase order not found")
        po = res.data[0]
        li = get_client().table("spm_po_line_items").select("*") \
            .eq("spm_po_id", po_id).order("item_no").execute()
        po["line_items"] = li.data or []
        return _ok(po)
    except HTTPException:
        raise
    except Exception as exc:
        print(f"  [error] get_spm_po: {exc}")
        gap = _schema_gap(exc)
        if gap:
            raise HTTPException(status_code=503, detail=gap)
        raise HTTPException(status_code=500, detail="Server error")


@app.post("/api/spm_pos")
def create_spm_po(body: dict = Body(default={}), user: dict = Depends(verify_jwt)):
    try:
        items  = body.get("line_items") or []
        seq    = _next_po_seq()
        record = _po_record(body)
        client_pos = _client_pos_from_items(items)
        record["po_seq"]    = seq
        # Stored alongside the number so the list page can show and search the
        # client POs without opening every order and reading its line items.
        record["client_po"] = " ".join(client_pos) or None
        auto_number = _po_number(record["client"], record["client_name"],
                                 client_pos, record["vendor_company"], seq)
        # A manual override from the form takes precedence over the auto number.
        record["po_number"] = record.pop("po_number_override") or auto_number
        record["created_by"] = user.get("name") or user.get("email")

        res = get_client().table("spm_pos").insert(record).execute()
        if not res.data:
            raise HTTPException(status_code=500, detail="Insert failed")
        po_id = res.data[0]["id"]

        if items:
            # Same rollback as the quotations: the header is already committed
            # and PostgREST has no transaction spanning two tables, so a PO with
            # a total and no lines would look saved in the list while being
            # useless. Undo the header instead and let the user press Save again.
            try:
                get_client().table("spm_po_line_items").insert(
                    _po_line_rows(po_id, items)).execute()
            except Exception as li_exc:
                print(f"  [error] create_spm_po line items ({record['po_number']}): {li_exc}")
                try:
                    get_client().table("spm_pos").delete().eq("id", po_id).execute()
                except Exception as undo_exc:
                    print(f"  [error] could not roll back {record['po_number']}: {undo_exc}")
                raise HTTPException(
                    status_code=503,
                    detail="Could not save the line items — nothing was saved. "
                           "Your order is still on screen, please press Save again.",
                )
        return _ok({"ok": True, "id": po_id, "po_number": record["po_number"],
                    "po_seq": seq})
    except HTTPException:
        raise
    except Exception as exc:
        print(f"  [error] create_spm_po: {exc}")
        gap = _schema_gap(exc)
        if gap:
            raise HTTPException(status_code=503, detail=gap)
        raise HTTPException(status_code=500, detail="Server error")


@app.put("/api/spm_pos/{po_id}")
def update_spm_po(po_id: str, body: dict = Body(default={}), user: dict = Depends(verify_jwt)):
    try:
        exists = get_client().table("spm_pos").select("id,po_seq").eq("id", po_id).execute()
        if not exists.data:
            raise HTTPException(status_code=404, detail="Purchase order not found")
        items  = body.get("line_items") or []
        update = _po_record(body)
        # The running reference is issued once and never reissued — editing the
        # client, the vendor or the line items renumbers the rest of the string
        # around it, but a reference already quoted to a supplier must not move.
        client_pos = _client_pos_from_items(items)
        update["client_po"] = " ".join(client_pos) or None
        auto_number = _po_number(update["client"], update["client_name"],
                                 client_pos, update["vendor_company"],
                                 int(exists.data[0].get("po_seq") or 0))
        # Honour a manual override; clear po_number_override when reverting to auto.
        update["po_number"] = update.pop("po_number_override") or auto_number
        if update["status"] == "issued":
            update["issued_at"] = datetime.now(timezone.utc).isoformat()

        existing = get_client().table("spm_po_line_items").select("id") \
            .eq("spm_po_id", po_id).execute().data or []

        # Guard 1: an empty payload never erases the lines of a saved order.
        # Clearing every line is not an edit — deleting the order is.
        if not items and existing:
            raise HTTPException(
                status_code=409,
                detail=(f"This would remove all {len(existing)} line items and "
                        "nothing was sent to replace them, so the order was left "
                        "as it was. Reload it to get your lines back. To remove "
                        "the order entirely, delete it instead."),
            )

        get_client().table("spm_pos").update(update).eq("id", po_id).execute()

        # Guard 2: insert the replacements BEFORE deleting the old rows. With no
        # transaction across the two calls the order is the protection — a failed
        # insert leaves the old lines in place, and the worst case is duplicates
        # rather than an order with nothing on it.
        if items:
            get_client().table("spm_po_line_items").insert(
                _po_line_rows(po_id, items)).execute()
        if existing:
            get_client().table("spm_po_line_items") \
                .delete().in_("id", [r["id"] for r in existing]).execute()
        return _ok({"ok": True, "po_number": update["po_number"],
                    "po_seq": exists.data[0].get("po_seq")})
    except HTTPException:
        raise
    except Exception as exc:
        print(f"  [error] update_spm_po: {exc}")
        gap = _schema_gap(exc)
        if gap:
            raise HTTPException(status_code=503, detail=gap)
        raise HTTPException(status_code=500, detail="Server error")


@app.delete("/api/spm_pos/{po_id}")
def delete_spm_po(po_id: str, user: dict = Depends(verify_jwt)):
    try:
        exists = get_client().table("spm_pos").select("id").eq("id", po_id).execute()
        if not exists.data:
            raise HTTPException(status_code=404, detail="Purchase order not found")
        get_client().table("spm_po_line_items").delete().eq("spm_po_id", po_id).execute()
        get_client().table("spm_pos").delete().eq("id", po_id).execute()
        return _ok({"ok": True})
    except HTTPException:
        raise
    except Exception as exc:
        print(f"  [error] delete_spm_po: {exc}")
        gap = _schema_gap(exc)
        if gap:
            raise HTTPException(status_code=503, detail=gap)
        raise HTTPException(status_code=500, detail="Server error")


@app.get("/api/spm_pos/{po_id}/pdf")
def get_spm_po_pdf(po_id: str, user: dict = Depends(verify_jwt)):
    try:
        res = get_client().table("spm_pos").select("*").eq("id", po_id).execute()
        if not res.data:
            raise HTTPException(status_code=404, detail="Purchase order not found")
        po = res.data[0]
        li = get_client().table("spm_po_line_items").select("*") \
            .eq("spm_po_id", po_id).order("item_no").execute()
        from spm_po_pdf import generate_spm_po_pdf
        pdf_bytes = generate_spm_po_pdf(po, li.data or [])
        fname = re.sub(r"[^\w\s\-]", "", po.get("po_number") or "").strip().replace(" ", "_")
        fname = (fname or f"SPM_PO_{po_id}") + ".pdf"
        return Response(
            content=pdf_bytes,
            media_type="application/pdf",
            headers={
                "Content-Disposition": f'attachment; filename="{fname}"',
                "Cache-Control": "no-cache",
            },
        )
    except HTTPException:
        raise
    except Exception as exc:
        print(f"  [error] get_spm_po_pdf: {exc}")
        raise HTTPException(status_code=500, detail="PDF generation failed")


# ══════════════════════════════════════════════════════════════════════════════
# STOCK — the manual register of what is physically on the shelf.
#
# Not calculated from the order pipeline, because the pipeline has no numbers to
# calculate from: of 154 warehouse replies on file none carry a count. So the
# count is entered by hand and every change is logged, which is what lets the
# number on screen be explained a month later.
# ══════════════════════════════════════════════════════════════════════════════


def _num_or_none(value):
    """A finite number, or None.

    bool is excluded on purpose — float(True) is 1.0, and a stray true in a
    payload becoming a quantity of 1 is the kind of thing nobody ever finds.
    NaN and infinity are excluded because numeric(14,3) rejects them at the
    database, turning a saved count into a 500 after the fact.
    """
    if isinstance(value, bool) or value is None or value == "":
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if num != num or num in (float("inf"), float("-inf")):
        return None
    return num


# numeric(14,3) holds 11 digits before the point. Anything bigger is a typo —
# a slipped keyboard, a pasted phone number — and is refused with a message
# rather than accepted and then rejected by the database.
_QTY_LIMIT = 10 ** 11


def _stock_quantity(body: dict) -> float:
    """The counted quantity, or a 400 explaining why it was not accepted.

    Blank used to become 0. On a stock count "I did not type a number" and "I
    counted none" are completely different statements, and silently recording
    the second when someone meant the first is how a shelf full of gaskets
    reads as empty.
    """
    raw = body.get("quantity")
    qty = _num_or_none(raw)
    if qty is None:
        raise HTTPException(
            status_code=400,
            detail="Enter the quantity you counted. If there are none left, type 0.",
        )
    if abs(qty) >= _QTY_LIMIT:
        raise HTTPException(
            status_code=400,
            detail=f"{qty:,.0f} is too large to be a count — check the number.",
        )
    return round(qty, 3)


def _fallback_stock_seq() -> int:
    """The next number when the database is not issuing them.

    Only used when stock_seq comes back empty, which means the sequence in
    migrations/create_stock.sql was never created. Counting from the highest
    surviving row is wrong in two ways — a deleted item's number comes back
    round, and two people adding at once both read the same highest — so this
    is a last resort that keeps the page working, not the intended path.
    """
    try:
        res = get_client().table("stock_items").select("stock_seq") \
            .order("stock_seq", desc=True).limit(1).execute()
        return int((res.data or [{}])[0].get("stock_seq") or 0) + 1
    except Exception:
        return 1


def _stock_id(seq: int) -> str:
    return f"STK-{int(seq):04d}"


def _stock_record(body: dict) -> dict:
    # stock_id and stock_seq are deliberately absent: they are issued by the
    # database on insert and never taken from the form.
    return {
        "description": (body.get("description") or "").strip(),
        "uom":         (body.get("uom") or "EA").strip().upper() or "EA",
        "unit_cost":   _num_or_none(body.get("unit_cost")),
        "notes":       (body.get("notes") or "").strip() or None,
    }


@app.get("/api/stock")
def list_stock(user: dict = Depends(verify_jwt)):
    try:
        # Every page of it: .limit(5000) was asked for, but the database never
        # hands back more than 1,000 rows at once.
        rows = _all_rows(lambda: get_client().table("stock_items").select("*")
                         .order("stock_seq", desc=True).order("id"))
        # The label is written a moment after the insert, so a row whose second
        # write failed has a number but no label. Deriving it here means that
        # row still reads STK-0042 instead of a dash nobody can quote.
        for row in rows:
            if not row.get("stock_id") and row.get("stock_seq"):
                row["stock_id"] = _stock_id(int(row["stock_seq"]))
        return _ok(rows)
    except Exception as exc:
        print(f"  [error] list_stock: {exc}")
        gap = _schema_gap(exc)
        if gap:
            raise HTTPException(status_code=503, detail=gap)
        raise HTTPException(status_code=500, detail="Server error")


@app.get("/api/stock/{item_id}")
def get_stock_item(item_id: str, user: dict = Depends(verify_jwt)):
    try:
        res = get_client().table("stock_items").select("*").eq("id", item_id).execute()
        if not res.data:
            raise HTTPException(status_code=404, detail="Stock item not found")
        item = res.data[0]
        if not item.get("stock_id") and item.get("stock_seq"):
            item["stock_id"] = _stock_id(int(item["stock_seq"]))
        moves = get_client().table("stock_movements").select("*") \
            .eq("stock_item_id", item_id).order("created_at", desc=True).limit(200).execute()
        item["movements"] = moves.data or []
        return _ok(item)
    except HTTPException:
        raise
    except Exception as exc:
        print(f"  [error] get_stock_item: {exc}")
        raise HTTPException(status_code=500, detail="Server error")


@app.post("/api/stock")
def create_stock_item(body: dict = Body(default={}), user: dict = Depends(verify_jwt)):
    try:
        record = _stock_record(body)
        if not record["description"]:
            raise HTTPException(status_code=400, detail="A description is required.")
        qty = _stock_quantity(body)
        record["quantity"]        = qty
        record["last_counted_at"] = datetime.now(timezone.utc).isoformat()
        record["created_by"]      = user.get("name") or user.get("email")

        # stock_seq is left to the database, which defaults it from a sequence.
        # That is what makes the number safe: a delete cannot give it back, and
        # two people counting at the same moment cannot both be handed it.
        res = get_client().table("stock_items").insert(record).execute()
        if not res.data:
            raise HTTPException(status_code=500, detail="Insert failed")
        item_id = res.data[0]["id"]

        seq = _num_or_none(res.data[0].get("stock_seq"))
        seq = int(seq) if seq else _fallback_stock_seq()
        stock_id = _stock_id(seq)
        try:
            get_client().table("stock_items").update(
                {"stock_id": stock_id, "stock_seq": seq}).eq("id", item_id).execute()
        except Exception as exc:
            # The item is saved and counted; only its label is missing. Losing
            # the count to a failed label would be the worse trade.
            print(f"  [warn] stock id not written for {item_id}: {exc}")

        # The opening count is itself a movement. Without it the history starts
        # blank and the first number on the card has no explanation.
        logged = _log_stock_move(item_id, qty, qty,
                                 (body.get("note") or "Opening count").strip(), user)
        return _ok({"ok": True, "id": item_id, "stock_id": stock_id,
                    "stock_seq": seq, "logged": logged})
    except HTTPException:
        raise
    except Exception as exc:
        print(f"  [error] create_stock_item: {exc}")
        gap = _schema_gap(exc)
        if gap:
            raise HTTPException(status_code=503, detail=gap)
        raise HTTPException(status_code=500, detail="Server error")


def _log_stock_move(item_id: str, change: float, after: float,
                    note: str, user: dict) -> bool:
    """Record a quantity change. Returns False if the history entry did not save.

    The count itself is never rolled back for a failed history entry — a
    recorded count with a gap in its history beats losing the count. But the
    caller is told, so the person who just walked the warehouse finds out now
    rather than discovering a hole in the history next month.
    """
    try:
        get_client().table("stock_movements").insert({
            "stock_item_id":  item_id,
            "change":         round(float(change), 3),
            "quantity_after": round(float(after), 3),
            "note":           note or None,
            "created_by":     user.get("name") or user.get("email"),
        }).execute()
        return True
    except Exception as exc:
        print(f"  [warn] stock movement not logged for {item_id}: {exc}")
        return False


@app.put("/api/stock/{item_id}")
def update_stock_item(item_id: str, body: dict = Body(default={}),
                      user: dict = Depends(verify_jwt)):
    try:
        res = get_client().table("stock_items").select("*").eq("id", item_id).execute()
        if not res.data:
            raise HTTPException(status_code=404, detail="Stock item not found")
        before = res.data[0]

        update = _stock_record(body)
        if not update["description"]:
            raise HTTPException(status_code=400, detail="A description is required.")
        update["updated_at"] = datetime.now(timezone.utc).isoformat()

        old_qty = _num_or_none(before.get("quantity")) or 0.0
        new_qty = _stock_quantity(body)

        # The form sends the quantity it was opened with. If the stored figure
        # has moved since, somebody else has counted this item in the meantime:
        # saving would wipe their count, and the history entry would be wrong
        # twice over — a change measured from a number that is no longer there.
        seen = _num_or_none(body.get("seen_quantity"))
        if seen is not None and abs(seen - old_qty) > 1e-9:
            raise HTTPException(
                status_code=409,
                detail=(f"Somebody else counted this item while you had it open — "
                        f"it now reads {old_qty:g}, not {seen:g}. Nothing was "
                        f"changed. Close this and open it again to see theirs."),
            )

        moved = abs(new_qty - old_qty) > 1e-9
        update["quantity"] = new_qty
        if moved:
            update["last_counted_at"] = datetime.now(timezone.utc).isoformat()

        # Saved only if the count is still the one read above. The check above
        # and this save are two steps, so two people pressing Save in the same
        # second could both pass it; tying the save to the old figure means the
        # second one changes nothing and is told why.
        saved = get_client().table("stock_items").update(update) \
            .eq("id", item_id).eq("quantity", before.get("quantity")).execute()
        if not saved.data:
            raise HTTPException(
                status_code=409,
                detail=("Somebody else saved this item at the same moment, so "
                        "yours was not saved. Close this and open it again to "
                        "see theirs, then enter your count again if it differs."),
            )
        logged = True
        if moved:
            logged = _log_stock_move(item_id, new_qty - old_qty, new_qty,
                                     (body.get("note") or "").strip(), user)
        return _ok({"ok": True, "moved": moved, "logged": logged})
    except HTTPException:
        raise
    except Exception as exc:
        print(f"  [error] update_stock_item: {exc}")
        raise HTTPException(status_code=500, detail="Server error")


# Who may remove a counted item. Adding and correcting counts is the
# warehouse's job; destroying one — along with every count ever recorded
# against it — is not something to be one mis-tap away from on a phone at a
# shelf. A miscounted item is corrected by editing it, which keeps the trail.
_STOCK_DELETE_ROLES = {"admin", "procurement"}


@app.delete("/api/stock/{item_id}")
def delete_stock_item(item_id: str, user: dict = Depends(verify_jwt)):
    try:
        if (user.get("role") or "") not in _STOCK_DELETE_ROLES:
            raise HTTPException(
                status_code=403,
                detail="Only an admin or procurement can delete a stock item, "
                       "because its whole count history goes with it. To correct "
                       "a count, edit the item and change the quantity instead.",
            )
        exists = get_client().table("stock_items").select("id").eq("id", item_id).execute()
        if not exists.data:
            raise HTTPException(status_code=404, detail="Stock item not found")
        # One step. Its history goes with it through the database's own
        # "on delete cascade" (migrations/create_stock.sql). Deleting the
        # history first could leave an item standing with none if the second
        # delete failed.
        get_client().table("stock_items").delete().eq("id", item_id).execute()
        return _ok({"ok": True})
    except HTTPException:
        raise
    except Exception as exc:
        print(f"  [error] delete_stock_item: {exc}")
        raise HTTPException(status_code=500, detail="Server error")


