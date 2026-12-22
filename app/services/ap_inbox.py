"""AP Inbox rules: turn what Claude read off an emailed invoice into a draft
AP – Overheads bill. No I/O here; app/routers/ap_inbox.py does the reading,
Zoho lookups and storage.

What is automatic and what is not
---------------------------------
APEX reads the invoice, picks the entity (the buyer on the invoice), matches
the Zoho vendor, checks it isn't already in APEX and fills in the bill from
the vendor's last bill. A person then checks the draft and submits it: the
business purpose, the 1st approver and the compliance answers are theirs to
give, and the normal approval route still runs before anything reaches Zoho.
Anything APEX is not sure of is put in front of a person with the reason
(REASONS) rather than guessed.
"""
import re
from datetime import date, timedelta
from difflib import SequenceMatcher

from app.services import ap as rules
from app.services import ap_pr as pr_rules
from app.services import invoice_reader

# Item statuses
RECEIVED = "received"          # stored, waiting to be read
READING = "reading"            # claimed by a reader
READY = "ready"                # draft bill prepared, waiting for a person to submit it
ATTENTION = "attention"        # needs a person: see reason_code
DUPLICATE = "duplicate"        # this invoice is already in APEX (or already in the inbox)
RAISED = "raised"              # a bill was raised from it
DISMISSED = "dismissed"        # a person decided it is not a bill to raise
OPEN_STATUSES = {RECEIVED, READING, READY, ATTENTION}
DONE_STATUSES = {RAISED, DISMISSED, DUPLICATE}

STATUS_LABELS = {
    RECEIVED: ("Waiting to be read", "neutral"),
    READING: ("Reading", "info"),
    READY: ("Ready to submit", "success"),
    ATTENTION: ("Needs attention", "warning"),
    DUPLICATE: ("Already in APEX", "neutral"),
    RAISED: ("Bill raised", "success"),
    DISMISSED: ("Dismissed", "neutral"),
}

REASONS = {
    "too_large": "The attachment is too large to forward from Gmail (over {mb} MB): download it from the email and raise the bill by hand",
    "unsupported_file": "The attachment is a {kind} file, which APEX can't read: open the email and raise the bill by hand if it is an invoice",
    "reading_off": "Invoice reading is not switched on (ANTHROPIC_API_KEY): fill in the bill by hand",
    "unreadable": "The invoice could not be read: {error}",
    "not_invoice": "This doesn't look like a vendor invoice (a statement, quotation, reminder or receipt?)",
    "entity_unclear": "Couldn't tell which Hexa entity the invoice is billed to{buyer}: choose the entity on the bill",
    "vendor_unknown": "Vendor \"{vendor}\" was not found in {entity}'s Zoho: add the vendor in Zoho, or pick it on the bill",
    "zoho_unavailable": "Zoho could not be reached to match the vendor ({error}): open the bill to finish it",
    "currency_mismatch": "The invoice is in {inv}, but the vendor in Zoho bills in {vendor}: check the vendor",
}

MAX_ATTEMPTS = 3                        # reading attempts before it is put in front of a person
STUCK_AFTER_SECONDS = 600               # a 'reading' claim older than this is taken over
ENTITY_MATCH = 0.85
ENTITY_MARGIN = 0.05


def reason(code: str, **kw) -> str:
    return REASONS[code].format(**kw)


def _norm(name: str) -> str:
    return invoice_reader._norm(name)


def match_entity(buyer_name: str, orgs: dict, aliases: dict | None = None) -> str | None:
    """The ORGS code the invoice is billed to, or None when it is not clear.

    An alias (AP_INBOX_ENTITY_ALIASES: name → code) or an entity name found
    inside the buyer text wins; otherwise the closest name, only if it is
    close (≥ 0.85) and clearly closer than any other entity's."""
    buyer = _norm(buyer_name)
    if not buyer:
        return None
    for alias, code in (aliases or {}).items():
        a = _norm(alias)
        if a and (a == buyer or re.search(rf"\b{re.escape(a)}\b", buyer)) and code in orgs:
            return code
    inside = {code for code, o in orgs.items()
              if _norm(o["name"]) and re.search(rf"\b{re.escape(_norm(o['name']))}\b", buyer)}
    if len(inside) == 1:
        return inside.pop()
    scores = sorted(((SequenceMatcher(None, buyer, _norm(o["name"])).ratio(), code) for code, o in orgs.items()),
                    reverse=True)
    if not scores or scores[0][0] < ENTITY_MATCH:
        return None
    if len(scores) > 1 and scores[0][0] - scores[1][0] < ENTITY_MARGIN:
        return None
    return scores[0][1]


