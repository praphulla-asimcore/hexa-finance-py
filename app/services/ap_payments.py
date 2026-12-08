"""AP payments (Phase 2) — rules and files only, no DB or Zoho calls.

A payment batch is ONE entity's bills for ONE payout date, paid from one of
the entity's Zoho bank accounts: bills given the same payout date join the
batch while it still awaits approval (its files are rebuilt and a fresh
approval link replaces the old one); once approved the batch is closed and a
bill for that date must take another payout date. Bills of the same vendor are paid as one transfer.
The bulk file reuses the payroll bank formats:

  MY  Maybank RCGEN Domestic Payments (.txt + the RCGEN2 workbook)
  ID  Bank Mandiri MCM bulk transfer (IDR, from Bank_Mandiri_IDR)
  MM  CB Bank bulk simple file (CB Bank accounts only)
  NP  HNPL bulk upload (SCB) layout
  PH, SG  no vendor bulk format on file → payment list for manual payment

Anything a bank file can't carry (foreign currency, no bank details, a bank
with no code, a bad account number) goes on the "Manual Payments" sheet with
the reason — never fixed up silently.
"""
import re

from app.config import BANK_NOTIFY_EMAILS, get_entity_country, get_entity_currency
from app.services import bank_files as bf

# Batch statuses
PENDING_APPROVAL = "pending_approval"
APPROVED = "approved"
PAID = "paid"
PAID_PARTLY = "paid_zoho_errors"
REJECTED = "rejected"
CANCELLED = "cancelled"
LIVE_BATCH = {PENDING_APPROVAL, APPROVED, PAID_PARTLY}

BANK_FIELDS = ("bank_name", "account_number", "account_name", "bank_code", "branch_code",
               "registration_no", "favourite_code", "email")
REMARK_MAX = 30


def clean_account(value) -> str:
    return re.sub(r"[\s-]", "", str(value or ""))


def merge_bank(zoho: dict | None, override: dict | None) -> dict:
    """Vendor bank details: the APEX override field by field over Zoho's."""
    out = {f: "" for f in BANK_FIELDS}
    for src in (zoho or {}, override or {}):
        for f in BANK_FIELDS:
            v = str(src.get(f) or "").strip()
            if v:
                out[f] = v
    out["account_number"] = clean_account(out["account_number"])
    out["source"] = "APEX" if override and any(override.get(f) for f in BANK_FIELDS) else ("Zoho" if zoho else "")
    return out


def zoho_bank_from_contact(contact: dict) -> dict:
    """Best effort: bank details from a Zoho vendor contact — its
    bank_accounts list if the org has it, else custom fields named like
    'Bank Name' / 'Account Number' / 'SWIFT'."""
    out: dict = {}
    accts = contact.get("bank_accounts") or []
    if accts:
        a = next((x for x in accts if x.get("is_primary_account")), accts[0])
        out.update(bank_name=a.get("bank_name"), account_number=a.get("account_number"),
                   account_name=a.get("account_holder_name") or a.get("beneficiary_name"),
                   bank_code=a.get("swift_code") or a.get("routing_number") or a.get("ifsc"))
    for cf in contact.get("custom_fields") or []:
        label = str(cf.get("label") or cf.get("placeholder") or "").lower()
        val = cf.get("value")
        if not val:
            continue
        if "swift" in label or "bank code" in label:
            out.setdefault("bank_code", val)
        elif "account name" in label or "beneficiary" in label:
            out.setdefault("account_name", val)
        elif "account" in label and ("no" in label or "number" in label):
            out.setdefault("account_number", val)
        elif "bank" in label:
            out.setdefault("bank_name", val)
        elif "registration" in label or "ssm" in label or "brn" in label:
            out.setdefault("registration_no", val)
    return {k: v for k, v in out.items() if v}


def batch_for(batches: list, entity: str, payout_date: str) -> dict | None:
    """The live batch of this entity for this payout date, if any."""
    return next((b for b in batches if b.get("entity") == entity and str(b.get("payout_date"))[:10] == payout_date
                 and b.get("status") in LIVE_BATCH), None)


