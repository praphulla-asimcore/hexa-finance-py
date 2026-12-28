import time
import httpx
from app.config import ZOHO_CLIENT_ID, ZOHO_CLIENT_SECRET, ZOHO_REFRESH_TOKEN, ZOHO_DOMAIN

_cached_token: str = ""
_token_expiry: float = 0.0


async def get_access_token() -> str:
    global _cached_token, _token_expiry
    if _cached_token and time.time() < _token_expiry - 60:
        return _cached_token

    if not ZOHO_CLIENT_ID or not ZOHO_CLIENT_SECRET or not ZOHO_REFRESH_TOKEN:
        raise RuntimeError("Zoho credentials not configured")

    async with httpx.AsyncClient() as client:
        resp = await client.post(
            f"https://accounts.zoho.{ZOHO_DOMAIN}/oauth/v2/token",
            data={
                "refresh_token": ZOHO_REFRESH_TOKEN,
                "client_id": ZOHO_CLIENT_ID,
                "client_secret": ZOHO_CLIENT_SECRET,
                "grant_type": "refresh_token",
            },
        )
        data = resp.json()

    if "access_token" not in data:
        raise RuntimeError(f"Zoho token error: {data}")

    _cached_token = data["access_token"]
    _token_expiry = time.time() + int(data.get("expires_in", 3600))
    return _cached_token


def _zoho_base() -> str:
    return f"https://www.zohoapis.{ZOHO_DOMAIN}/books/v3"


# Zoho's plain chart-of-accounts list is not complete: for Hexa Nepal it
# returned 186 accounts and "no more pages" while the expense class alone has
# over 200 (Client Meals – Reimbursable was missing, 28 Dec 2026). So the list
# is read once per account class, every page, and merged with the plain list.
ACCOUNT_CLASSES = ("AccountType.Asset", "AccountType.Liability", "AccountType.Equity",
                   "AccountType.Income", "AccountType.Expense")


async def fetch_accounts(org_id: str) -> list[dict]:
    """Every active account in the org: [{id, name, type, code}]."""
    token = await get_access_token()
    seen, accounts = set(), []
    async with httpx.AsyncClient(timeout=30) as client:
        for filter_by in (None,) + ACCOUNT_CLASSES:
            page = 1
            while True:
                params = {"organization_id": org_id, "per_page": 200, "page": page}
                if filter_by:
                    params["filter_by"] = filter_by
                resp = await client.get(f"{_zoho_base()}/chartofaccounts",
                                        headers={"Authorization": f"Zoho-oauthtoken {token}"}, params=params)
                data = resp.json()
                if data.get("code") != 0:
                    raise RuntimeError(f"Zoho accounts error [{data.get('code')}]: {data.get('message')}")
                for a in data.get("chartofaccounts", []):
                    if a["account_id"] in seen or a.get("is_active") is False:
                        continue
                    seen.add(a["account_id"])
                    accounts.append({
                        "id":   a["account_id"],
                        "name": a["account_name"],
                        "type": a["account_type"],
                        "code": a.get("account_code", ""),
                    })
                if not data.get("page_context", {}).get("has_more_page") or page >= 50:
                    break
                page += 1
    return accounts


async def post_journal_entry(org_id: str, payload: dict) -> dict:
    # Zoho creates journals as "draft" by default — a draft returns code 0 + a
    # journal_id (so it looks posted) but never hits the journal register. Force
    # "published" so the accrual actually books; callers may still override.
    payload = {"status": "published", **payload}
    token = await get_access_token()
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.post(
            f"{_zoho_base()}/journals",
            headers={"Authorization": f"Zoho-oauthtoken {token}", "Content-Type": "application/json"},
            params={"organization_id": str(org_id).strip()},
            json=payload,
        )
        data = resp.json()
    if data.get("code") != 0:
        raise RuntimeError(f"Zoho JE error [{data.get('code')}]: {data.get('message')}")
    j = data.get("journal", {})
    print(f"[ZOHO] journal created org={org_id} id={j.get('journal_id')} "
          f"number={j.get('entry_number') or j.get('journal_number')} status={j.get('status')}")
    return j


