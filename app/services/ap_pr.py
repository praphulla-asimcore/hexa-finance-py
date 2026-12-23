"""Purchase requests (PR → PO → bill) — rules only, no DB or Zoho calls.

A PR asks for approval to spend *before* buying. The requester picks the
Reviewer and the 1st Approver, then finance approves (app/services/ap_route.py),
and on approval APEX creates the Purchase Order in the entity's Zoho Books. If no vendor was chosen on the PR, finance picks one and
issues the PO afterwards.

The vendor's invoice is then raised as a bill *against the PO*: APEX checks it
against what is left on the PO (AP_PO_TOLERANCE_PCT). Finance raises it; a
matched bill needs Finance Approval only, because the spend was already
approved; a bill over the PO goes through the full route with the overrun
shown. Bills above AP_PR_REQUIRED_ABOVE must be raised against a PO.
"""
import re
from datetime import date

from app.config import (AP_FUND_TYPES, AP_PO_MATCHED_REVIEWER_ONLY, AP_PO_TOLERANCE_PCT, AP_PR_DEPARTMENTS,
                        AP_PR_QUOTE_BANDS, AP_PR_REQUIRED_ABOVE, AP_PR_SEQ_START, ORGS, get_entity_currency)
from app.services import ap as bills
from app.services.ap import BILL_ACCOUNT_TYPES, DOC_TYPES, MAX_DOC_BYTES, MIN_PURPOSE_CHARS, _r2

MAX_QUOTES = 5
MIN_TITLE_CHARS = 5

# Statuses
PENDING_REVIEW = bills.PENDING_REVIEW
PENDING_APPROVAL = bills.PENDING_APPROVAL
PENDING_FINAL = bills.PENDING_FINAL
APPROVED = "approved"          # approved, PO not issued yet (no vendor chosen, or waiting for finance)
PO_FAILED = "po_failed"        # approved, but Zoho refused the PO — retry
PO_ISSUED = "po_issued"        # open PO in Zoho: bills can be raised against it
CLOSED = "closed"              # fully billed, or closed by finance
REJECTED = bills.REJECTED
CANCELLED = bills.CANCELLED
DELETED = bills.DELETED
PENDING = bills.PENDING_STATUSES

PAY_PO, PAY_CLAIM = "po", "claim"     # how the PR is paid: vendor invoice against a PO, or staff claims


def is_claim_pr(pr: dict) -> bool:
    """A PR paid by the employee and repaid by staff claims: no PO is issued."""
    return (pr.get("payment_mode") or PAY_PO) == PAY_CLAIM


def status_label(pr: dict) -> tuple:
    if is_claim_pr(pr):
        if pr.get("status") == APPROVED:
            return ("Approved — for staff claims", "info")
        if pr.get("status") == CLOSED:
            return ("Closed", "neutral")
    return STATUS_LABELS.get(pr.get("status"), (pr.get("status"), "neutral"))


STATUS_LABELS = {
    PENDING_REVIEW: ("Pending reviewer", "warning"),
    PENDING_APPROVAL: ("Pending 1st approver", "warning"),
    PENDING_FINAL: ("Pending finance approval", "warning"),
    APPROVED: ("Approved — PO to issue", "info"),
    PO_FAILED: ("Approved — Zoho PO failed", "danger"),
    PO_ISSUED: ("PO issued", "success"),
    CLOSED: ("Closed", "neutral"),
    REJECTED: ("Rejected", "danger"),
    CANCELLED: ("Cancelled", "neutral"),
    DELETED: ("Deleted", "neutral"),
}

# Bills that count against a PO: everything raised and not rejected / cancelled.
BILLED_STATUSES = bills.OPEN_STATUSES


_TRACKING_RE = re.compile(r"^[A-Z]+-\d{4}-\d{4}-(\d{3,})$")


def next_reference(existing_refs, entity: str, submitted: date, start: int | None = None) -> str:
    """The PR tracking number: <ENTITY>-<YYYY>-<MMDD>-<NNN>, e.g. HSSB-2026-1203-079.
    NNN is one running number across all entities and years, continuing the
    Google Sheet tracker (AP_PR_SEQ_START). Older APEX references
    (PR-HSSB-2026-0001) don't count."""
    seqs = [int(m.group(1)) for m in (_TRACKING_RE.match(str(r)) for r in existing_refs) if m]
    seq = max(seqs + [AP_PR_SEQ_START if start is None else start]) + 1
    return f"{entity}-{submitted:%Y}-{submitted:%m%d}-{seq:03d}"


