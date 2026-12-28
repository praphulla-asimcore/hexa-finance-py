import os
from pathlib import Path
from dotenv import load_dotenv

_root = Path(__file__).parent.parent
load_dotenv(dotenv_path=_root / ".env")

JWT_SECRET: str = os.getenv("JWT_SECRET", "hexa-jwt-secret-change-in-prod")
APP_URL: str = os.getenv("APP_URL", "https://hexajrfe.hexamatics.finance")
EMAIL_FROM: str = os.getenv("EMAIL_FROM", "noreply@hexamatics.finance")
RESEND_API_KEY: str = os.getenv("RESEND_API_KEY", "")
# AP invoice reading (prefill + amount cross-check). Empty → the feature is off.
ANTHROPIC_API_KEY: str = os.getenv("ANTHROPIC_API_KEY", "")
SUPABASE_URL: str = os.getenv("SUPABASE_URL", "")
SUPABASE_SERVICE_KEY: str = os.getenv("SUPABASE_SERVICE_KEY", "")
# Postgres database (Neon, via the Vercel integration, since 2026-10-27; the
# DigitalOcean one was lost). The integration was connected with the env prefix
# "DATABASE_URL", so Vercel injects DATABASE_URL_DATABASE_URL (pooled) rather
# than DATABASE_URL — accept either. If neither is set, falls back to Supabase.
DATABASE_URL: str = os.getenv("DATABASE_URL") or os.getenv("DATABASE_URL_DATABASE_URL", "")
ZOHO_CLIENT_ID: str = os.getenv("ZOHO_CLIENT_ID", "")
ZOHO_CLIENT_SECRET: str = os.getenv("ZOHO_CLIENT_SECRET", "")
ZOHO_REFRESH_TOKEN: str = os.getenv("ZOHO_REFRESH_TOKEN", "")
ZOHO_DOMAIN: str = os.getenv("ZOHO_DOMAIN", "com").lstrip(".")
AIRTABLE_API_KEY: str = os.getenv("AIRTABLE_API_KEY", "")
AIRTABLE_BASE_ID: str = os.getenv("AIRTABLE_BASE_ID", "")
AIRTABLE_TABLE_NAME: str = os.getenv("AIRTABLE_TABLE_NAME", "EOR Employee Master")
BANK_CORPORATE_ID: str = os.getenv("BANK_CORPORATE_ID", "MYMHEXAMATI")
BANK_GROUP_ID: str = os.getenv("BANK_GROUP_ID", "MYMHEXA1D")
BANK_DEBIT_ACCOUNT: str = os.getenv("BANK_DEBIT_ACCOUNT", "")
BANK_NOTIFY_EMAILS: list[str] = [
    e.strip() for e in os.getenv("BANK_NOTIFY_EMAILS", "").split(",") if e.strip()
]
APEX_INGEST_API_KEY: str = os.getenv("APEX_INGEST_API_KEY", "")
# ARIA reconciliation webhook — notified when a CSI run posts to Zoho. Empty ⇒ disabled.
ARIA_WEBHOOK_URL: str = os.getenv("ARIA_WEBHOOK_URL", "")
# Shared secret for the Vercel Cron trigger (GET /api/jobs/aria-sync). Empty ⇒ unauthenticated.
CRON_SECRET: str = os.getenv("CRON_SECRET", "")
# HexaFlow finance-status events (Pack 4): outbound notifications to HexaFlow's
# inbound endpoint (POST /api/finance/apex/events). Empty URL or secret ⇒ disabled.
# The secret is sent as the X-Apex-Webhook-Secret header only — never logged/stored.
HEXAFLOW_EVENTS_URL: str = os.getenv("HEXAFLOW_EVENTS_URL", "")
HEXAFLOW_EVENTS_SECRET: str = os.getenv("HEXAFLOW_EVENTS_SECRET", "")
# HexaFlow Consultant Finance Profile pull (Pack 5): after a successful CSI
# ingest, APEX pulls the unmasked bank/statutory/ID/salary profile for that run
# from HexaFlow. HEXAFLOW_FINANCE_KEY_SECRET is a credential — read at request
# time only, never logged, never given a non-empty default here. Empty secret ⇒
# the pull is disabled (treated the same as HEXAFLOW_EVENTS being unconfigured).
HEXAFLOW_FINANCE_BASE_URL: str = os.getenv("HEXAFLOW_FINANCE_BASE_URL", "https://hexaflow.hexabusiness.com")
HEXAFLOW_FINANCE_KEY_ID: str = os.getenv("HEXAFLOW_FINANCE_KEY_ID", "fk_finance_full_ro")
HEXAFLOW_FINANCE_KEY_SECRET: str = os.getenv("HEXAFLOW_FINANCE_KEY_SECRET", "")

