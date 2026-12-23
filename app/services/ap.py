"""AP (vendor bills) — rules only, no DB or Zoho calls.

An AP request is one vendor invoice. The preparer enters it in APEX, it is
approved, and on final approval APEX creates it as an **Open Bill** in Zoho
Books (Dr the expense lines / Cr Accounts Payable — Zoho posts that itself).
Paying it (bulk bank file, vendor payment) is a later phase.

Approval follows the route chosen when the request is raised
(app/services/ap_route.py): Reviewer → 1st Approver → Finance Approval, or
Finance Approval only for a bill matched to its PO. Requests raised before
routes existed finish on the old amount-based flow below
(config.AP_FINAL_APPROVAL_LIMIT): the entity's reviewer, then the final
approver above the entity's limit.

Fail loud: anything that would put a wrong or duplicate bill in Zoho is
refused before it is saved.
"""
import hashlib
import re
from datetime import date, timedelta

from app.config import (AP_FINAL_APPROVAL_LIMIT, AP_FUND_TYPES, AP_WHT_TYPES, APPROVERS, ORGS,
                        REVIEWER_BY_ENTITY, get_entity_country, get_entity_currency)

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
PENDING_APPROVAL = "pending_approval"      # waiting for the 1st approver
PENDING_FINAL = "pending_final"            # waiting for finance approval (old flow: the final approver)
PENDING_STATUSES = {PENDING_REVIEW, PENDING_APPROVAL, PENDING_FINAL}
BILL_CREATED = "bill_created"
BILL_FAILED = "bill_failed"
REJECTED = "rejected"
CANCELLED = "cancelled"
DELETED = "deleted"                         # a dummy / trial request an admin removed (and its Zoho bill)
PAID = "paid"
ADVANCE_APPROVED = "advance_approved"       # an approved advance: no Zoho bill, waiting to be paid
OPEN_STATUSES = {PENDING_REVIEW, PENDING_APPROVAL, PENDING_FINAL, BILL_FAILED, BILL_CREATED, PAID, ADVANCE_APPROVED}
PAYABLE_STATUSES = {BILL_CREATED, ADVANCE_APPROVED}

# Request kinds
KIND_BILL = "bill"
KIND_ADVANCE = "advance"    # money paid to a vendor before its invoice (a Zoho vendor payment with no bill)
KIND_CLAIM = "claim"        # a staff claim: business spend an employee paid, against an approved PR,
                            # booked as a Zoho bill to the employee's contact and repaid by bank transfer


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


def wht_types(entity: str) -> list:
    return AP_WHT_TYPES.get(get_entity_country(entity), [])


def wht_account(wht: dict, accounts: list) -> dict | None:
    """The first of the WHT type's account names that exists in Zoho."""
    by_name = {a["name"].strip().lower(): a for a in accounts}
    return next((by_name[n.lower()] for n in wht["accounts"] if n.lower() in by_name), None)


def _parse_date(value, label: str, errors: list) -> date | None:
    try:
        return date.fromisoformat(str(value or "").strip())
    except ValueError:
        errors.append(f"{label} is missing or not a date")
        return None