def check_batch(bills: list, entity: str, payout_date: str = "", today=None, existing: dict | None = None) -> list:
    """Errors that stop bills being scheduled into the entity's batch for
    ``payout_date`` (``existing`` = that batch, if there is one)."""
    from datetime import date
    errors = []
    if not bills:
        errors.append("Choose at least one bill")
    try:
        pd = date.fromisoformat(payout_date)
        if today and pd < today:
            errors.append("Payout date can't be in the past")
    except ValueError:
        errors.append("Choose a payout date")
    if existing and existing.get("status") != PENDING_APPROVAL:
        errors.append(f"The {entity} batch for {payout_date} ({existing['reference']}) is already approved — "
                      "choose another payout date")
    from app.services import ap as rules
    for b in bills:
        if b.get("entity") != entity:
            errors.append(f"{b['reference']} belongs to {b.get('entity')}, not {entity}")
        if b.get("kind") == rules.KIND_ADVANCE:
            if b.get("status") != rules.ADVANCE_APPROVED:
                errors.append(f"{b['reference']} is not an approved advance")
        elif b.get("status") != "bill_created" or not b.get("zoho_bill_id"):
            errors.append(f"{b['reference']} is not an Open Bill in Zoho")
        if b.get("payment_batch_id"):
            errors.append(f"{b['reference']} is already in payment batch {b.get('payment_batch_ref') or ''}".strip())
        elif rules.pay_amount(b) <= 0:
            errors.append(f"{b['reference']} has nothing left to pay")
    return errors


def payees(bills: list, banks: dict) -> list:
    """One payee per vendor and currency: {vendorId, vendorName, currency,
    amount, bills:[{id, reference, zohoBillId, invoiceNumber, amount}], bank}."""
    groups: dict = {}
    for b in sorted(bills, key=lambda x: (x["vendor_name"].lower(), x["reference"])):
        key = (b["vendor_id"], b["currency"])
        g = groups.setdefault(key, {"vendorId": b["vendor_id"], "vendorName": b["vendor_name"],
                                    "currency": b["currency"], "amount": 0.0, "bills": [],
                                    "bank": banks.get(b["vendor_id"]) or merge_bank(None, None)})
        from app.services.ap import pay_amount
        amt = pay_amount(b)
        g["amount"] = round(g["amount"] + amt, 2)
        g["bills"].append({"id": b["id"], "reference": b["reference"], "zohoBillId": b.get("zoho_bill_id"),
                           "invoiceNumber": b["invoice_number"], "amount": amt,
                           "kind": b.get("kind") or "bill"})
    return list(groups.values())


def _remark(p: dict, batch_ref: str) -> str:
    inv = ",".join(x["invoiceNumber"] for x in p["bills"])
    text = re.sub(r"[^A-Za-z0-9 ,/_-]", "", f"INV {inv}")
    return text[:REMARK_MAX] if len(p["bills"]) == 1 or len(text) <= REMARK_MAX else batch_ref[:REMARK_MAX]


def _route(country: str, base_ccy: str, p: dict) -> str:
    """'' when the payee can go in the bank file, else the reason it can't."""
    bank = p["bank"]
    acct = bank["account_number"]
    if p["currency"] != base_ccy:
        return f"Bill currency {p['currency']} — pay by telegraphic transfer"
    if not acct or not bank["bank_name"] and not bank["bank_code"]:
        return "No bank details for this vendor — add them in Vendor Bills → Vendor banks"
    if country == "MY":
        if not acct.isdigit():
            return "Account number is not all digits"
        if not bf.resolve_bank_code({"bankCode": bank["bank_code"], "bankName": bank["bank_name"]}):
            return f"No Maybank bank code for {bank['bank_name'] or bank['bank_code']}"
        return ""
    if country == "ID":
        if not acct.isdigit():
            return "Account number is not all digits"
        mandiri = bf.is_bank_mandiri(bank["bank_name"])
        if mandiri and len(acct) != bf.MANDIRI_ACCOUNT_LEN:
            return f"Bank Mandiri account has {len(acct)} digits, not {bf.MANDIRI_ACCOUNT_LEN}"
        code = (bank["bank_code"] or "").upper()
        if not mandiri and code not in bf.MANDIRI_CODES and not bf.mandiri_bank_code(bank["bank_name"]):
            return f"No Mandiri bank code for {bank['bank_name'] or code}"
        return ""
    if country == "MM":
        if not bf._MM_CBB_BANK_RE.search(bank["bank_name"] or ""):
            return "Not a CB Bank account — the CB Bank file is CB Bank to CB Bank only"
        if not bf.mm_cbb_account_ok(acct):
            return f"CB Bank account must be {bf.MM_CBB_ACCOUNT_LEN} digits"
        return ""
    if country == "NP":
        if not bf.np_bank_lookup(bank["bank_name"], bank["bank_code"]):
            return f"Bank {bank['bank_name'] or bank['bank_code']} is not on the IPS bank list"
        return ""
    return "No vendor bulk-payment format for this entity's bank — pay by hand"