def quotes_required(total_base: float, bands=None) -> int:
    """Quotations the policy asks for at this amount (0 = none)."""
    bands = AP_PR_QUOTE_BANDS if bands is None else bands
    return max((int(n) for above, n in bands if _r2(total_base) > float(above)), default=0)


def pr_required(entity: str, total_base: float, limits=None) -> bool:
    """Must a bill of this size be raised against a PO?"""
    limits = AP_PR_REQUIRED_ABOVE if limits is None else limits
    limit = limits.get((entity or "").upper())
    return limit is not None and _r2(total_base) > float(limit)


def _num(value) -> float:
    try:
        return float(str(value or "").replace(",", "").strip() or 0)
    except ValueError:
        return float("nan")


def validate_pr(form: dict, *, vendors: list, accounts: list, today: date, documents: list,
                taxes: list = (), tags: list = (), bands=None) -> tuple[dict | None, list]:
    """form (strings; lines [{account_id, description, quantity, rate, tax_id}],
    tags [{tag_id, option_id}]) + the entity's live Zoho lists → (clean PR, errors).

    The vendor is optional (finance can choose it when issuing the PO); without
    one the requester picks the currency. payment_mode 'claim': the employee
    pays the vendors and claims it back, so there is no vendor and no PO, and
    no quotations are required. Amounts: quantity × rate per line,
    plus input tax = total (what approval limits use, in base currency)."""
    errors: list = []
    entity = str(form.get("entity") or "").strip().upper()
    org = ORGS.get(entity)
    if not org:
        errors.append("Choose an entity")
    base_ccy = get_entity_currency(entity) if org else ""

    title = " ".join(str(form.get("title") or "").split())
    if len(title) < MIN_TITLE_CHARS:
        errors.append("Say in a few words what you want to buy")

    mode = str(form.get("payment_mode") or PAY_PO).strip().lower()
    if mode not in (PAY_PO, PAY_CLAIM):
        errors.append("Choose how the purchase will be paid")
        mode = PAY_PO
    vendor_id = "" if mode == PAY_CLAIM else str(form.get("vendor_id") or "").strip()
    vendor = next((v for v in vendors if v["id"] == vendor_id), None) if vendor_id else None
    if vendor_id and not vendor:
        errors.append("That vendor is not in the entity's Zoho vendor list")
    if vendor:
        currency = vendor.get("currency") or base_ccy
    else:
        currency = str(form.get("currency") or base_ccy).strip().upper()
        if not re.fullmatch(r"[A-Z]{3}", currency or ""):
            errors.append("Choose the currency of the purchase")

    needed = None
    try:
        needed = date.fromisoformat(str(form.get("needed_by") or "").strip())
        if needed < today:
            errors.append("Needed-by date can't be in the past")
    except ValueError:
        errors.append("Needed-by date is missing or not a date")

    fund_type = str(form.get("fund_type") or "").strip().lower()
    if fund_type not in AP_FUND_TYPES:
        errors.append("Choose a fund type")
    department = next((d for d in AP_PR_DEPARTMENTS
                       if d.lower() == " ".join(str(form.get("department") or "").split()).lower()), "")
    if not department:
        errors.append("Choose your department")
    purpose = " ".join(str(form.get("business_purpose") or "").split())
    if len(purpose) < MIN_PURPOSE_CHARS:
        errors.append(f"Business justification must be at least {MIN_PURPOSE_CHARS} characters")

    by_id = {a["id"]: a for a in accounts if a.get("type") in BILL_ACCOUNT_TYPES}
    tax_by_id = {str(t["id"]): t for t in taxes}
    lines = []
    for i, ln in enumerate(form.get("lines") or [], 1):
        acct = by_id.get(str(ln.get("account_id") or ""))
        desc = " ".join(str(ln.get("description") or "").split())
        qty, rate = _num(ln.get("quantity") or 1), _num(ln.get("rate"))
        tax_id = str(ln.get("tax_id") or "")
        tax = tax_by_id.get(tax_id) if tax_id else None
        if not acct and not desc and not rate:
            continue                                   # empty row left in the form
        if not acct:
            errors.append(f"Line {i}: choose an expense account")
        if not desc:
            errors.append(f"Line {i}: describe the item")
        if not (qty > 0):
            errors.append(f"Line {i}: quantity must be more than zero")
        if not (rate > 0):
            errors.append(f"Line {i}: unit price must be more than zero")
        if tax_id and not tax:
            errors.append(f"Line {i}: that tax is not set up in the entity's Zoho")
        if acct and desc and qty > 0 and rate > 0 and (tax or not tax_id):
            amount = _r2(qty * rate)
            line = {"account_id": acct["id"], "account_name": acct["name"], "description": desc,
                    "quantity": round(qty, 4), "rate": round(rate, 4), "amount": amount}
            if tax:
                line.update(tax_id=str(tax["id"]), tax_name=tax["name"], tax_rate=float(tax["rate"]),
                            tax_amount=_r2(amount * float(tax["rate"]) / 100))
            lines.append(line)
    if not lines and not any(e.startswith("Line ") for e in errors):
        errors.append("Add at least one item")
    subtotal = _r2(sum(l["amount"] for l in lines))
    tax_total = _r2(sum(l.get("tax_amount", 0) for l in lines))
    total = _r2(subtotal + tax_total)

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
    if org and currency and currency != base_ccy:
        rate = _num(form.get("exchange_rate"))
        if not (rate > 0):
            errors.append(f"The purchase is in {currency}: enter the exchange rate to {base_ccy}")
            rate = None
    total_base = _r2(total * rate) if rate else total

    docs = [d for d in documents if d and d.get("data")]
    if len(docs) > MAX_QUOTES:
        errors.append(f"Attach at most {MAX_QUOTES} files")
    for d in docs:
        if d.get("mime") not in DOC_TYPES:
            errors.append(f"{d.get('name') or 'A file'}: must be a PDF, JPG or PNG")
        elif len(d["data"]) > MAX_DOC_BYTES:
            errors.append(f"{d.get('name') or 'A file'}: larger than 10 MB")
    need = 0 if mode == PAY_CLAIM else quotes_required(total_base, bands)
    reason = " ".join(str(form.get("single_source_reason") or "").split())
    if len(docs) < need and len(reason) < MIN_PURPOSE_CHARS:
        errors.append(f"This amount needs {need} quotation{'s' if need > 1 else ''}: attach them, or explain in at "
                      f"least {MIN_PURPOSE_CHARS} characters why there are fewer (e.g. sole supplier)")

    if errors:
        return None, errors
    return {
        "entity": entity, "entity_name": org["name"], "zoho_org_id": org["id"],
        "title": title, "business_purpose": purpose, "fund_type": fund_type, "department": department,
        "needed_by": needed.isoformat(), "currency": currency, "payment_mode": mode, "exchange_rate": rate,
        "vendor_id": vendor["id"] if vendor else None, "vendor_name": vendor["name"] if vendor else None,
        "lines": lines, "tags": chosen_tags, "subtotal": subtotal, "tax_total": tax_total,
        "total_amount": total, "total_base": total_base,
        "quotes_required": need, "single_source_reason": reason or None,
        "needs_final": bills.needs_final_approval(entity, total_base),
    }, []