def last_bill(requests: list) -> dict | None:
    """The vendor's most recent bill still standing (not rejected, cancelled,
    deleted or an advance) — the template for the draft."""
    live = [r for r in requests
            if r.get("status") not in (rules.REJECTED, rules.CANCELLED, rules.DELETED)
            and (r.get("kind") or rules.KIND_BILL) == rules.KIND_BILL]
    return max(live, key=lambda r: str(r.get("created_at") or "")) if live else None


def _num(v) -> float:
    try:
        return round(float(v or 0), 2)
    except (TypeError, ValueError):
        return 0.0


def _close(a: float, b: float, tol: float = 0.01) -> bool:
    return b > 0 and abs(a - b) <= b * tol


def _day(v) -> date | None:
    try:
        return date.fromisoformat(str(v)[:10]) if v else None
    except ValueError:
        return None


def draft_lines(read: dict, last: dict | None) -> tuple[list, list]:
    """Bill lines for the draft → (lines, notes). Line amounts are before tax
    (APEX adds the tax code's tax), so an invoice with tax uses its pre-tax
    amounts and the tax code of the vendor's last bill."""
    notes = []
    total, tax, sub = _num(read.get("total_amount")), _num(read.get("tax_amount")), _num(read.get("subtotal"))
    if tax > 0 and sub <= 0:
        sub = round(total - tax, 2)
    base = sub if tax > 0 else total
    items = [{"description": (i.get("description") or "").strip()[:200], "amount": _num(i.get("amount"))}
             for i in read.get("line_items") or [] if _num(i.get("amount")) > 0]
    if not (items and _close(sum(i["amount"] for i in items), base)):
        items = [{"description": f"Invoice {read.get('invoice_number') or ''}".strip(), "amount": base}]
    last_lines = (last or {}).get("lines") or []
    tax_id = next((l.get("tax_id") for l in last_lines if l.get("tax_id")), "") if tax > 0 else ""
    if tax > 0 and not tax_id:
        notes.append(f"The invoice shows tax of {read.get('currency') or ''} {tax:,.2f}: choose the tax code on the lines")
    out = []
    for n, item in enumerate(items):
        src = last_lines[n] if len(last_lines) == len(items) else (last_lines[0] if last_lines else {})
        out.append({"account_id": src.get("account_id") or "", "description": item["description"],
                    "amount": item["amount"], "tax_id": tax_id})
    if not last_lines:
        notes.append("First bill from this vendor in APEX: choose the expense account for each line")
    return out, notes


def build_draft(read: dict, entity: str, vendor: dict | None, last: dict | None) -> tuple[dict, list]:
    """The prefill for /ap/new (the shape of an ap_requests row) → (draft, notes)."""
    lines, notes = draft_lines(read, last)
    inv_date = _day(read.get("invoice_date"))
    due = _day(read.get("due_date"))
    if not due and inv_date and last:
        gap = (_day(last.get("due_date")) or inv_date) - (_day(last.get("invoice_date")) or inv_date)
        if gap.days > 0:
            due = inv_date + timedelta(days=gap.days)
            notes.append(f"No due date on the invoice: set to {gap.days} days, as on {last.get('reference')}")
    if not due:
        notes.append("No due date on the invoice: set it from the vendor's terms")
    draft = {
        "kind": rules.KIND_BILL, "entity": entity or "", "vendor_id": (vendor or {}).get("id", ""),
        "invoice_number": (read.get("invoice_number") or "").strip(),
        "invoice_date": inv_date.isoformat() if inv_date else "",
        "due_date": due.isoformat() if due else "",
        "fund_type": (last or {}).get("fund_type") or "operational",
        "business_purpose": (last or {}).get("business_purpose") or "",
        "contract_on_file": (last or {}).get("contract_on_file") or "",
        "vendor_registration": (last or {}).get("vendor_registration") or "",
        "wht_code": (last or {}).get("wht_code") or "",
        "tags": (last or {}).get("tags") or [],
        "lines": lines,
    }
    if last:
        notes.insert(0, f"Accounts, fund type, purpose and compliance answers copied from {last.get('reference')}: "
                        "check the business purpose fits this invoice")
    else:
        notes.append("Write the business purpose and answer the compliance questions")
    vccy, iccy = ((vendor or {}).get("currency") or "").upper(), (read.get("currency") or "").upper()
    if vendor and vccy and iccy and vccy != iccy:
        notes.append(reason("currency_mismatch", inv=iccy, vendor=vccy))
    return draft, notes