def build_files(entity: str, payee_list: list, pay_date: str, batch_ref: str, run_number=None) -> dict:
    """→ {workbook (bytes), workbookName, upload: {name, data (bytes|str), format} | None,
    uploadPayees, manualPayees}. ``run_number`` is needed for Malaysia (RCGEN)."""
    country, base = get_entity_country(entity), get_entity_currency(entity)
    yr, mo, dy = pay_date.split("-")
    upload, manual = [], []
    for p in payee_list:
        reason = _route(country, base, p)
        (manual if reason else upload).append({**p, "reason": reason, "remark": _remark(p, batch_ref)})

    up = None
    if upload and country == "MY":
        bens = []
        for n, p in enumerate(upload, 1):
            b = p["bank"]
            code = bf.resolve_bank_code({"bankCode": b["bank_code"], "bankName": b["bank_name"]})
            bens.append({"seq": n, "name": b["account_name"] or p["vendorName"], "amount": p["amount"],
                         "accountNumber": b["account_number"], "bankCode": code,
                         "paymentMode": bf._payment_mode(code), "favouriteBeneficiaryCode": b["favourite_code"],
                         "idNumber": b["registration_no"], "idType": "business" if b["registration_no"] else "",
                         "remark": p["remark"]})
        emails = [b for b in [*(BANK_NOTIFY_EMAILS or [])][:3]]
        name, text = bf.build_dp_txt(bens, f"{dy}{mo}{yr}", f"{mo}{yr[2:]}", run_number, emails,
                                     advice_fn=lambda b: b["remark"])
        up = {"name": name, "data": text, "format": "RCGEN_DP"}
    elif upload and country == "ID":
        rows = []
        for p in upload:
            b = p["bank"]
            mandiri = bf.is_bank_mandiri(b["bank_name"])
            code = (b["bank_code"] or "").upper()
            code = "" if mandiri else (code if code in bf.MANDIRI_CODES else bf.mandiri_bank_code(b["bank_name"]))
            rows.append({"method": "In-House" if mandiri else "Online", "accountNumber": b["account_number"],
                         "currency": "IDR", "amount": p["amount"],
                         "name": bf._mandiri_name(b["account_name"] or p["vendorName"]),
                         "bankCode": code, "remark": p["remark"]})
        up = {"name": f"{entity}_Vendor_Mandiri_Bulk_{dy}{mo}{yr}.xlsx", "format": "MANDIRI_ID",
              "data": bf.build_mandiri_bulk_xlsx(rows, pay_date, bf.MANDIRI_IDR_DEBIT_ACCOUNT)}
    elif upload and country == "MM":
        rows = [{"description": re.sub(r"[^A-Za-z0-9 _-]", "", p["remark"])[:bf.MM_CBB_DESC_MAX] or batch_ref,
                 "accountNumber": p["bank"]["account_number"], "currency": base,
                 "amount": bf._mm_cbb_amount(p["amount"], base)} for p in upload]
        up = {"name": f"V{dy}{mo}{yr[2:]}.xls", "format": "CBB_MM", "data": bf.build_mm_cbb_xls(rows)}
    elif upload and country == "NP":
        rows = []
        for p in upload:
            code, bank_name, branch = bf.np_bank_lookup(p["bank"]["bank_name"], p["bank"]["bank_code"])
            rows.append({"date": f"{dy}/{mo}/{yr}", "name": p["bank"]["account_name"] or p["vendorName"],
                         "bank": bank_name, "bankCode": code, "branchCode": p["bank"]["branch_code"] or branch,
                         "accountNumber": p["bank"]["account_number"], "amount": p["amount"],
                         "remarks": p["remark"]})
        up = {"name": f"{entity}_Vendor_Bulk_{dy}{mo}{yr}.xlsx", "format": "NP_BULK",
              "data": bf.build_np_bulk_xlsx(rows, f"Vendors {mo}{yr[2:]}")}

    def bill_list(p):
        return ", ".join(f"{x['reference']} ({x['invoiceNumber']})" for x in p["bills"])

    workbook = bf._payment_workbook([
        ("Bank Upload", [[f"Vendor payment batch {batch_ref}"], ["Entity", entity], ["Payment date", pay_date],
                         ["Upload file", up["name"] if up else "— (none)"],
                         ["Total", round(sum(p["amount"] for p in upload), 2)]],
         ["No.", "Vendor", "Bank", "Account No.", "Account Name", f"Amount ({base})", "Remark", "Bills"],
         [[n, p["vendorName"], p["bank"]["bank_name"] or p["bank"]["bank_code"], p["bank"]["account_number"],
           p["bank"]["account_name"], p["amount"], p["remark"], bill_list(p)] for n, p in enumerate(upload, 1)]),
        ("Manual Payments", [["Pay these by hand, then confirm the batch as paid."]],
         ["No.", "Vendor", "Bank", "Account No.", "Amount", "Currency", "Reason", "Bills"],
         [[n, p["vendorName"], p["bank"]["bank_name"], p["bank"]["account_number"], p["amount"], p["currency"],
           p["reason"], bill_list(p)] for n, p in enumerate(manual, 1)]),
    ])
    return {"workbook": workbook, "workbookName": f"{batch_ref}_Payment_Workbook.xlsx", "upload": up,
            "uploadPayees": upload, "manualPayees": manual}