# RigoHR (Nepal/HNPL payroll system) external API. RIGOHR_SECRET_KEY is a
# credential -- read at request time only, never logged, never given a
# non-empty default. Empty secret ⇒ the integration is disabled, same
# convention as HEXAFLOW_FINANCE_KEY_SECRET above. Key ID + Secret Key are
# generated once via RigoHR's Admin UI (System Admin > Company Setup > API
# Management) -- the two are not the same credential, both are required.
RIGOHR_BASE_URL: str = os.getenv("RIGOHR_BASE_URL", "https://api.app.rigohr.com/v2/ext")
RIGOHR_KEY_ID: str = os.getenv("RIGOHR_KEY_ID", "")
RIGOHR_SECRET_KEY: str = os.getenv("RIGOHR_SECRET_KEY", "")

# RigoHR requires an IP-allowlisted caller, but Vercel serverless functions
# have no fixed outbound IP -- RIGOHR_PROXY_URL routes the RigoHR call through
# a static-IP forward proxy (e.g. "http://user:pass@<droplet-ip>:3128") whose
# IP is what gets allowlisted on RigoHR's side. Empty ⇒ call RigoHR directly
# (also a credential, same never-logged convention as above).
RIGOHR_PROXY_URL: str = os.getenv("RIGOHR_PROXY_URL", "")

IS_PROD: bool = os.getenv("VERCEL_ENV") == "production"

BASE_DIR: Path = _root
TEMPLATES_DIR: Path = BASE_DIR / "templates"
PUBLIC_DIR: Path = BASE_DIR / "public"

ORGS: dict = {
    "HCSSB": {"id": "897668064", "name": "Hexa Consulting Services Sdn Bhd", "country": "MY"},
    "APHHR": {"id": "883796614", "name": "HexaHR Sdn Bhd", "country": "MY"},
    # Zoho org 768663054 is a PHP / Philippines org (confirmed via the Zoho
    # organizations API, 2026-10-02).
    "HCI":   {"id": "768663054", "name": "Hexamatics Consulting Inc.", "country": "PH"},
    "HMCL":  {"id": "768663052", "name": "Hexamatics Myanmar Company Ltd", "country": "MM"},
    "HNPL":  {"id": "804163623", "name": "Hexamatics Nepal Private Limited", "country": "NP"},
    "HSSB":  {"id": "762447369", "name": "Hexamatics Servcomm Sdn Bhd", "country": "MY"},
    "HSPL":  {"id": "753289306", "name": "Hexamatics Singapore Pte. Ltd", "country": "SG"},
    "PTHIT": {"id": "768662733", "name": "PT Hexamatics Info Tech", "country": "ID"},
    # CSI-only entities (see consultant_master_import.SHEETS). HEDU's Zoho org
    # is Karya Indah (KISB — parser._ENTITY_ALIASES maps HEDU→KISB).
    "HEDU":      {"id": "761483650", "name": "Karya Indah Sdn. Bhd.", "country": "MY"},
    "DATACRATS": {"id": "853265884", "name": "Datacrats Sdn Bhd", "country": "MY"},
}

COUNTRY_CURRENCY: dict = {
    "MY": "MYR",
    "ID": "IDR",
    "NP": "NPR",
    "MM": "MMK",
    "SG": "SGD",
    "PH": "PHP",
}

_DEFAULT_COUNTRY = "MY"  # every entity processed before multi-country rollout was Malaysian