async def fetch_contacts(org_id: str) -> dict:
    """Return a map of {lowercased contact_name: contact_id} for the org."""
    token = await get_access_token()
    out: dict = {}
    page = 1
    async with httpx.AsyncClient(timeout=30) as client:
        while True:
            resp = await client.get(
                f"{_zoho_base()}/contacts",
                headers={"Authorization": f"Zoho-oauthtoken {token}"},
                params={"organization_id": org_id, "per_page": 200, "page": page},
            )
            data = resp.json()
            if data.get("code") != 0:
                raise RuntimeError(f"Zoho contacts error [{data.get('code')}]: {data.get('message')}")
            for c in data.get("contacts", []):
                name = (c.get("contact_name") or "").strip().lower()
                if name and name not in out:
                    out[name] = c["contact_id"]
            if not data.get("page_context", {}).get("has_more_page"):
                break
            page += 1
    return out


async def create_contact(org_id: str, name: str, contact_type: str = "vendor") -> str:
    """Create a contact and return its contact_id."""
    token = await get_access_token()
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.post(
            f"{_zoho_base()}/contacts",
            headers={"Authorization": f"Zoho-oauthtoken {token}", "Content-Type": "application/json"},
            params={"organization_id": str(org_id).strip()},
            json={"contact_name": name, "contact_type": contact_type},
        )
        data = resp.json()
    if data.get("code") != 0:
        raise RuntimeError(f"Zoho create-contact error [{data.get('code')}]: {data.get('message')}")
    return data.get("contact", {}).get("contact_id", "")


async def fetch_reporting_tags(org_id: str) -> list[dict]:
    """Return reporting tags: [{tag_id, tag_name, options: {lower_name: tag_option_id}}]."""
    token = await get_access_token()
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.get(
            f"{_zoho_base()}/settings/tags",
            headers={"Authorization": f"Zoho-oauthtoken {token}"},
            params={"organization_id": org_id},
        )
        data = resp.json()
    if data.get("code") != 0:
        raise RuntimeError(f"Zoho tags error [{data.get('code')}]: {data.get('message')}")
    tags = data.get("reporting_tags")
    if tags is None:
        tags = data.get("tags") or []
    if isinstance(tags, dict):           # some shapes nest tags under a dict
        tags = list(tags.values())
    out = []
    for t in tags:
        if not isinstance(t, dict):
            continue
        raw_opts = t.get("tag_options") or t.get("options") or t.get("tag_option") or []
        if isinstance(raw_opts, dict):
            raw_opts = list(raw_opts.values())
        opts = {}
        for o in raw_opts:
            if not isinstance(o, dict):
                continue
            nm = (o.get("tag_option_name") or o.get("name") or "").strip().lower()
            oid = o.get("tag_option_id") or o.get("id")
            if nm:
                opts[nm] = oid
        out.append({
            "tag_id": t.get("tag_id") or t.get("id"),
            "tag_name": (t.get("tag_name") or t.get("name") or "").strip(),
            "options": opts,
        })
    if not out:
        raise RuntimeError(
            "unexpected reporting-tags response: "
            f"keys={list(data.keys())}; "
            f"sample={str(data.get('reporting_tags') or data.get('tags'))[:250]}"
        )
    return out


async def fetch_tag_detail(org_id: str, tag_id: str) -> dict:
    """Raw GET /settings/tags/{tag_id} — used to read option IDs (the list
    endpoint only returns option names as a comma-joined string)."""
    token = await get_access_token()
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.get(
            f"{_zoho_base()}/settings/tags/{tag_id}",
            headers={"Authorization": f"Zoho-oauthtoken {token}"},
            params={"organization_id": org_id},
        )
        return resp.json()


async def fetch_tag_options(org_id: str, tag_id: str) -> dict:
    """Return {lower(option_name): tag_option_id} for a reporting tag, read from
    the detail endpoint (the list endpoint returns names only, no IDs)."""
    detail = await fetch_tag_detail(org_id, tag_id)
    if detail.get("code") not in (0, None):
        raise RuntimeError(f"Zoho tag detail error [{detail.get('code')}]: {detail.get('message')}")
    rt = detail.get("reporting_tag") or {}
    out = {}
    for o in rt.get("tag_options", []):
        if not isinstance(o, dict):
            continue
        nm = (o.get("tag_option_name") or "").strip().lower()
        if nm and o.get("is_active", True):
            out[nm] = o.get("tag_option_id")
    return out