def validate_request(form: dict, *, vendors: list, accounts: list, today: date,
                     document: dict | None, taxes: list = (), tags: list = ()) -> tuple[dict | None, list]:
    """form (strings, lines as a list of dicts) + the entity's live Zoho
    vendors, accounts, taxes [{id, name, rate}] and reporting tags
    [{tag_id, tag_name, options: [{id, name}]}] → (clean request fields, errors).

    Amounts: subtotal (lines) + input tax = gross (what the invoice shows);
    gross − withholding tax = total_amount, the amount due to the vendor
    (the Zoho bill total and what is paid). Approval limits use gross."""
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
    tax_by_id = {str(t["id"]): t for t in taxes}
    lines = []
    for i, ln in enumerate(form.get("lines") or [], 1):
        acct = by_id.get(str(ln.get("account_id") or ""))
        tax_id = str(ln.get("tax_id") or "")
        tax = tax_by_id.get(tax_id) if tax_id else None
        if tax_id and not tax:
            errors.append(f"Line {i}: that tax is not set up in the entity's Zoho")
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
            line = {"account_id": acct["id"], "account_name": acct["name"], "description": desc, "amount": amount}
            if tax:
                line.update(tax_id=str(tax["id"]), tax_name=tax["name"], tax_rate=float(tax["rate"]),
                            tax_amount=_r2(amount * float(tax["rate"]) / 100))
            lines.append(line)
    if not lines and not any(e.startswith("Line ") for e in errors):
        errors.append("Add at least one bill line")
    subtotal = _r2(sum(l["amount"] for l in lines))
    tax_total = _r2(sum(l.get("tax_amount", 0) for l in lines))
    gross = _r2(subtotal + tax_total)

    wht_code = str(form.get("wht_code") or "").strip()
    wht, wht_amount, wht_acct = None, 0.0, None
    if wht_code:
        wht = next((w for w in wht_types(entity) if w["code"] == wht_code), None)
        if not wht:
            errors.append("That withholding tax is not set up for this entity's country")
        else:
            wht_amount = _r2(subtotal * wht["rate"] / 100)
            wht_acct = wht_account(wht, accounts)
            if not wht_acct:
                errors.append(f"No withholding tax account in Zoho — expected one named {' or '.join(wht['accounts'])}")
    total = _r2(gross - wht_amount)

    chosen_tags = []
    tag_by_id = {str(t["tag_id"]): t for t in tags}
    for t in form.get("tags") or []:
        tid, oid = str(t.get("tag_id") or ""), str(t.get("option_id") or "")
        if not oid:
            continue
        tag = tag_by_id.get(tid)
        opt = next((o for o in (tag or {}).get("options", []) if str(o["id"]) == oid), None)
        if not opt:
            errors.append("A reporting tag choice is not in the entity's Zoho")
            continue
        chosen_tags.append({"tag_id": tid, "tag_name": tag["tag_name"], "option_id": oid, "option_name": opt["name"]})

    rate = None
    if vendor and currency != base_ccy:
        try:
            rate = float(str(form.get("exchange_rate") or "").replace(",", ""))
        except ValueError:
            rate = 0.0
        if not rate or rate <= 0:
            errors.append(f"The vendor bills in {currency}: enter the exchange rate to {base_ccy}")
    gross_base = _r2(gross * rate) if rate else gross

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
        "lines": lines, "subtotal": subtotal, "tax_total": tax_total, "gross_amount": gross,
        "wht_code": wht["code"] if wht else None, "wht_label": wht["label"] if wht else None,
        "wht_rate": wht["rate"] if wht else None, "wht_amount": wht_amount,
        "wht_account_id": wht_acct["id"] if wht_acct else None,
        "wht_account_name": wht_acct["name"] if wht_acct else None,
        "tags": chosen_tags, "total_amount": total, "total_base": gross_base,
        "needs_final": needs_final_approval(entity, gross_base),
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
                                       req.get("first_approver_name"), req.get("final_approver_name")) if n)
    tags = [{"tag_id": t["tag_id"], "tag_option_id": t["option_id"]} for t in req.get("tags") or []]
    payload = {
        "vendor_id": req["vendor_id"],
        "bill_number": req["invoice_number"],
        "reference_number": req["reference"],
        "date": str(req["invoice_date"])[:10],
        "due_date": str(req["due_date"])[:10],
        "line_items": [_bill_line(l, tags) for l in req["lines"]],
        "notes": (f"{req['reference']} – {AP_FUND_TYPES.get(req.get('fund_type'), req.get('fund_type'))} – "
                  f"{req.get('business_purpose', '')}\nApproved in APEX: {approvals}")[:1000],
    }
    if req.get("wht_amount"):
        payload["line_items"].append(_bill_line(
            {"account_id": req["wht_account_id"], "amount": -float(req["wht_amount"]),
             "description": f"{req.get('wht_label') or req.get('wht_code')} withheld on "
                            f"{float(req.get('subtotal') or 0):,.2f}"}, tags))
    if req.get("exchange_rate"):
        payload["exchange_rate"] = float(req["exchange_rate"])
    if req.get("zoho_po_id"):
        payload["purchaseorder_ids"] = [req["zoho_po_id"]]
        payload["notes"] = f"PO {req.get('pr_reference')} · {payload['notes']}"[:1000]
    return payload


def _bill_line(line: dict, tags: list) -> dict:
    item = {"account_id": line["account_id"], "description": line.get("description") or "",
            "rate": line["amount"], "quantity": 1}
    if line.get("tax_id"):
        item["tax_id"] = line["tax_id"]
    if tags:
        item["tags"] = tags
    return item


