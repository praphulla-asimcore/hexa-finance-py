"""Bank Mandiri's "List of Bank Codes" (Domestic Bank, for Online / BI FAST /
SKN / RTGS), as on the sheet in finance's "PTHIT_Bank Details.xlsx" (Mandiri's
list updated 4 Oct 2024). For a newer list: Kopra → Utilities → Bank List →
Domestic Bank. A pay file's free-text bank name is matched exactly, after
normalising, against these names and a few short forms. Anything that
doesn't match exactly — or matches more than one code — is not guessed."""
import re

MANDIRI_DOMESTIC_BANK_CODES = (
    ('Alto', 'ALTOIDJ1'),
    ('ANZ Indonesia', 'ANZBIDJX'),
    ('Artajasa', 'ATJSIDJ2'),
    ('BANGKOK BANK PUBLIC, CO. LTD.', 'BKKBIDJA'),
    ('BANK HIBANK INDONESIA', 'MAYOIDJA'),
    ('BANK RIAU KEPRI SYARIAH', 'PDRIIDJA'),
    ('BCA (Bank Central Asia)', 'CENAIDJA'),
    ('BCA Syariah', 'SYCAIDJ1'),
    ('BJB Syariah', 'SYJBIDJ1'),
    ('BNI (Bank Negara Indonesia)', 'BNINIDJA'),
    ('BNP Paribas Indonesia', 'BNPAIDJA'),
    ('BRI (Bank Rakyat Indonesia)', 'BRINIDJA'),
    ('BTN (Bank Tabungan Negara)', 'BTANIDJA'),
    ('BTN (Bank Tabungan Negara) Syariah', 'SYBTIDJ1'),
    ('BTPN', 'SUNIIDJA'),
    ('BTPN Syariah', 'PUBAIDJ1'),
    ('Bank Aceh Syariah', 'SYACIDJ1'),
    ('Bank Amar Indonesia', 'LOMAIDJ1'),
    ('Bank Artha Graha Internasional', 'ARTGIDJA'),
    ('Bank BPD Bali', 'ABALIDBS'),
    ('Bank BPD DIY', 'PDYKIDJ1'),
    ('Bank BPD DIY Unit Usaha Syariah', 'SYYKIDJ1'),
    ('Bank Banten', 'PDBBIDJ1'),
    ('Bank Bengkulu', 'PDBKIDJ1'),
    ('Bank Bumi Arta', 'BBAIIDJA'),
    ('Bank Capital Indonesia', 'BCIAIDJA'),
    ('Bank DKI Jakarta', 'BDKIIDJ1'),
    ('Bank DKI Unit Usaha Syariah', 'SYDKIDJ1'),
    ('Bank Danamon', 'BDINIDJA'),
    ('Bank Danamon Unit Syariah', 'SYBDIDJ1'),
    ('Bank Fama International', 'FAMAIDJ1'),
    ('Bank Ganesha', 'GNESIDJA'),
    ('Bank IBK Indonesia', 'IBKOIDJA'),
    ('Bank Ina Perdana', 'IAPTIDJA'),
    ('Bank Index Selindo', 'BIDXIDJA'),
    ('Bank Jambi', 'PDJMIDJ1'),
    ('Bank Jambi Unit Usaha Syariah', 'SYJMIDJ1'),
    ('Bank Jasa Jakarta', 'JSABIDJ1'),
    ('Bank Jateng', 'PDJGIDJ1'),
    ('Bank Jateng Syariah', 'SYJGIDJ1'),
    ('Bank Jatim', 'PDJTIDJ1'),
    ('Bank Jatim Unit Usaha Syariah', 'SYJTIDJ1'),
    ('Bank Kalbar', 'PDKBIDJ1'),
    ('Bank Kalbar Syariah', 'SYKBIDJ1'),
    ('Bank Kalsel', 'PDKSIDJ1'),
    ('Bank Kalsel Syariah', 'SYKSIDJ1'),
    ('Bank Kalteng', 'PDKGIDJ1'),
    ('Bank Kaltim', 'PDKTIDJ1'),
    ('Bank Kaltim Unit Syariah', 'SYKTIDJ1'),
    ('Bank Lampung', 'PDLPIDJ1'),
    ('Bank MNC Internasional', 'BUMIIDJA'),
    ('Bank Maluku', 'PDMLIDJ1'),
    ('Bank Mandiri Taspen', 'SIHBIDJ1'),
    ('Bank Maspion Indonesia', 'MASDIDJ1'),
    ('Bank Mayapada Internasional', 'MAYAIDJA'),
    ('Bank Mega', 'MEGAIDJA'),
    ('Bank Mega Syariah', 'BUTGIDJ1'),
    ('Bank Mestika Dharma', 'MEDHIDS1'),
    ('Bank Mizuho Indonesia', 'MHCCIDJA'),
    ('Bank Muamalat Indonesia', 'MUABIDJA'),
    ('Bank Multiarta Sentosa', 'BMSEIDJA'),
    ('Bank NTB Syariah', 'PDNBIDJ1'),
    ('Bank OKE', 'LMANIDJ1'),
    ('Bank Papua', 'PDIJIDJ1'),
    ('Bank Permata', 'BBBAIDJA'),
    ('Bank Permata Syariah', 'SYBBIDJ1'),
    ('Bank Resona Perdania', 'BPIAIDJA'),
    ('Bank Sahabat Sampoerna', 'SAHMIDJA'),
    ('Bank Sinarmas', 'SBJKIDJA'),
    ('Bank Sulselbar', 'PDWSIDJA'),
    ('Bank Sulselbar Syariah', 'SYWSIDJ1'),
    ('Bank Sulteng', 'PDWGIDJ1'),
    ('Bank Sultra', 'PDWRIDJ1'),
    ('Bank SulutGo', 'PDWUIDJ1'),
    ('Bank Sumbar (Bank Nagari)', 'PDSBIDJ1'),
    ('Bank Sumbar (Bank Nagari) Syariah', 'SYSBIDJ1'),
    ('Bank Sumitomo Mitsui Indonesia', 'SUNIIDJA'),
    ('Bank Sumsel Babel', 'BSSPIDSP'),
    ('Bank Sumsel Babel Syariah', 'SYSSIDJ1'),
    ('Bank Sumut', 'PDSUIDJ1'),
    ('Bank Sumut Unit Usaha Syariah', 'SYSUIDJ1'),
    ('Bank Syariah Indonesia', 'BSMDIDJA'),
    ('Bank Victoria International', 'VICTIDJ1'),
    ('Bank Victoria Syariah', 'SWAGIDJ1'),
    ('Bank Woori Saudara Indonesia 1906', 'BSDRIDJA'),
    ('Bank of America', 'BOFAID2X'),
    ('Bank of China (Hong Kong) Limited', 'BKCHIDJA'),
    ('Bank of India Indonesia', 'BKIDIDJA'),
    ('Bukopin Syariah', 'SDOBIDJ1'),
    ('CCB (China Construction Bank) Indonesia', 'MCORIDJA'),
    ('CIMB Niaga', 'BNIAIDJA'),
    ('CIMB Niaga Unit Usaha Syariah', 'SYNAIDJ1'),
    ('CITIBANK, N.A.', 'CITIIDJX'),
    ('CTBC (Chinatrust) Indonesia', 'CTCBIDJA'),
    ('DBS Indonesia', 'DBSBIDJA'),
    ('Deutsche Bank AG', 'DEUTIDJA'),
    ('Finnet Indonesia', 'FINTIDJ1'),
    ('HSBC Indonesia', 'HSBCIDJA'),
    ('ICBC Indonesia', 'ICBKIDJA'),
    ('Indonesia Eximbank', 'LPEIIDJ1'),
    ('J Trust Bank', 'CICTIDJA'),
    ('JPMorgan Chase Bank', 'CHASIDJX'),
    ('Jalin Pembayaran Elektronik', 'JPNAIDJ1'),
    ('Japan', 'JPNAIDJ1'),
    ('KEB Hana Bank Indonesia', 'HNBNIDJA'),
    ('KSEI', 'KSEIIDJ1'),
    ('LEMBAGA PENJAMIN SIMPANAN', 'BLPSIDJ1'),
    ('MUFG Bank, Ltd', 'BOTKIDJX'),
    ('Maybank Indonesia', 'IBBKIDJA'),
    ('Maybank Indonesia Unit Syariah', 'SYBKIDJ1'),
    ('Nobu (Nationalnobu) Bank', 'LFIBIDJ1'),
    ('OCBC NISP', 'NISPIDJA'),
    ('OCBC NISP Unit Syariah', 'SYONIDJ1'),
    ('PT . Bank Pembangunan Daerah Kalimantan Timur dan Kalimantan Utara', 'PDKTIDJ1'),
    ('PT ALLO BANK INDONESIA', 'HRDAIDJ1'),
    ('PT BANK ALADIN SYARIAH ,TBK', 'NETBIDJA'),
    ('PT BANK JAGO TBK UNIT USAHA SYARIAH', 'SYATIDJ1'),
    ('PT BANK JTRUST INDONESIA, TBK', 'CICTIDJA'),
    ('PT BPD JABAR DAN BANTEN', 'PDJBIDJA'),
    ('PT BPD NUSA TENGGARA TIMUR', 'PDNTIDJA'),
    ('PT Bank Digital BCA', 'BBLUIDJA'),
    ('PT Bank KB Bukopin', 'BBUKIDJA'),
    ('PT Bank Nano Syariah', 'NANOIDJ1'),
    ('PT Bank Seabank Indonesia', 'SSPIIDJA'),
    ('PT Krom Bank Indonesia Tbk', 'BUSTIDJ1'),
    ('PT PENYELESAIAN TRANSAKSI ELEKTRONIK NASIONAL', 'PTENIDJ1'),
    ('PT. BANK ICBC INDONESIA', 'ICBKIDJA'),
    ('PT. BANK NEO COMMERCE TBK.', 'YUDBIDJ1'),
    ('PT. BANK RAYA INDONESIA Tbk', 'AGTBIDJA'),
    ('PT. BANK SHINHAN INDONESIA', 'MEEKIDJ1'),
    ('PT. Bank Jago, Tbk', 'JAGBIDJA'),
    ('PT. KPEI-CCP-PUVA', 'KPEIIDJ2'),
    ('Panin Bank', 'PINBIDJA'),
    ('Panin Dubai Syariah Bank', 'ARFAIDJ1'),
    ('QNB Indonesia', 'AWANIDJA'),
    ('SBI Indonesia', 'IDMOIDJ1'),
    ('Standard Chartered Bank', 'SCBLIDJX'),
    ('UOB Indonesia', 'BBIJIDJA'),
)