async def create_tag_option(org_id: str, tag_id: str, option_name: str) -> str:
    """Add an option to a reporting tag and return its tag_option_id.

    Zoho has no dedicated create-option endpoint; options are managed by
    updating the tag. We merge the new option into the existing list (keeping
    current options by their id, so nothing is dropped) and PUT the tag."""
    token = await get_access_token()
    detail = await fetch_tag_detail(org_id, tag_id)
    rt = detail.get("reporting_tag") or {}
    target = option_name.strip().lower()

    merged = []
    for o in rt.get("tag_options", []):
        if not isinstance(o, dict) or not o.get("tag_option_id"):
            continue
        if (o.get("tag_option_name") or "").strip().lower() == target:
            return o["tag_option_id"]   # already exists
        merged.append({"tag_option_id": o["tag_option_id"], "tag_option_name": o["tag_option_name"]})
    merged.append({"tag_option_name": option_name})

    payload = {"tag_name": rt.get("tag_name") or "Customer", "tag_options": merged}
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.put(
            f"{_zoho_base()}/settings/tags/{tag_id}",
            headers={"Authorization": f"Zoho-oauthtoken {token}", "Content-Type": "application/json"},
            params={"organization_id": str(org_id).strip()},
            json=payload,
        )
        data = resp.json()
    if data.get("code") != 0:
        raise RuntimeError(f"Zoho update-tag error [{data.get('code')}]: {data.get('message')}")
    for o in (data.get("reporting_tag", {}) or {}).get("tag_options", []):
        if (o.get("tag_option_name") or "").strip().lower() == target:
            return o.get("tag_option_id")
    # Fallback: re-read the tag to get the new option id.
    opts = await fetch_tag_options(org_id, tag_id)
    if target in opts:
        return opts[target]
    raise RuntimeError(f"Zoho update-tag: could not read new option id for '{option_name}'")


async def delete_journal_entry(org_id: str, journal_id: str) -> dict:
    """Permanently delete a journal from Zoho Books. Raises on failure (e.g. a
    locked accounting period)."""
    token = await get_access_token()
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.delete(
            f"{_zoho_base()}/journals/{journal_id}",
            headers={"Authorization": f"Zoho-oauthtoken {token}"},
            params={"organization_id": str(org_id).strip()},
        )
        data = resp.json()
    if data.get("code") != 0:
        raise RuntimeError(f"Zoho JE delete error [{data.get('code')}]: {data.get('message')}")
    return data


async def delete_expense(org_id: str, expense_id: str) -> dict:
    """Permanently delete an expense from Zoho Books. Raises on failure. Payment
    rows are booked as expenses (see _auto_book_payment), so case deletion needs
    this in addition to delete_journal_entry."""
    token = await get_access_token()
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.delete(
            f"{_zoho_base()}/expenses/{expense_id}",
            headers={"Authorization": f"Zoho-oauthtoken {token}"},
            params={"organization_id": str(org_id).strip()},
        )
        data = resp.json()
    if data.get("code") != 0:
        raise RuntimeError(f"Zoho Expense delete error [{data.get('code')}]: {data.get('message')}")
    return data


async def create_expense(org_id: str, payload: dict) -> dict:
    token = await get_access_token()
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.post(
            f"{_zoho_base()}/expenses",
            headers={"Authorization": f"Zoho-oauthtoken {token}", "Content-Type": "application/json"},
            params={"organization_id": str(org_id).strip()},
            json=payload,
        )
        data = resp.json()
    if data.get("code") != 0:
        raise RuntimeError(f"Zoho Expense error [{data.get('code')}]: {data.get('message')}")
    return data.get("expense", {})


async def attach_journal_document(org_id: str, journal_id: str, file_bytes: bytes, filename: str, mime_type: str) -> dict:
    token = await get_access_token()
    async with httpx.AsyncClient(timeout=60) as client:
        resp = await client.post(
            f"{_zoho_base()}/journals/{journal_id}/documents",
            headers={"Authorization": f"Zoho-oauthtoken {token}"},
            params={"organization_id": str(org_id).strip()},
            files={"attachment": (filename, file_bytes, mime_type)},
        )
        data = resp.json()
    if data.get("code") != 0:
        raise RuntimeError(f"Zoho attach error [{data.get('code')}]: {data.get('message')}")
    return data