def get_entity_country(entity: str) -> str:
    """Country code for an entity, used to dispatch CSI parsing, statutory
    calculation, statutory-filing files, and bank-file generation. Falls back
    to MY for anything unregistered rather than raising, since that was this
    app's universal assumption pre-rollout -- but any country-specific module
    should still fail loud on an unrecognised code rather than guess."""
    entity = (entity or "").upper()
    return (ORGS.get(entity) or {}).get("country", _DEFAULT_COUNTRY)


def get_entity_org(entity: str) -> dict:
    """ORGS entry for an entity, case-insensitive — APEX sends e.g. "Datacrats"."""
    return ORGS.get((entity or "").upper()) or {}


def get_entity_currency(entity: str) -> str:
    return COUNTRY_CURRENCY.get(get_entity_country(entity), "MYR")


STATUTORY_NOS: dict = {
    "HSSB": {
        "epf":   os.getenv("HSSB_EPF_NO", ""),
        "socso": os.getenv("HSSB_SOCSO_NO", ""),
        "hrdf":  os.getenv("HSSB_HRDF_CODE", ""),
        "mtd":   os.getenv("HSSB_MTD_NO", ""),
    },
}

APPROVERS: dict = {
    "reviewer": {"name": "Ikhram Merican",          "email": "ikhram.merican@hexamatics.com"},
    "final":    {"name": "Praphulla Subedi",        "email": "praphulla@hexamatics.com"},
    "director": {"name": "Dato Thiruchelvapalan",   "email": "thiruchelvapalan@hexamatics.com"},
}

# Temporary override: the Payroll (internal employee) module keeps Asim as the
# reviewer — he receives the check-approval email and his click is the recorded
# reviewer approval. Other case types (CSI) use APPROVERS["reviewer"] above.
PAYROLL_REVIEWER: dict = {"name": "Asim", "email": "asim.ovc977@gmail.com"}

# CSI and Payroll check approvals, every entity (Praphulla, 26 Dec 2026):
# Ali Qureshi reviews, then the final approver (APPROVERS["final"]). This
# takes precedence over PAYROLL_REVIEWER and REVIEWER_BY_ENTITY for payroll
# cases; AP requests still use REVIEWER_BY_ENTITY / APPROVERS["reviewer"].
CASE_REVIEWER: dict = {"name": "Ali Qureshi", "email": "ali@hexamatics.com"}

# Per-entity reviewer override, takes precedence over both APPROVERS["reviewer"]
# and PAYROLL_REVIEWER above. None means the entity has NO reviewer step: the
# check goes straight to the final approver. Final approver and director stay
# global (APPROVERS) for every entity — only the reviewer varies by entity so far.
REVIEWER_BY_ENTITY: dict = {
    "HNPL": None,   # 2026-10-28: Ujjwal removed; Praphulla (final) then Director only
    # 2026-12-25: Ali Qureshi reviews PTHIT (CSI checks and AP requests); Praphulla stays final approver.
    "PTHIT": {"name": "Ali Qureshi", "email": "ali@hexamatics.com"},
}