def triage(read: dict, *, entity: str | None, vendor: dict | None, vendors_error: str | None = None) -> tuple[str, str | None, str | None]:
    """→ (status, reason_code, reason) once the invoice is read and matched."""
    if read.get("is_invoice") is False:
        return ATTENTION, "not_invoice", reason("not_invoice")
    if not entity:
        buyer = (read.get("buyer_name") or "").strip()
        return ATTENTION, "entity_unclear", reason("entity_unclear", buyer=f" (\"{buyer}\")" if buyer else "")
    if vendors_error:
        return ATTENTION, "zoho_unavailable", reason("zoho_unavailable", error=vendors_error)
    if not vendor:
        return ATTENTION, "vendor_unknown", reason("vendor_unknown", vendor=read.get("vendor_name") or "?",
                                                  entity=entity)
    return READY, None, None


def duplicate_of(entity: str, vendor_id: str, invoice_number: str, requests: list, inbox_items: list,
                 self_id: str) -> str | None:
    """The AP reference (or earlier inbox item) this invoice repeats, if any."""
    key = rules.invoice_key(invoice_number)
    if not (entity and vendor_id and key):
        return None
    dup = rules.duplicate_of(requests, entity, vendor_id, key)
    if dup:
        return dup["reference"]
    for it in inbox_items:
        if (str(it.get("id")) != str(self_id) and it.get("status") in (READY, ATTENTION, RAISED)
                and it.get("entity") == entity and it.get("vendor_id") == vendor_id
                and rules.invoice_key(it.get("invoice_number") or "") == key):
            return it.get("request_reference") or f"the email \"{it.get('subject') or ''}\""
    return None


# ─── Purchase orders ──────────────────────────────────────────────────────────
# An invoice from a vendor with an open PO (an approved PR) is drafted against
# that PO: within what is left it needs Finance Approval only, as on the form.

def _ref_key(v: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (v or "").lower())


def pick_po(read: dict, open_pos: list) -> tuple[dict | None, str | None]:
    """The vendor's open PO this invoice is for → (po, note). The PO number
    printed on the invoice decides; without one, the vendor's only open PO.
    Never a guess between several."""
    if not open_pos:
        return None, None
    printed = (read.get("po_number") or "").strip()
    if printed:
        key = _ref_key(printed)
        hit = [p for p in open_pos if key and key in (_ref_key(p.get("zoho_po_number")), _ref_key(p.get("reference")))]
        if len(hit) == 1:
            return hit[0], None
        return None, (f"The invoice quotes PO {printed}, which is not one of this vendor's open POs in APEX: "
                      "choose the PO on the bill, or raise it without one")
    if len(open_pos) == 1:
        return open_pos[0], None
    return None, f"This vendor has {len(open_pos)} open POs: choose the one this invoice is for"


def apply_po(draft: dict, notes: list, po: dict, read: dict, currency: str) -> dict:
    """Put the draft against the PO → po summary for the inbox. Accounts and
    tax codes come from the PO (what was approved), the purpose from the PR."""
    gross = _num(read.get("total_amount"))
    match, errors = pr_rules.match_bill(po, entity=draft["entity"], vendor_id=draft["vendor_id"],
                                        currency=currency or po.get("currency") or "", gross=gross,
                                        billed=po["billed"])
    label = po.get("zoho_po_number") or po.get("reference")
    if errors:
        notes.append("; ".join(errors))
        return {"id": po["id"], "label": label, "status": "error", "message": "; ".join(errors)}
    draft["pr_id"] = po["id"]
    po_lines = po.get("lines") or []
    taxed = _num(read.get("tax_amount")) > 0
    if po_lines:
        for n, line in enumerate(draft["lines"]):
            src = po_lines[n] if len(po_lines) == len(draft["lines"]) else po_lines[0]
            line["account_id"] = src.get("account_id") or line["account_id"]
            if taxed and src.get("tax_id"):
                line["tax_id"] = src["tax_id"]
    done = {"First bill from this vendor": all(l["account_id"] for l in draft["lines"]),
            "The invoice shows tax": all(l["tax_id"] for l in draft["lines"]) or not taxed}
    notes[:] = [n for n in notes if not any(n.startswith(k) and ok for k, ok in done.items())]
    draft["business_purpose"] = f"{po.get('title') or ''} ({po.get('reference')})".strip()
    notes[:] = [n.replace("Accounts, fund type, purpose and", "Fund type and")
                 .replace("Write the business purpose and answer", "Answer") for n in notes]
    notes.insert(0, "Accounts and tax codes taken from the PO")
    ccy = po.get("currency") or currency
    if match["status"] == "matched":
        notes.insert(0, f"Raised against PO {label} ({po.get('reference')}): {ccy} {gross:,.2f} of "
                        f"{ccy} {match['remaining']:,.2f} left. "
                        "Finance Approval only, as the spend was approved on the PR. The entity's Finance Executive submits it")
    else:
        notes.insert(0, f"{match['message']}: this bill goes through the full approval route")
    return {"id": po["id"], "label": label, "reference": po.get("reference"), "status": match["status"],
            "remaining": match["remaining"], "currency": ccy, "message": match["message"]}