def vendor_rows(contacts: list) -> list[dict]:
    """[{id, name, currency}] for the active vendors among Zoho contacts.
    Checked here, not only in the request: Zoho ignores contact_type when a
    filter_by is also sent, and customers then come back as well."""
    out = []
    for c in contacts or []:
        if (c.get("contact_type") or "vendor").lower() != "vendor":
            continue
        if (c.get("status") or "active").lower() != "active":
            continue
        out.append({"id": c["contact_id"], "name": (c.get("contact_name") or "").strip(),
                    "currency": (c.get("currency_code") or "").upper()})
    return sorted(out, key=lambda v: v["name"].lower())


async def fetch_vendors(org_id: str) -> list[dict]:
    """Active vendors of the org: [{id, name, currency}] (AP module). Always
    live from Zoho, so a vendor just added there shows on the next load."""
    token = await get_access_token()
    contacts: list = []
    page = 1
    async with httpx.AsyncClient(timeout=30) as client:
        while True:
            # contact_type only: adding filter_by makes Zoho drop the vendor filter.
            resp = await client.get(
                f"{_zoho_base()}/contacts",
                headers={"Authorization": f"Zoho-oauthtoken {token}"},
                params={"organization_id": org_id, "contact_type": "vendor", "per_page": 200, "page": page},
            )
            data = resp.json()
            if data.get("code") != 0:
                raise RuntimeError(f"Zoho vendors error [{data.get('code')}]: {data.get('message')}")
            contacts += data.get("contacts", [])
            if not data.get("page_context", {}).get("has_more_page"):
                break
            page += 1
    return vendor_rows(contacts)


async def create_bill(org_id: str, payload: dict) -> dict:
    """Create a Bill (AP module). Zoho creates it Open unless told otherwise."""
    token = await get_access_token()
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.post(
            f"{_zoho_base()}/bills",
            headers={"Authorization": f"Zoho-oauthtoken {token}", "Content-Type": "application/json"},
            params={"organization_id": str(org_id).strip()},
            json=payload,
        )
        data = resp.json()
    if data.get("code") != 0:
        raise RuntimeError(f"Zoho Bill error [{data.get('code')}]: {data.get('message')}")
    return data.get("bill", {})