def po_payload(pr: dict, vendor_id: str, today: date) -> dict:
    """The Zoho Purchase Order for an approved PR: the PR reference as Ref#."""
    approvals = " → ".join(n for n in (pr.get("prepared_by_name"), pr.get("reviewer_name"),
                                       pr.get("first_approver_name"), pr.get("final_approver_name")) if n)
    tags = [{"tag_id": t["tag_id"], "tag_option_id": t["option_id"]} for t in pr.get("tags") or []]
    items = []
    for l in pr["lines"]:
        item = {"account_id": l["account_id"], "description": l.get("description") or "",
                "quantity": float(l.get("quantity") or 1), "rate": float(l.get("rate") or l["amount"])}
        if l.get("tax_id"):
            item["tax_id"] = l["tax_id"]
        if tags:
            item["tags"] = tags
        items.append(item)
    needed = str(pr.get("needed_by") or "")[:10]
    payload = {
        "vendor_id": vendor_id,
        "reference_number": pr["reference"],
        "date": today.isoformat(),
        "line_items": items,
        "notes": (f"{pr['reference']} – {pr['title']}"
                  + (f" ({pr['department']})" if pr.get("department") else "")
                  + f"\n{pr.get('business_purpose', '')}\n"
                  f"Approved in APEX: {approvals}")[:1000],
    }
    if needed and needed >= today.isoformat():
        payload["delivery_date"] = needed
    if pr.get("exchange_rate"):
        payload["exchange_rate"] = float(pr["exchange_rate"])
    return payload