# ─── AP (vendor bills) ──────────────────────────────────────────────────────
# Amount-based approval: the reviewer (REVIEWER_BY_ENTITY, else
# APPROVERS["reviewer"]) approves every AP request; the final approver
# (APPROVERS["final"]) is needed only when the bill, in the entity's base
# currency, is ABOVE the entity's limit here. An entity with no limit set —
# or with no reviewer — always goes to the final approver, so nothing skips
# final approval until finance sets a limit.
AP_FINAL_APPROVAL_LIMIT: dict = {
    # "HSSB": 5000.00,   # MYR — example; set per entity once finance confirms
}
# Who approves an AP payment batch (one per entity and payout date) before
# its bank file can be downloaded. None → APPROVERS["director"], as payroll.
AP_PAYMENT_APPROVER: dict | None = None
# Withholding tax on vendor bills, by entity country. The tax withheld is
# booked as a negative line on the Zoho bill to the first account in
# "accounts" that exists in the entity's Zoho (looked up by name), so the
# bill — and the payment — is the net amount due to the vendor; the
# withheld tax sits in that payable account until it is paid to the tax
# office. Base = the bill's amount before input tax.
# Rates as commonly applied — TO CONFIRM WITH TAX before go-live, along
# with the account names in each entity's Zoho.
AP_WHT_TYPES: dict = {
    "ID": [
        {"code": "PPH23_2", "label": "PPh 23 — services 2%", "rate": 2.0, "accounts": ["PPh 23 Payable", "Tax Payable - PPh 23"]},
        {"code": "PPH23_4", "label": "PPh 23 — services, vendor without NPWP 4%", "rate": 4.0, "accounts": ["PPh 23 Payable", "Tax Payable - PPh 23"]},
        {"code": "PPH23_15", "label": "PPh 23 — royalty / dividend 15%", "rate": 15.0, "accounts": ["PPh 23 Payable", "Tax Payable - PPh 23"]},
        {"code": "PPH4_2_10", "label": "PPh 4(2) — rent of land / building 10%", "rate": 10.0, "accounts": ["PPh 4(2) Payable", "Tax Payable - PPh 4(2)"]},
        {"code": "PPH26_20", "label": "PPh 26 — foreign vendor 20%", "rate": 20.0, "accounts": ["PPh 26 Payable", "Tax Payable - PPh 26"]},
    ],
    "NP": [
        # Praphulla, 28 Dec 2026: service TDS goes to TDS Payable, not TDS Payable- Other Expenses.
        {"code": "TDS_1_5", "label": "TDS — service, VAT-registered vendor 1.5%", "rate": 1.5, "accounts": ["TDS Payable"]},
        {"code": "TDS_15", "label": "TDS — service, non-VAT vendor 15%", "rate": 15.0, "accounts": ["TDS Payable"]},
        {"code": "TDS_10_RENT", "label": "TDS — rent 10%", "rate": 10.0, "accounts": ["TDS on House Rent", "TDS Payable"]},
    ],
    "MY": [
        {"code": "WHT_109B_10", "label": "WHT s.109B — non-resident services 10%", "rate": 10.0, "accounts": ["Withholding Tax Payable"]},
        {"code": "WHT_109_10", "label": "WHT s.109 — royalty / interest 10%", "rate": 10.0, "accounts": ["Withholding Tax Payable"]},
        {"code": "WHT_107D_2", "label": "WHT s.107D — agent commission 2%", "rate": 2.0, "accounts": ["Withholding Tax Payable"]},
    ],
    "PH": [
        {"code": "EWT_2", "label": "EWT — services 2%", "rate": 2.0, "accounts": ["Expanded Withholding Tax Payable", "EWT Payable"]},
        {"code": "EWT_5_RENT", "label": "EWT — rent 5%", "rate": 5.0, "accounts": ["Expanded Withholding Tax Payable", "EWT Payable"]},
        {"code": "EWT_10_PROF", "label": "EWT — professional fees 10%", "rate": 10.0, "accounts": ["Expanded Withholding Tax Payable", "EWT Payable"]},
    ],
    "MM": [
        {"code": "WHT_MM_2", "label": "WHT — resident vendor services 2%", "rate": 2.0, "accounts": ["Withholding Tax Payable"]},
    ],
    "SG": [
        {"code": "WHT_SG_17", "label": "WHT s.12(7) — non-resident services 17%", "rate": 17.0, "accounts": ["Withholding Tax Payable"]},
    ],
}
# ─── Purchase requests (PR → PO → bill) ─────────────────────────────────────
# A PR is approved like a bill (same reviewer / final approver and the same
# AP_FINAL_APPROVAL_LIMIT, on the PR's total in base currency); on approval
# APEX creates the Purchase Order in Zoho. The vendor's bill is then raised
# against the PO. All of these are placeholders until the GLOA is applied.
#
# A vendor bill above this amount (entity base currency, invoice total) must be
# raised against an approved PR / PO. Entity missing → no PR required.
AP_PR_REQUIRED_ABOVE: dict = {
    # "HSSB": 10000.00,
}
# Quotations a PR needs, by amount (base currency): [(above, quotes)]. The
# highest band the PR is above applies. Fewer quotations → the requester must
# give a single-source reason, which the approvers see.
AP_PR_QUOTE_BANDS: list = [
    # (5000.00, 1), (20000.00, 3),
]
# A bill against a PO may exceed what is left on the PO by this much
# (percent of the PO total) and still count as matched.
AP_PO_TOLERANCE_PCT: float = 5.0
# A matched bill (within tolerance) was already approved as a PR, so it needs
# only the entity's reviewer, not the final approver. Over tolerance → the
# normal amount-based approval, with the overrun shown to the approvers.
AP_PO_MATCHED_REVIEWER_ONLY: bool = True
# PR tracking numbers: <ENTITY>-<YYYY>-<MMDD>-<NNN>, one running number across
# all entities. The numbers continue the "Purchase Requisition Tracker" Google
# Sheet that APEX replaced (its last number was 084 on 2026-12-09).
AP_PR_SEQ_START: int = 84
AP_PR_DEPARTMENTS: list = ["Admin", "Facility Assistant", "Finance", "HR Department", "Project", "Sales"]
# The MMDD in a PR number is the submission date where the entity is.
COUNTRY_TIMEZONES: dict = {"MY": "Asia/Kuala_Lumpur", "SG": "Asia/Singapore", "PH": "Asia/Manila",
                           "ID": "Asia/Jakarta", "NP": "Asia/Kathmandu", "MM": "Asia/Yangon"}