def payable_balance(req: dict) -> float:
    """What is still owed on the bill: Zoho's bill total (else ours) less
    what APEX has paid or applied."""
    total = req.get("zoho_bill_total")
    total = float(total) if total not in (None, "") else float(req.get("total_amount") or 0)
    return _r2(total - float(req.get("amount_paid") or 0))


# ─── Recurring bills ──────────────────────────────────────────────────────────
# A template made from an approved bill raises the same request every month
# (same vendor, lines, tax, tags and invoice file) with the invoice number
# <prefix>-YYYY-MM. Each one still goes through approval.

def _month_day(year: int, month: int, day: int) -> date:
    import calendar
    return date(year, month, min(day, calendar.monthrange(year, month)[1]))


def recurring_due(tpl: dict, today: date) -> str | None:
    """The period (YYYY-MM) a template should raise today, or None."""
    if not tpl.get("active"):
        return None
    period = f"{today.year:04d}-{today.month:02d}"
    if period < str(tpl.get("start_period") or "") or period <= str(tpl.get("last_period") or ""):
        return None
    bill_day = _month_day(today.year, today.month, int(tpl["day_of_month"]))
    if today < bill_day:
        return None
    if tpl.get("end_date") and bill_day > date.fromisoformat(str(tpl["end_date"])[:10]):
        return None
    return period


def recurring_form(src: dict, tpl: dict, period: str) -> dict:
    """The request form a template raises for a period, from its source bill."""
    year, month = int(period[:4]), int(period[5:7])
    inv = _month_day(year, month, int(tpl["day_of_month"]))
    days = (date.fromisoformat(str(src["due_date"])[:10]) - date.fromisoformat(str(src["invoice_date"])[:10])).days
    return {
        "entity": src["entity"], "vendor_id": src["vendor_id"],
        "invoice_number": f"{tpl['invoice_prefix']}-{period}",
        "invoice_date": inv.isoformat(), "due_date": (inv + timedelta(days=max(days, 0))).isoformat(),
        "fund_type": src["fund_type"], "business_purpose": src["business_purpose"],
        "contract_on_file": src["contract_on_file"], "vendor_registration": src["vendor_registration"],
        "exchange_rate": src.get("exchange_rate") or "",
        "lines": [{"account_id": l["account_id"], "description": l.get("description", ""),
                   "amount": l["amount"], "tax_id": l.get("tax_id", "")} for l in src.get("lines") or []],
        "wht_code": src.get("wht_code") or "",
        "tags": [{"tag_id": t["tag_id"], "option_id": t["option_id"]} for t in src.get("tags") or []],
    }


def check_recurring(form: dict, today: date) -> tuple[dict | None, list]:
    """Clean the "Repeat monthly" form."""
    errors = []
    try:
        day = int(form.get("day_of_month") or 0)
        assert 1 <= day <= 31
    except (ValueError, AssertionError):
        day = 0
        errors.append("Day of month must be 1 to 31")
    prefix = " ".join(str(form.get("invoice_prefix") or "").split())
    if not invoice_key(prefix) or len(prefix) > 40:
        errors.append("Give an invoice number prefix (up to 40 characters)")
    end = None
    if form.get("end_date"):
        try:
            end = date.fromisoformat(str(form["end_date"]))
            if end < today:
                errors.append("End date can't be in the past")
        except ValueError:
            errors.append("End date is not a date")
    if errors:
        return None, errors
    nxt = today.month % 12 + 1
    start = f"{today.year + (today.month == 12):04d}-{nxt:02d}"     # from next month: this month's bill exists
    return {"day_of_month": day, "invoice_prefix": prefix, "end_date": end.isoformat() if end else None,
            "start_period": start}, []


# ─── Advances and part payments ───────────────────────────────────────────────