def billed_against(pr_id: str, requests: list) -> float:
    """What has been billed (or advanced) against the PO, in the PR's currency:
    invoice totals before withholding tax, of bills not rejected / cancelled."""
    return _r2(sum(float(r.get("gross_amount") or r.get("total_amount") or 0) for r in requests
                   if str(r.get("pr_id")) == str(pr_id) and r.get("status") in BILLED_STATUSES))


def remaining(pr: dict, billed: float) -> float:
    return _r2(float(pr.get("total_amount") or 0) - billed)


def match_bill(pr: dict, *, entity: str, vendor_id: str, currency: str, gross: float, billed: float,
               tolerance_pct: float | None = None) -> tuple[dict | None, list]:
    """Check a bill (or advance) against its PO → (match, errors).
    match = {status: matched | over, remaining, overBy, message}."""
    tol = AP_PO_TOLERANCE_PCT if tolerance_pct is None else tolerance_pct
    errors = []
    if pr.get("status") != PO_ISSUED:
        errors.append(f"{pr.get('reference')} has no open PO to bill against")
    if pr.get("entity") != entity:
        errors.append(f"{pr.get('reference')} is for {pr.get('entity')}, not {entity}")
    if pr.get("vendor_id") and pr.get("vendor_id") != vendor_id:
        errors.append(f"{pr.get('reference')}'s PO is for {pr.get('vendor_name')}: choose that vendor")
    if pr.get("currency") and currency and pr["currency"] != currency:
        errors.append(f"{pr.get('reference')} is in {pr['currency']}, the bill in {currency}")
    if errors:
        return None, errors
    left = remaining(pr, billed)
    allowance = _r2(float(pr.get("total_amount") or 0) * tol / 100)
    over = _r2(gross - left)
    ccy = pr.get("currency") or currency
    po = pr.get("zoho_po_number") or pr.get("reference")
    if over <= allowance:
        msg = (f"Within PO {po}: {ccy} {gross:,.2f} of {ccy} {left:,.2f} left"
               + (f" (over by {ccy} {over:,.2f}, inside the {tol:g}% tolerance)" if over > 0 else ""))
        return {"status": "matched", "remaining": left, "overBy": max(over, 0.0), "message": msg}, []
    return {"status": "over", "remaining": left, "overBy": over,
            "message": f"Exceeds PO {po} by {ccy} {over:,.2f}: {ccy} {gross:,.2f} against {ccy} {left:,.2f} left "
                       f"(tolerance {tol:g}%)"}, []


CLAIMABLE = (APPROVED, PO_ISSUED, PO_FAILED)     # an approved PR, with or without a PO


def match_claim(pr: dict, *, entity: str, currency: str, gross: float, billed: float,
                tolerance_pct: float | None = None) -> tuple[dict | None, list]:
    """Check a staff claim against its PR → (match, errors), like a bill
    against a PO: the PR's vendor and PO don't apply (the employee paid
    several vendors), but the claim counts against what is left on the PR."""
    if pr.get("status") not in CLAIMABLE:
        return None, [f"{pr.get('reference')} is not an approved purchase request with budget left"]
    match, errors = match_bill({**pr, "status": PO_ISSUED, "vendor_id": None, "zoho_po_number": None},
                               entity=entity, vendor_id="", currency=currency, gross=gross, billed=billed,
                               tolerance_pct=tolerance_pct)
    if match:
        match["message"] = match["message"].replace("Within PO", "Within PR", 1).replace("Exceeds PO", "Exceeds PR", 1)
    return match, [e.replace(", the bill in ", ", the claim in ") for e in errors]


def bill_needs_final(entity: str, total_base: float, match: dict | None) -> bool:
    """Final approval for a bill: a bill matched to its PO needs only the
    reviewer (if the entity has one); otherwise the amount-based rule."""
    if match and match.get("status") == "matched" and AP_PO_MATCHED_REVIEWER_ONLY \
            and bills.reviewer_for(entity) is not None:
        return False
    return bills.needs_final_approval(entity, total_base)