# ─── AP Inbox (vendor invoices emailed to the procurement mailbox) ─────────
# The Gmail script (scripts/gmail_intake/Code.gs) sends each attachment to
# APEX with this key in the X-Apex-Inbox-Key header. Empty ⇒ intake is off.
# A credential: read at request time only, never logged.
AP_INBOX_API_KEY: str = os.getenv("AP_INBOX_API_KEY", "")
# Who is emailed when an invoice is ready or needs attention, by entity.
# Entity missing → its Finance Executives (AP → Approvers), else
# AP_INBOX_FALLBACK. Invoices whose entity is unclear go to AP_INBOX_FALLBACK.
AP_INBOX_NOTIFY: dict = {
    # "HSSB": ["someone@hexamatics.com"],
}
AP_INBOX_FALLBACK: list = [e.strip() for e in os.getenv("AP_INBOX_FALLBACK", "").split(",") if e.strip()]
# Names on invoices that mean an entity but don't look like its legal name
# (old names, trading names, abbreviations): "name on invoice" → entity code.
AP_INBOX_ENTITY_ALIASES: dict = {
    # "Hexamatics Consulting Services": "HCSSB",
}
# Mailbox read directly by APEX over IMAP (e.g. DreamHost), every few
# minutes by the /api/jobs/ap-inbox cron. Set USER and PASSWORD to switch it
# on; the Gmail script isn't needed then. The password is a credential: read
# at connect time only, never logged or shown.
AP_INBOX_IMAP_HOST: str = os.getenv("AP_INBOX_IMAP_HOST", "imap.dreamhost.com")
AP_INBOX_IMAP_PORT: int = int(os.getenv("AP_INBOX_IMAP_PORT", "993"))
AP_INBOX_IMAP_USER: str = os.getenv("AP_INBOX_IMAP_USER", "")
AP_INBOX_IMAP_PASSWORD: str = os.getenv("AP_INBOX_IMAP_PASSWORD", "")
AP_INBOX_IMAP_FOLDER: str = os.getenv("AP_INBOX_IMAP_FOLDER", "INBOX")
# How far back the first check looks; later checks pick up only what is new.
AP_INBOX_IMAP_DAYS: int = int(os.getenv("AP_INBOX_IMAP_DAYS", "3"))
# The mailbox is checked (Gmail script every minute, IMAP every 5 minutes);
# no check for this long → the AP Inbox page shows a warning and the daily AP
# job emails AP_INBOX_FALLBACK.
AP_INBOX_STALE_MINUTES: int = 30
AP_FUND_TYPES: dict = {
    "eor": "EOR", "operational": "Operational", "project": "Project",
    "ipo": "IPO", "statutory": "Statutory",
}