def vendor_payment_payload(p: dict, *, pay_date: str, paid_through: str, batch_ref: str,
                           exchange_rate=None) -> dict:
    """Zoho vendor payment for one payee, applied to each of its bills for
    the amount scheduled. Advances in it have no bill: their part of the
    payment stays unused in Zoho, to be applied to the vendor's bill later."""
    payload = {
        "vendor_id": p["vendorId"], "payment_mode": "Bank Transfer", "amount": p["amount"],
        "date": pay_date, "paid_through_account_id": paid_through, "reference_number": batch_ref,
        "description": f"{batch_ref} – " + ", ".join(x["invoiceNumber"] for x in p["bills"]),
        "bills": [{"bill_id": x["zohoBillId"], "amount_applied": x["amount"]} for x in p["bills"] if x.get("zohoBillId")],
    }
    if exchange_rate:
        payload["exchange_rate"] = float(exchange_rate)
    return payload


def next_batch_reference(existing_refs, entity: str, year: int) -> str:
    prefix = f"APPAY-{entity}-{year}-"
    seqs = [int(r[len(prefix):]) for r in existing_refs
            if str(r).startswith(prefix) and str(r)[len(prefix):].isdigit()]
    return f"{prefix}{max(seqs, default=0) + 1:04d}"


def ageing_bucket(due_date: str, today) -> str:
    from datetime import date
    days = (today - date.fromisoformat(str(due_date)[:10])).days
    if days <= 0:
        return "Not due"
    if days <= 30:
        return "1–30 days"
    if days <= 60:
        return "31–60 days"
    if days <= 90:
        return "61–90 days"
    return "90+ days"


def foreign_currencies(payee_list: list, base_ccy: str) -> list:
    """Currencies in the batch that need the payment-date exchange rate."""
    return sorted({p["currency"] for p in payee_list if p["currency"] != base_ccy})