def validate_advance(form: dict, *, vendors: list, today: date, document: dict | None) -> tuple[dict | None, list]:
    """An advance payment request: vendor, amount, the quotation / PO it is
    for, the date it is needed by. Approved like a bill (same limits), then
    paid as a Zoho vendor payment with no bill; the unused amount is applied
    to the vendor's bill later (Apply credits on the bill)."""
    errors = []
    entity = str(form.get("entity") or "").strip().upper()
    org = ORGS.get(entity)
    if not org:
        errors.append("Choose an entity")
    base_ccy = get_entity_currency(entity) if org else ""
    vendor = next((v for v in vendors if v["id"] == str(form.get("vendor_id") or "")), None)
    if not vendor:
        errors.append("Choose a vendor from the entity's Zoho vendor list")
    currency = (vendor or {}).get("currency") or base_ccy
    ref = " ".join(str(form.get("invoice_number") or "").split())
    if not invoice_key(ref):
        errors.append("Quotation / PO number is required")
    needed = _parse_date(form.get("due_date"), "Needed-by date", errors)
    try:
        amount = _r2(str(form.get("amount") or "").replace(",", ""))
    except ValueError:
        amount = 0.0
    if amount <= 0:
        errors.append("Advance amount must be more than zero")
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
    rate = None
    if vendor and currency != base_ccy:
        try:
            rate = float(str(form.get("exchange_rate") or "").replace(",", ""))
        except ValueError:
            rate = 0.0
        if not rate or rate <= 0:
            errors.append(f"The vendor is paid in {currency}: enter the exchange rate to {base_ccy}")
    if not document or not document.get("data"):
        errors.append("Attach the quotation, PO or proforma invoice (PDF, JPG or PNG)")
    elif document.get("mime") not in DOC_TYPES:
        errors.append("The document must be a PDF, JPG or PNG")
    elif len(document["data"]) > MAX_DOC_BYTES:
        errors.append("The document is larger than 10 MB")
    if errors:
        return None, errors
    base = _r2(amount * rate) if rate else amount
    return {
        "kind": KIND_ADVANCE, "entity": entity, "entity_name": org["name"], "zoho_org_id": org["id"],
        "vendor_id": vendor["id"], "vendor_name": vendor["name"], "currency": currency, "exchange_rate": rate,
        "invoice_number": ref, "invoice_number_key": invoice_key(ref),
        "invoice_date": today.isoformat(), "due_date": needed.isoformat(),
        "fund_type": fund_type, "business_purpose": purpose, "contract_on_file": contract,
        "vendor_registration": registration,
        "lines": [{"account_id": "", "account_name": "Vendor advance", "description": f"Advance against {ref}",
                   "amount": amount}],
        "subtotal": amount, "tax_total": 0.0, "gross_amount": amount, "wht_amount": 0.0, "tags": [],
        "total_amount": amount, "total_base": base, "needs_final": needs_final_approval(entity, base),
    }, []


def pay_amount(req: dict) -> float:
    """What a batch pays on this bill: the scheduled part, else the balance."""
    s = req.get("scheduled_amount")
    return _r2(s) if s not in (None, "") else payable_balance(req)


def check_part_amount(req: dict, value) -> tuple[float | None, str]:
    """Clean a part-payment amount for a bill → (amount, error)."""
    bal = payable_balance(req)
    try:
        amt = _r2(str(value).replace(",", ""))
    except ValueError:
        return None, f"{req['reference']}: amount is not a number"
    if amt <= 0:
        return None, f"{req['reference']}: amount must be more than zero"
    if amt > bal:
        return None, f"{req['reference']}: amount is more than the balance {req['currency']} {bal:,.2f}"
    return amt, ""


def settle(req: dict, amount: float) -> dict:
    """The bill's update after ``amount`` is paid or applied to it."""
    paid = _r2(float(req.get("amount_paid") or 0) + amount)
    total = payable_balance({**req, "amount_paid": 0})
    upd = {"amount_paid": paid, "scheduled_amount": None}
    if total - paid <= 0.005:
        upd["status"] = PAID
    return upd


def check_credit_application(req: dict, picks: list, available: dict) -> tuple[list, list]:
    """Clean credits to apply to a bill. ``picks`` = [{id, kind, amount}],
    ``available`` = {(kind, id): open amount} from Zoho. → (clean, errors)."""
    errors, clean = [], []
    if req.get("kind") == KIND_ADVANCE or req.get("status") != BILL_CREATED or not req.get("zoho_bill_id"):
        return [], ["Credits can only be applied to an Open Bill in Zoho"]
    if req.get("payment_batch_id"):
        return [], [f"Take the bill out of payment batch {req.get('payment_batch_ref') or ''} first".strip()]
    for p in picks:
        key = (str(p.get("kind")), str(p.get("id")))
        try:
            amt = _r2(str(p.get("amount") or 0).replace(",", ""))
        except ValueError:
            amt = 0.0
        if amt <= 0:
            continue
        if key not in available:
            errors.append("A credit or advance is no longer open in Zoho — reload")
        elif amt > available[key] + 0.005:
            errors.append(f"Only {available[key]:,.2f} is left on that {'credit note' if key[0] == 'credit' else 'advance'}")
        else:
            clean.append({"kind": key[0], "id": key[1], "amount": amt})
    total = _r2(sum(c["amount"] for c in clean))
    if not clean and not errors:
        errors.append("Enter an amount to apply")
    if total > payable_balance(req) + 0.005:
        errors.append(f"That is more than the bill's balance {req['currency']} {payable_balance(req):,.2f}")
    return clean, errors


