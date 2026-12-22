"""AP invoice reading: Claude reads the vendor invoice (PDF / JPG / PNG) so
the form can be prefilled and the entered amount checked against the
document. It is an aid only: the preparer confirms every field, nothing is
posted from what Claude reads, and a gap between the amount entered and the
amount on the invoice is shown to the approvers, never silently fixed.

Needs ANTHROPIC_API_KEY; without it the feature is simply off.
"""
import base64
import json
import re
from difflib import SequenceMatcher

from app.config import ANTHROPIC_API_KEY

MODEL = "claude-opus-5-5"
MATCH_TOLERANCE = 0.01          # entered total may differ from the invoice by at most 1%

SCHEMA = {
    "type": "object",
    "properties": {
        "vendor_name": {"type": "string", "description": "The seller / supplier issuing the invoice"},
        "vendor_registration_no": {"type": "string", "description": "Company registration or tax number of the seller, '' if none"},
        "buyer_name": {"type": "string", "description": "The company the invoice is billed to, as printed, '' if not shown"},
        "buyer_registration_no": {"type": "string", "description": "Registration or tax number of the buyer, '' if none"},
        "invoice_number": {"type": "string"},
        "po_number": {"type": "string", "description": "The buyer's purchase order number quoted on the invoice, '' if none"},
        "invoice_date": {"type": "string", "description": "YYYY-MM-DD, '' if not shown"},
        "due_date": {"type": "string", "description": "YYYY-MM-DD, '' if not shown"},
        "currency": {"type": "string", "description": "ISO 4217 code, e.g. MYR, IDR, USD"},
        "subtotal": {"type": "number"},
        "tax_amount": {"type": "number"},
        "total_amount": {"type": "number", "description": "Amount payable including tax"},
        "bank_name": {"type": "string", "description": "Seller's bank for payment, '' if none"},
        "bank_account_number": {"type": "string", "description": "'' if none"},
        "bank_account_name": {"type": "string", "description": "'' if none"},
        "line_items": {"type": "array", "items": {
            "type": "object",
            "properties": {"description": {"type": "string"}, "amount": {"type": "number"}},
            "required": ["description", "amount"], "additionalProperties": False}},
        "is_invoice": {"type": "boolean", "description": "false if the document is not a vendor invoice or bill"},
    },
    "required": ["vendor_name", "vendor_registration_no", "buyer_name", "buyer_registration_no", "invoice_number", "po_number", "invoice_date", "due_date",
                 "currency", "subtotal", "tax_amount", "total_amount", "bank_name", "bank_account_number",
                 "bank_account_name", "line_items", "is_invoice"],
    "additionalProperties": False,
}

PROMPT = ("Read this vendor invoice and return its fields. Copy numbers and references exactly as printed; "
          "amounts as plain numbers without thousands separators. Use '' or 0 for anything the document "
          "does not show, never a guess. The buyer is a Hexamatics group company, so the vendor is the "
          "other party.")


def enabled() -> bool:
    return bool(ANTHROPIC_API_KEY)


async def read_invoice(data: bytes, mime: str) -> dict:
    """→ the SCHEMA fields. Raises RuntimeError if Claude declines or fails."""
    import anthropic
    b64 = base64.standard_b64encode(data).decode()
    block = ({"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": b64}}
             if mime == "application/pdf" else
             {"type": "image", "source": {"type": "base64", "media_type": mime, "data": b64}})
    client = anthropic.AsyncAnthropic(api_key=ANTHROPIC_API_KEY)
    try:
        resp = await client.beta.messages.create(
            model=MODEL, max_tokens=16000,
            betas=["server-side-fallback-2026-07-01"], fallbacks="default",
            output_config={"effort": "low", "format": {"type": "json_schema", "schema": SCHEMA}},
            messages=[{"role": "user", "content": [block, {"type": "text", "text": PROMPT}]}],
        )
    except anthropic.APIStatusError as e:
        raise RuntimeError(f"Invoice reading failed ({e.status_code})") from e
    except anthropic.APIConnectionError as e:
        raise RuntimeError("Invoice reading service unreachable") from e
    if resp.stop_reason == "refusal":
        raise RuntimeError("The invoice could not be read")
    if resp.stop_reason == "max_tokens":
        raise RuntimeError("The invoice is too long to read automatically")
    text = next((b.text for b in resp.content if b.type == "text"), "")
    try:
        return json.loads(text)
    except ValueError as e:
        raise RuntimeError("The invoice reading came back unreadable") from e


def _norm(name: str) -> str:
    name = re.sub(r"\b(sdn|bhd|berhad|pt|tbk|pte|ltd|limited|private|pvt|inc|co|company|corp)\b\.?", " ",
                  (name or "").lower())
    return " ".join(re.sub(r"[^a-z0-9 ]", " ", name).split())


def match_vendor(name: str, vendors: list) -> dict | None:
    """The Zoho vendor whose name best matches the invoice's (≥ 0.85), else None."""
    target = _norm(name)
    if not target:
        return None
    best, score = None, 0.0
    for v in vendors:
        s = SequenceMatcher(None, target, _norm(v["name"])).ratio()
        if s > score:
            best, score = v, s
    return best if score >= 0.85 else None


def amount_check(entered_total: float, read_total, read_currency: str, entered_currency: str) -> dict:
    """Compare what was entered with what the invoice says (1% tolerance)."""
    try:
        read_total = float(read_total or 0)
    except (TypeError, ValueError):
        read_total = 0.0
    if read_total <= 0:
        return {"status": "unread", "message": "Total could not be read from the invoice"}
    if read_currency and entered_currency and read_currency.upper() != entered_currency.upper():
        return {"status": "mismatch", "readTotal": read_total,
                "message": f"Invoice is in {read_currency.upper()}, the bill is in {entered_currency}"}
    diff = abs(entered_total - read_total) / read_total
    if diff <= MATCH_TOLERANCE:
        return {"status": "match", "readTotal": read_total, "message": "Matches the invoice total"}
    return {"status": "mismatch", "readTotal": read_total,
            "message": f"Entered {entered_total:,.2f}; invoice shows {read_total:,.2f} ({diff:.1%} apart)"}
