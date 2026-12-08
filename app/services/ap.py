"""AP (vendor bills) — rules only, no DB or Zoho calls.

An AP request is one vendor invoice. The preparer enters it in APEX, it is
approved, and on final approval APEX creates it as an **Open Bill** in Zoho
Books (Dr the expense lines / Cr Accounts Payable — Zoho posts that itself).
Paying it (bulk bank file, vendor payment) is a later phase.

Approval is amount-based (config.AP_FINAL_APPROVAL_LIMIT):
  * the entity's reviewer approves every request;
  * the final approver is needed only when the bill, in the entity's base
    currency, is above the entity's limit;
  * no limit set, or no reviewer for the entity → the final approver always.

Fail loud: anything that would put a wrong or duplicate bill in Zoho is
refused before it is saved.
"""
import re
from datetime import date

from app.config import (AP_FINAL_APPROVAL_LIMIT, AP_FUND_TYPES, APPROVERS, ORGS,
                        REVIEWER_BY_ENTITY, get_entity_currency)

# Zoho account types a bill line may debit: expenses, cost of sales, fixed
# assets and prepayments / deposits.
BILL_ACCOUNT_TYPES = frozenset({"expense", "cost_of_goods_sold", "other_expense",
                                "fixed_asset", "other_current_asset"})
DOC_TYPES = {"application/pdf": ".pdf", "image/jpeg": ".jpg", "image/png": ".png"}
MAX_DOC_BYTES = 10 * 1024 * 1024
MIN_PURPOSE_CHARS = 30
CONTRACT_CHOICES = {"yes", "no", "na"}
REGISTRATION_CHOICES = {"yes", "no", "not_required"}

# Statuses
PENDING_REVIEW = "pending_review"
PENDING_FINAL = "pending_final"
BILL_CREATED = "bill_created"
BILL_FAILED = "bill_failed"
REJECTED = "rejected"
CANCELLED = "cancelled"
PAID = "paid"
OPEN_STATUSES = {PENDING_REVIEW, PENDING_FINAL, BILL_FAILED, BILL_CREATED, PAID}


def _r2(x) -> float:
    return round(float(x or 0) + 0.0, 2)


def invoice_key(invoice_number: str) -> str:
    """'INV-001 ' and 'inv001' are the same invoice for the duplicate check."""
    return re.sub(r"[^a-z0-9]", "", (invoice_number or "").lower())


def reviewer_for(entity: str) -> dict | None:
    entity = (entity or "").upper()
    return REVIEWER_BY_ENTITY[entity] if entity in REVIEWER_BY_ENTITY else APPROVERS["reviewer"]


def needs_final_approval(entity: str, total_base: float) -> bool:
    entity = (entity or "").upper()
    if reviewer_for(entity) is None:
        return True
    limit = AP_FINAL_APPROVAL_LIMIT.get(entity)
    return limit is None or _r2(total_base) > float(limit)


def first_approver(entity: str) -> tuple[str, dict]:
    """(role, {name, email}) of whoever approves first."""
    rv = reviewer_for(entity)
    return ("reviewer", rv) if rv else ("final", APPROVERS["final"])


def _parse_date(value, label: str, errors: list) -> date | None:
    try:
        return date.fromisoformat(str(value or "").strip())
    except ValueError:
        errors.append(f"{label} is missing or not a date")
        return None