_MIME_EXT = {"application/pdf": "pdf", "image/jpeg": "jpg", "image/jpg": "jpg", "image/png": "png",
             "image/gif": "gif", "image/tiff": "tif", "image/bmp": "bmp",
             "application/msword": "doc", "text/plain": "txt", "text/csv": "csv",
             "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
             "application/vnd.ms-excel": "xls",
             "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "xlsx"}


def attachment_filename(filename: str, mime_type: str, fallback: str = "document") -> str:
    """A filename Zoho accepts. Zoho refuses an attachment whose name has extra
    dots ("Hexamatics Nepal pvt.Ltd..pdf" → "Invalid value passed for
    attachment"), so keep one dot before the extension and plain characters."""
    import re
    name = (filename or "").strip().replace("\\", "/").split("/")[-1]
    stem, dot, ext = name.rpartition(".")
    if not dot:
        stem, ext = name, ""
    ext = re.sub(r"[^A-Za-z0-9]", "", ext).lower() or _MIME_EXT.get((mime_type or "").lower(), "")
    stem = re.sub(r"[^A-Za-z0-9 _-]+", " ", stem)
    stem = re.sub(r"\s+", " ", stem).strip(" _-")[:80].strip() or fallback
    return f"{stem}.{ext}" if ext else stem


async def attach_bill_document(org_id: str, bill_id: str, file_bytes: bytes, filename: str, mime_type: str) -> dict:
    token = await get_access_token()
    async with httpx.AsyncClient(timeout=60) as client:
        resp = await client.post(
            f"{_zoho_base()}/bills/{bill_id}/attachment",
            headers={"Authorization": f"Zoho-oauthtoken {token}"},
            params={"organization_id": str(org_id).strip()},
            files={"attachment": (attachment_filename(filename, mime_type, "invoice"), file_bytes, mime_type)},
        )
        data = resp.json()
    if data.get("code") != 0:
        raise RuntimeError(f"Zoho bill attach error [{data.get('code')}]: {data.get('message')}")
    return data


async def fetch_contact(org_id: str, contact_id: str) -> dict:
    """One contact in full (AP module reads a vendor's bank details from it)."""
    token = await get_access_token()
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.get(
            f"{_zoho_base()}/contacts/{contact_id}",
            headers={"Authorization": f"Zoho-oauthtoken {token}"},
            params={"organization_id": str(org_id).strip()},
        )
        data = resp.json()
    if data.get("code") != 0:
        raise RuntimeError(f"Zoho contact error [{data.get('code')}]: {data.get('message')}")
    return data.get("contact", {})


async def create_vendor_payment(org_id: str, payload: dict) -> dict:
    """Record a vendor payment applied to bills (AP module)."""
    token = await get_access_token()
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.post(
            f"{_zoho_base()}/vendorpayments",
            headers={"Authorization": f"Zoho-oauthtoken {token}", "Content-Type": "application/json"},
            params={"organization_id": str(org_id).strip()},
            json=payload,
        )
        data = resp.json()
    if data.get("code") != 0:
        raise RuntimeError(f"Zoho vendor payment error [{data.get('code')}]: {data.get('message')}")
    return data.get("vendorpayment", {})


async def _get(org_id: str, path: str, params: dict | None = None) -> dict:
    token = await get_access_token()
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.get(f"{_zoho_base()}{path}", headers={"Authorization": f"Zoho-oauthtoken {token}"},
                                params={"organization_id": str(org_id).strip(), **(params or {})})
        data = resp.json()
    if data.get("code") != 0:
        raise RuntimeError(f"Zoho error on {path} [{data.get('code')}]: {data.get('message')}")
    return data


async def _post(org_id: str, path: str, payload: dict) -> dict:
    token = await get_access_token()
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.post(f"{_zoho_base()}{path}",
                                 headers={"Authorization": f"Zoho-oauthtoken {token}", "Content-Type": "application/json"},
                                 params={"organization_id": str(org_id).strip()}, json=payload)
        data = resp.json()
    if data.get("code") != 0:
        raise RuntimeError(f"Zoho error on {path} [{data.get('code')}]: {data.get('message')}")
    return data


async def fetch_taxes(org_id: str) -> list[dict]:
    """Active taxes of the org: [{id, name, rate}] (AP bill lines), by name.
    Zoho sends status "Active" (capitalised). Its "[Shipping Charge] …" taxes
    apply to shipping on sales, never to a vendor bill line, so they are left out."""
    data = await _get(org_id, "/settings/taxes", {"per_page": 200})
    out = [{"id": t["tax_id"], "name": t.get("tax_name", ""), "rate": float(t.get("tax_percentage") or 0)}
           for t in data.get("taxes", [])
           if not t.get("is_inactive") and str(t.get("status") or "active").lower() == "active"
           and not str(t.get("tax_name", "")).startswith("[Shipping Charge]")]
    return sorted(out, key=lambda t: (t["name"].lower(), t["rate"]))


async def fetch_tags_with_options(org_id: str) -> list[dict]:
    """Reporting tags with option ids: [{tag_id, tag_name, options: [{id, name}]}]."""
    out = []
    for t in await fetch_reporting_tags(org_id):
        opts = await fetch_tag_options(org_id, t["tag_id"])
        detail_names = {}
        try:
            d = (await fetch_tag_detail(org_id, t["tag_id"])).get("reporting_tag") or {}
            detail_names = {o.get("tag_option_id"): o.get("tag_option_name") for o in d.get("tag_options", [])}
        except Exception:
            pass
        out.append({"tag_id": t["tag_id"], "tag_name": t["tag_name"],
                    "options": sorted(({"id": oid, "name": detail_names.get(oid) or nm} for nm, oid in opts.items()),
                                      key=lambda o: o["name"].lower())})
    return out


async def fetch_open_vendor_credits(org_id: str, vendor_id: str) -> list[dict]:
    """Open vendor credits of one vendor: [{id, number, date, currency, total, balance}]."""
    data = await _get(org_id, "/vendorcredits", {"vendor_id": vendor_id, "filter_by": "Status.Open"})
    return [{"id": c["vendor_credit_id"], "number": c.get("vendor_credit_number", ""), "date": c.get("date", ""),
             "currency": c.get("currency_code", ""), "total": float(c.get("total") or 0),
             "balance": float(c.get("balance") or 0)}
            for c in data.get("vendor_credits", []) if float(c.get("balance") or 0) > 0]


async def fetch_unused_vendor_payments(org_id: str, vendor_id: str) -> list[dict]:
    """Vendor payments with money not yet applied to a bill (advances):
    [{id, number, date, currency, amount, balance}]."""
    data = await _get(org_id, "/vendorpayments", {"vendor_id": vendor_id})
    return [{"id": p["payment_id"], "number": p.get("payment_number", ""), "date": p.get("date", ""),
             "currency": p.get("currency_code", ""), "amount": float(p.get("amount") or 0),
             "balance": float(p.get("balance") or p.get("unused_amount") or 0)}
            for p in data.get("vendorpayments", []) if float(p.get("balance") or p.get("unused_amount") or 0) > 0]


async def apply_credits_to_bill(org_id: str, bill_id: str, *, vendor_credits=(), payments=()) -> dict:
    """Apply open vendor credits and/or unused vendor payments (advances) to a bill.
    vendor_credits / payments: [(id, amount)]."""
    payload = {
        "apply_vendor_credits": [{"vendor_credit_id": i, "amount_applied": a} for i, a in vendor_credits],
        "bill_payments": [{"payment_id": i, "amount_applied": a} for i, a in payments],
    }
    return await _post(org_id, f"/bills/{bill_id}/credits", payload)


async def create_purchase_order(org_id: str, payload: dict) -> dict:
    """Create a Purchase Order (AP purchase requests). Zoho creates it as a
    draft; mark_purchase_order_open issues it."""
    data = await _post(org_id, "/purchaseorders", payload)
    return data.get("purchaseorder", {})


async def mark_purchase_order_open(org_id: str, po_id: str) -> dict:
    return await _post(org_id, f"/purchaseorders/{po_id}/status/open", {})


async def delete_bill(org_id: str, bill_id: str) -> dict:
    """Permanently delete a bill from Zoho Books. Raises on failure (a paid
    bill, a locked period). A bill Zoho no longer has counts as deleted."""
    return await _delete_doc(org_id, f"bills/{bill_id}", "Bill")


async def delete_purchase_order(org_id: str, po_id: str) -> dict:
    """Permanently delete a purchase order from Zoho Books. Raises on failure
    (e.g. it has bills against it). A PO Zoho no longer has counts as deleted."""
    return await _delete_doc(org_id, f"purchaseorders/{po_id}", "PO")


async def _delete_doc(org_id: str, path: str, what: str) -> dict:
    token = await get_access_token()
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.delete(
            f"{_zoho_base()}/{path}",
            headers={"Authorization": f"Zoho-oauthtoken {token}"},
            params={"organization_id": str(org_id).strip()},
        )
        data = resp.json()
    if resp.status_code == 404 or data.get("code") in (1002, 1004, 36004):
        return {"code": 0, "message": f"{what} was not in Zoho", "missing": True}
    if data.get("code") != 0:
        raise RuntimeError(f"Zoho {what} delete error [{data.get('code')}]: {data.get('message')}")
    return data


async def attach_purchase_order_document(org_id: str, po_id: str, file_bytes: bytes, filename: str,
                                         mime_type: str) -> dict:
    token = await get_access_token()
    async with httpx.AsyncClient(timeout=60) as client:
        resp = await client.post(
            f"{_zoho_base()}/purchaseorders/{po_id}/attachment",
            headers={"Authorization": f"Zoho-oauthtoken {token}"},
            params={"organization_id": str(org_id).strip()},
            files={"attachment": (attachment_filename(filename, mime_type, "quotation"), file_bytes, mime_type)},
        )
        data = resp.json()
    if data.get("code") != 0:
        raise RuntimeError(f"Zoho PO attach error [{data.get('code')}]: {data.get('message')}")
    return data


def clear_token_cache() -> None:
    global _cached_token, _token_expiry
    _cached_token = ""
    _token_expiry = 0.0
