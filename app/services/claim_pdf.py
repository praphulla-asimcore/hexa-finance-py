"""A staff claim's receipts as one PDF: a Hexa cover page listing every
receipt line, then each receipt (PDFs page by page, photos one to a page).
It is the claim's document: shown to approvers and attached to the Zoho bill."""
import io
from xml.sax.saxutils import escape

from PIL import Image, ImageOps
from pypdf import PdfReader, PdfWriter
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer
from reportlab.pdfgen import canvas as rl_canvas

from app.services.pr_pdf import MUTED, S, _date, _details, _grid, _p, _section, _Pages


def _cover(claim: dict, receipts: list) -> bytes:
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=16 * mm, rightMargin=16 * mm, topMargin=29 * mm,
                            bottomMargin=20 * mm, title="Staff claim — receipts", author="Hexamatics Group · APEX")
    ccy = claim.get("currency", "")
    money = lambda n: f"{ccy} {float(n or 0):,.2f}"
    story = [Paragraph("Staff claim", S["ref"]), Spacer(1, 3),
             _p(f"{claim.get('vendor_name', '')} · {claim.get('entity_name') or claim.get('entity', '')}", "title")]
    story += _section("Claim", _details([
        ("Repaid to", claim.get("vendor_name", "")), ("Purchase request", claim.get("pr_reference") or "—"),
        ("What it was for", claim.get("business_purpose", "")), ("Prepared by", claim.get("prepared_by_name", "")),
        ("Receipts attached", ", ".join(r["name"] for r in receipts))]))
    rows = [[str(i), _date(l.get("receipt_date")), [_p(l.get("merchant") or ""), _p(l.get("what") or "", "cell_m")],
             _p(l.get("account_name") or "", "cell_m"), money(l.get("amount"))]
            for i, l in enumerate(claim.get("lines") or [], 1)]
    foot = [["", "", "", Paragraph("<b>Total claimed</b>", S["cell"]),
             Paragraph(f"<b>{escape(money(claim.get('gross_amount')))}</b>", S["num_b"])]]
    story += _section("Receipts", _grid(["#", "Date", "Paid to", "Account", "Amount"], rows,
                                        [8 * mm, 24 * mm, 70 * mm, 46 * mm, 30 * mm], right=(4,), foot=foot))
    ref = claim.get("pr_reference") or ""
    doc.build(story, canvasmaker=lambda *a, **k: _Pages(*a, ref=f"Against {ref}" if ref else "", heading="STAFF CLAIM", **k))
    return buf.getvalue()


def _image_page(data: bytes, name: str) -> bytes:
    """A receipt photo on an A4 page, turned upright and scaled to fit."""
    img = ImageOps.exif_transpose(Image.open(io.BytesIO(data))).convert("RGB")
    img.thumbnail((1800, 2400))
    jpg = io.BytesIO()
    img.save(jpg, "JPEG", quality=85)
    jpg.seek(0)
    buf = io.BytesIO()
    c = rl_canvas.Canvas(buf, pagesize=A4)
    w, h = A4
    box_w, box_h = w - 32 * mm, h - 40 * mm
    scale = min(box_w / img.width, box_h / img.height)
    from reportlab.lib.utils import ImageReader
    c.drawImage(ImageReader(jpg), (w - img.width * scale) / 2, 16 * mm + (box_h - img.height * scale) / 2,
                img.width * scale, img.height * scale)
    c.setFont("Helvetica", 8)
    c.setFillColor(MUTED)
    c.drawString(16 * mm, h - 14 * mm, name[:120])
    c.showPage()
    c.save()
    return buf.getvalue()


def build_claim_pdf(claim: dict, receipts: list) -> bytes:
    """receipts: [{data, name, mime}] → one PDF. Raises ValueError naming a
    receipt that can't be read."""
    out = PdfWriter()
    for page in PdfReader(io.BytesIO(_cover(claim, receipts))).pages:
        out.add_page(page)
    for r in receipts:
        try:
            if r["mime"] == "application/pdf":
                reader = PdfReader(io.BytesIO(r["data"]))
                if reader.is_encrypted:
                    reader.decrypt("")
                pages = reader.pages
            else:
                pages = PdfReader(io.BytesIO(_image_page(r["data"], r["name"]))).pages
            for page in pages:
                out.add_page(page)
        except Exception as e:
            raise ValueError(f"{r['name']} could not be read as a receipt ({type(e).__name__})") from e
    buf = io.BytesIO()
    out.write(buf)
    return buf.getvalue()