def validate_request(form: dict, *, vendors: list, accounts: list, today: date,
                     document: dict | None) -> tuple[dict | None, list]:
    """form (strings, lines as a list of dicts) + the entity's live Zoho
    vendors and accounts → (clean request fields, errors)."""
    errors: list = []
    entity = str(form.get("entity") or "").strip().upper()
    org = ORGS.get(entity)
    if not org:
        errors.append("Choose an entity")
    base_ccy = get_entity_currency(entity) if org else ""

    vendor = next((v for v in vendors if v["id"] == str(form.get("vendor_id") or "")), None)
    if not vendor:
        errors.append("Choose a vendor from the entity's Zoho vendor list")
    currency = (vendor or {}).get("currency") or base_ccy

    invoice_number = " ".join(str(form.get("invoice_number") or "").split())
    if not invoice_key(invoice_number):
        errors.append("Vendor invoice number is required")

    inv_date = _parse_date(form.get("invoice_date"), "Invoice date", errors)
    due = _parse_date(form.get("due_date"), "Due date", errors)
    if inv_date and inv_date > today:
        errors.append("Invoice date can't be in the future")
    if inv_date and due and due < inv_date:
        errors.append("Due date can't be before the invoice date")

    fund_type = str(form.get("fund_type") or "").strip().lower()
    if fund_type not in AP_FUND_TYPES:
        errors.append("Choose a fund type")

    purpose = " ".join(str(form.get("business_purpose") or "").split())
    if len(purpose) < MIN_PURPOSE_CHARS:
        errors.append(f"Business purpose must be at least {MIN_PURPOSE_CHARS} characters")

    contract = str(form.get("contract_on_file") or "").strip().lower()
    if contract not in CONTRACT_CHOICES:
        errors.append("Say whether a vendor contract is on file (Yes / No / N/A)")
    registration = str(form.get("vendor_registration") or "").strip().lower()
    if registration not in REGISTRATION_CHOICES:
        errors.append("Say whether the vendor registration form is on file (Yes / No / Not required)")

    by_id = {a["id"]: a for a in accounts if a.get("type") in BILL_ACCOUNT_TYPES}
    lines = []
    for i, ln in enumerate(form.get("lines") or [], 1):
        acct = by_id.get(str(ln.get("account_id") or ""))
        desc = " ".join(str(ln.get("description") or "").split())
        try:
            amount = _r2(str(ln.get("amount") or "").replace(",", ""))
        except ValueError:
            amount = 0.0
        if not acct and not desc and not amount:
            continue                                   # empty row left in the form
        if not acct:
            errors.append(f"Line {i}: choose an expense account")
        if amount <= 0:
            errors.append(f"Line {i}: amount must be more than zero")
        if acct and amount > 0:
            lines.append({"account_id": acct["id"], "account_name": acct["name"],
                          "description": desc, "amount": amount})
    if not lines and not any(e.startswith("Line ") for e in errors):
        errors.append("Add at least one bill line")
    total = _r2(sum(l["amount"] for l in lines))

    rate = None
    if vendor and currency != base_ccy:
        try:
            rate = float(str(form.get("exchange_rate") or "").replace(",", ""))
        except ValueError:
            rate = 0.0
        if not rate or rate <= 0:
            errors.append(f"The vendor bills in {currency}: enter the exchange rate to {base_ccy}")
    total_base = _r2(total * rate) if rate else total

    if not document or not document.get("data"):
        errors.append("Attach the vendor invoice (PDF, JPG or PNG)")
    else:
        if document.get("mime") not in DOC_TYPES:
            errors.append("The invoice must be a PDF, JPG or PNG")
        if len(document["data"]) > MAX_DOC_BYTES:
            errors.append("The invoice file is larger than 10 MB")

    if errors:
        return None, errors
    return {
        "entity": entity, "entity_name": org["name"], "zoho_org_id": org["id"],
        "vendor_id": vendor["id"], "vendor_name": vendor["name"], "currency": currency,
        "exchange_rate": rate, "invoice_number": invoice_number,
        "invoice_number_key": invoice_key(invoice_number),
        "invoice_date": inv_date.isoformat(), "due_date": due.isoformat(),
        "fund_type": fund_type, "business_purpose": purpose,
        "contract_on_file": contract, "vendor_registration": registration,
        "lines": lines, "total_amount": total, "total_base": total_base,
        "needs_final": needs_final_approval(entity, total_base),
    }, []


def duplicate_of(existing: list, entity: str, vendor_id: str, key: str) -> dict | None:
    """An earlier, still-live request for the same vendor invoice, if any."""
    return next((r for r in existing
                 if r.get("entity") == entity and r.get("vendor_id") == vendor_id
                 and r.get("invoice_number_key") == key and r.get("status") in OPEN_STATUSES), None)


def next_reference(existing_refs, entity: str, year: int) -> str:
    """AP-<ENTITY>-<YEAR>-<NNNN>, one sequence per entity and year."""
    prefix = f"AP-{entity}-{year}-"
    seqs = [int(r[len(prefix):]) for r in existing_refs
            if str(r).startswith(prefix) and str(r)[len(prefix):].isdigit()]
    return f"{prefix}{max(seqs, default=0) + 1:04d}"


def bill_payload(req: dict) -> dict:
    """The Zoho Bill for an approved request: Open, the vendor's invoice
    number as Bill#, the AP reference as Ref#."""
    approvals = " → ".join(n for n in (req.get("prepared_by_name"), req.get("reviewer_name"),
                                       req.get("final_approver_name")) if n)
    payload = {
        "vendor_id": req["vendor_id"],
        "bill_number": req["invoice_number"],
        "reference_number": req["reference"],
        "date": str(req["invoice_date"])[:10],
        "due_date": str(req["due_date"])[:10],
        "line_items": [{"account_id": l["account_id"], "description": l.get("description") or "",
                        "rate": l["amount"], "quantity": 1} for l in req["lines"]],
        "notes": (f"{req['reference']} – {AP_FUND_TYPES.get(req.get('fund_type'), req.get('fund_type'))} – "
                  f"{req.get('business_purpose', '')}\nApproved in APEX: {approvals}")[:1000],
    }
    if req.get("exchange_rate"):
        payload["exchange_rate"] = float(req["exchange_rate"])
    return payload