MIN_CLAIM_PURPOSE_CHARS = 10


def validate_claim(form: dict, *, vendors: list, accounts: list, today: date,
                   receipts: list) -> tuple[dict | None, list]:
    """A staff claim → (clean request fields, errors). form: entity, vendor_id
    (the employee's Zoho contact, who is repaid), business_purpose, fund_type,
    exchange_rate, lines [{date, merchant, description, account_id, amount}];
    receipts: [{data, name, mime}], merged into one PDF later. Booked like a
    bill: one line per receipt, dated the day of the claim."""
    errors, lines = [], []
    for i, ln in enumerate(form.get("lines") or [], 1):
        merchant = " ".join(str(ln.get("merchant") or "").split())
        desc = " ".join(str(ln.get("description") or "").split())
        raw_amt, acct, raw_date = str(ln.get("amount") or "").strip(), str(ln.get("account_id") or ""), str(ln.get("date") or "")
        if not (merchant or desc or raw_amt or acct or raw_date):
            continue                                   # empty row left in the form
        d = _parse_date(raw_date, f"Line {i}: receipt date", errors)
        if d and d > today:
            errors.append(f"Line {i}: the receipt date can't be in the future")
        if not merchant:
            errors.append(f"Line {i}: who was paid (the shop, airline, hotel…)")
        lines.append({"account_id": acct, "amount": raw_amt, "receipt_date": d.isoformat() if d else "",
                      "merchant": merchant, "what": desc,
                      "description": " · ".join(x for x in ((d.strftime("%d %b %Y") if d else ""), merchant, desc) if x)})
    if not lines and not errors:
        errors.append("Add at least one receipt line")
    if not receipts:
        errors.append("Attach the receipts (PDF, JPG or PNG)")
    for r in receipts:
        if r.get("mime") not in DOC_TYPES:
            errors.append(f"{r.get('name')}: receipts must be PDF, JPG or PNG")
        elif len(r.get("data") or b"") > MAX_DOC_BYTES:
            errors.append(f"{r.get('name')} is larger than 10 MB")
    purpose = " ".join(str(form.get("business_purpose") or "").split())
    if len(purpose) < MIN_CLAIM_PURPOSE_CHARS:
        errors.append("Say what the spend was for")
    key = hashlib.sha256(b"".join(r.get("data") or b"" for r in receipts)).hexdigest()[:6].upper()
    renames = {"Choose a vendor from the entity's Zoho vendor list":
               "Choose who is repaid: the employee's contact in the entity's Zoho (finance adds it once, "
               "with their bank details)",
               "Add at least one bill line": "Add at least one receipt line"}
    clean, more = validate_request(
        {"entity": form.get("entity"), "vendor_id": form.get("vendor_id"),
         "invoice_number": f"CLAIM-{today:%Y%m%d}-{key}", "invoice_date": today.isoformat(),
         "due_date": today.isoformat(), "fund_type": form.get("fund_type"),
         "business_purpose": "x" * MIN_PURPOSE_CHARS,          # checked above, with the claim's own minimum
         "contract_on_file": "na", "vendor_registration": "not_required", "exchange_rate": form.get("exchange_rate"),
         "lines": lines},
        vendors=vendors, accounts=accounts, today=today,
        document={"data": b"receipts", "mime": "application/pdf"})    # the receipts are checked above
    errors += [renames.get(m, m) for m in more if renames.get(m, m) not in errors]
    if errors:
        return None, errors
    by_desc = {l["description"]: l for l in lines}
    for l in clean["lines"]:
        src = by_desc.get(l["description"]) or {}
        l.update(receipt_date=src.get("receipt_date"), merchant=src.get("merchant"), what=src.get("what"))
    clean.update(kind=KIND_CLAIM, business_purpose=purpose, contract_on_file="na",
                 vendor_registration="not_required")
    return clean, []