# Short forms seen in pay files that the list spells differently.
_ALIASES = {
    "bsi": "BSMDIDJA", "bsi syariah": "BSMDIDJA",
    "hsbc": "HSBCIDJA", "maybank": "IBBKIDJA", "ocbc": "NISPIDJA", "uob": "BBIJIDJA",
    "dbs": "DBSBIDJA", "permata": "BBBAIDJA", "danamon": "BDINIDJA", "btn": "BTANIDJA",
    "mega": "MEGAIDJA", "panin": "PINBIDJA", "sinarmas": "SBJKIDJA", "jago": "JAGBIDJA",
    "sbi": "IDMOIDJ1", "cimb": "BNIAIDJA",
    "seabank": "SSPIIDJA", "sea bank": "SSPIIDJA",     # list: "PT Bank Seabank Indonesia"
}

# A branch written after the bank ("BSI KCP Tempo Paviliion", "BCA KC Sudirman"):
# Kantor Cabang (Pembantu / Utama), Cabang Pembantu. Cut only when the full
# name doesn't match, and only at one of these words.
_BRANCH = re.compile(r"\b(?:kcp|kcu|kc|capem|cabang|branch)\b.*$")

_DROP = {"bank", "pt", "tbk", "persero"}


def norm_bank_name(name: str) -> str:
    words = re.sub(r"[^a-z0-9]+", " ", (name or "").lower()).split()
    return " ".join(w for w in words if w not in _DROP)


def _index() -> dict:
    keys: dict = {}
    for name, code in MANDIRI_DOMESTIC_BANK_CODES:
        m = re.match(r"^(.*?)\((.*?)\)(.*)$", name)
        variants = {name} | ({m[1] + m[3], m[2] + m[3]} if m else set())
        for v in variants:
            if norm_bank_name(v):
                keys.setdefault(norm_bank_name(v), set()).add(code)
    for alias, code in _ALIASES.items():
        keys.setdefault(alias, set()).add(code)
    return {k: next(iter(v)) for k, v in keys.items() if len(v) == 1}   # ambiguous → dropped


_INDEX = _index()


def bank_code(name: str) -> str:
    """'Bank BCA' → 'CENAIDJA'; 'BCA Syariah' → 'SYCAIDJ1'; 'BSI KCP Tempo'
    → 'BSMDIDJA' (branch dropped); unknown → ''."""
    n = norm_bank_name(name)
    if n in _INDEX:
        return _INDEX[n]
    return _INDEX.get(_BRANCH.sub("", n).strip(), "")
