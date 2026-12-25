"""A purchase request as a PDF: the Hexa-branded record a requester, approver
or auditor can file. Page 1 is the request, items, approvals, PO and bills;
the audit trail follows. Times are shown in the entity's own time zone."""
import io
import json
from datetime import datetime, timezone
from pathlib import Path
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.enums import TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfgen import canvas as rl_canvas
from reportlab.platypus import (KeepTogether, PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table,
                                TableStyle)

LOGO = Path(__file__).resolve().parents[2] / "hexa-logo.png"
LOGO_RATIO = 110 / 477                      # height / width of hexa-logo.png

INK = colors.HexColor("#0F172A")
BODY = colors.HexColor("#334155")
MUTED = colors.HexColor("#64748B")
FAINT = colors.HexColor("#94A3B8")
LINE = colors.HexColor("#E2E8F0")
SOFT = colors.HexColor("#F8FAFC")
HEAD = colors.HexColor("#F1F5F9")
MAGENTA = colors.HexColor("#D9168C")
VIOLET = colors.HexColor("#5B21D6")
TONES = {   # status pill: background, text
    "good": (colors.HexColor("#DCFCE7"), colors.HexColor("#166534")),
    "wait": (colors.HexColor("#FEF3C7"), colors.HexColor("#92400E")),
    "bad": (colors.HexColor("#FEE2E2"), colors.HexColor("#991B1B")),
    "none": (colors.HexColor("#F1F5F9"), colors.HexColor("#475569")),
}
STATUS = {"pending_review": ("Waiting for review", "wait"), "pending_approval": ("Waiting for 1st approval", "wait"),
          "pending_final": ("Waiting for finance approval", "wait"), "approved": ("Approved", "good"),
          "po_failed": ("Approved · PO not issued", "wait"), "po_issued": ("Approved · PO issued", "good"),
          "closed": ("Approved · PO closed", "good"), "rejected": ("Rejected", "bad"),
          "cancelled": ("Cancelled", "none"), "deleted": ("Deleted", "bad")}
TZ_LABELS = {"Asia/Kuala_Lumpur": ("MYT", "Malaysia time"), "Asia/Singapore": ("SGT", "Singapore time"),
             "Asia/Manila": ("PHT", "Philippine time"), "Asia/Jakarta": ("WIB", "Jakarta time"),
             "Asia/Kathmandu": ("NPT", "Nepal time"), "Asia/Yangon": ("MMT", "Myanmar time")}
EVENTS = {"PR_SUBMITTED": "Submitted", "PR_REVIEWER_APPROVED": "Reviewer approved",
          "PR_APPROVER_APPROVED": "1st approver approved", "PR_FINANCE_APPROVED": "Finance approved",
          "PR_FINAL_APPROVED": "Final approval", "PR_REJECTED": "Rejected", "PR_CANCELLED": "Cancelled",
          "PR_APPROVAL_EMAIL_SENT": "Approval email sent", "PR_APPROVAL_EMAIL_FAILED": "Approval email failed",
          "PR_VENDOR_CHOSEN": "Vendor chosen", "PR_ZOHO_PO_CREATED": "PO created in Zoho",
          "PR_ZOHO_PO_ISSUED": "PO issued in Zoho", "PR_ZOHO_PO_FAILED": "Zoho PO failed",
          "PR_ZOHO_PO_OPEN_FAILED": "Zoho PO not marked issued", "PR_ZOHO_QUOTE_ATTACHED": "Quotation attached to PO",
          "PR_ZOHO_QUOTE_ATTACH_FAILED": "Quotation not attached to PO", "PR_CLOSED": "PO closed",
          "PR_REOPENED": "Reopened", "PR_DELETED": "Deleted", "PR_OUTCOME_EMAIL_FAILED": "Outcome email failed"}
DETAIL_KEYS = {"poNumber": "PO", "poId": "Zoho PO id", "file": "File", "total": "Total", "currency": "Currency",
               "quotes": "Quotations", "quotesRequired": "Required", "route": "Route", "comment": "Comment",
               "error": "Error", "reason": "Reason", "role": "Step", "to": "To", "needsFinal": "Final approval"}

W = 178 * mm          # content width: A4 less 16 mm margins


def _st(name, size=9, color=BODY, bold=False, lead=None, align=0, space=0):
    return ParagraphStyle(name, fontName="Helvetica-Bold" if bold else "Helvetica", fontSize=size,
                          leading=lead or size * 1.35, textColor=color, alignment=align, spaceAfter=space)


S = {"eyebrow": _st("eyebrow", 7.5, MUTED, True), "ref": _st("ref", 20, INK, True, 24),
     "title": _st("title", 11, BODY, lead=15), "h": _st("h", 10.5, INK, True, space=0),
     "label": _st("label", 8, MUTED), "value": _st("value", 9, INK, lead=12.5),
     "kpi_l": _st("kpi_l", 7, MUTED, True), "kpi_v": _st("kpi_v", 11, INK, True, 14),
     "kpi_s": _st("kpi_s", 7.5, MUTED), "cell": _st("cell", 8.5, INK, lead=11),
     "cell_m": _st("cell_m", 8, MUTED, lead=10.5), "num": _st("num", 8.5, INK, lead=11, align=TA_RIGHT),
     "num_b": _st("num_b", 9.5, INK, True, 12, align=TA_RIGHT), "th": _st("th", 7.5, MUTED, True),
     "th_r": _st("th_r", 7.5, MUTED, True, align=TA_RIGHT), "small": _st("small", 7.5, MUTED, lead=10)}


def _p(text, style="cell"):
    return Paragraph(escape(str(text if text is not None else "")).replace("\n", "<br/>"), S[style])


class _Clock:
    """UTC timestamps → the entity's local time."""

    def __init__(self, tz_name: str | None):
        from zoneinfo import ZoneInfo
        self.tz = ZoneInfo(tz_name) if tz_name else timezone.utc
        self.abbr, self.name = TZ_LABELS.get(tz_name or "", ("UTC", "UTC"))

    def at(self, v, with_zone=False) -> str:
        if not v:
            return ""
        try:
            d = v if isinstance(v, datetime) else datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        except ValueError:
            return str(v)[:16]
        d = (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).astimezone(self.tz)
        return d.strftime("%d %b %Y, %H:%M") + (f" {self.abbr}" if with_zone else "")


def _date(v) -> str:
    try:
        return datetime.fromisoformat(str(v)[:10]).strftime("%d %b %Y") if v else ""
    except ValueError:
        return str(v)


class _Pages(rl_canvas.Canvas):
    """Draws the header and footer on every page, with "Page x of y"."""

    def __init__(self, *a, ref="", generated="", heading="PURCHASE REQUEST", **k):
        super().__init__(*a, **k)
        self._saved, self._ref, self._generated, self._heading = [], ref, generated, heading

    def showPage(self):
        self._saved.append(dict(self.__dict__))
        self._startPage()

    def save(self):
        total = len(self._saved)
        for state in self._saved:
            self.__dict__.update(state)
            self._chrome(total)
            super().showPage()
        super().save()

    def _chrome(self, total):
        w, h = A4
        if LOGO.exists():
            lw = 30 * mm
            self.drawImage(str(LOGO), 16 * mm, h - 19 * mm, lw, lw * LOGO_RATIO, mask="auto")
        self.setFont("Helvetica-Bold", 8)
        self.setFillColor(INK)
        self.drawRightString(w - 16 * mm, h - 14 * mm, self._heading)
        self.setFont("Helvetica", 8)
        self.setFillColor(MUTED)
        self.drawRightString(w - 16 * mm, h - 18 * mm, self._ref)
        # brand rule: magenta into violet
        y = h - 23 * mm
        for i in range(60):
            t = i / 59
            self.setStrokeColor(colors.Color(MAGENTA.red + (VIOLET.red - MAGENTA.red) * t,
                                             MAGENTA.green + (VIOLET.green - MAGENTA.green) * t,
                                             MAGENTA.blue + (VIOLET.blue - MAGENTA.blue) * t))
            self.setLineWidth(1.2)
            x0 = 16 * mm + W * i / 60
            self.line(x0, y, x0 + W / 60 + 0.3, y)
        self.setStrokeColor(LINE)
        self.setLineWidth(0.5)
        self.line(16 * mm, 14 * mm, w - 16 * mm, 14 * mm)
        self.setFont("Helvetica", 7)
        self.setFillColor(FAINT)
        self.drawString(16 * mm, 10 * mm, "  ·  ".join(x for x in ("Hexamatics Group", "APEX read-only record",
                                                                 self._generated) if x))
        self.drawRightString(w - 16 * mm, 10 * mm, f"Page {self._pageNumber} of {total}")


def _section(title, *flow):
    head = Table([[Paragraph(escape(title), S["h"])]], colWidths=[W])
    head.setStyle(TableStyle([("LINEBELOW", (0, 0), (-1, -1), 0.8, INK), ("LEFTPADDING", (0, 0), (-1, -1), 0),
                              ("BOTTOMPADDING", (0, 0), (-1, -1), 5), ("TOPPADDING", (0, 0), (-1, -1), 0)]))
    return [Spacer(1, 13), KeepTogether([head, Spacer(1, 4), flow[0]]), *flow[1:]]


def _details(rows):
    t = Table([[_p(k, "label"), v if not isinstance(v, str) else _p(v, "value")] for k, v in rows],
              colWidths=[40 * mm, W - 40 * mm])
    t.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("LINEBELOW", (0, 0), (-1, -2), 0.4, LINE),
                           ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 6),
                           ("TOPPADDING", (0, 0), (-1, -1), 4.5), ("BOTTOMPADDING", (0, 0), (-1, -1), 4.5)]))
    return t


def _grid(head, rows, widths, right=(), foot=None, extra=None):
    """A table with a soft header, hairlines and right-aligned number columns."""
    hdr = [_p(h, "th_r" if i in right else "th") for i, h in enumerate(head)]
    body = [[c if not isinstance(c, str) else _p(c, "num" if i in right else "cell") for i, c in enumerate(r)] for r in rows]
    t = Table([hdr] + body + (foot or []), colWidths=widths, repeatRows=1)
    st = [("BACKGROUND", (0, 0), (-1, 0), HEAD), ("VALIGN", (0, 0), (-1, -1), "TOP"),
          ("LINEBELOW", (0, 0), (-1, len(body)), 0.4, LINE),
          ("TOPPADDING", (0, 0), (-1, -1), 4.5), ("BOTTOMPADDING", (0, 0), (-1, -1), 4.5),
          ("LEFTPADDING", (0, 0), (-1, -1), 6), ("RIGHTPADDING", (0, 0), (-1, -1), 6)] + list(extra or [])
    if foot:
        st += [("TOPPADDING", (0, len(body) + 1), (-1, -1), 3), ("BOTTOMPADDING", (0, len(body) + 1), (-1, -1), 3),
               ("LINEABOVE", (0, -1), (-1, -1), 0.8, INK), ("TOPPADDING", (0, -1), (-1, -1), 6)]
    t.setStyle(TableStyle(st))
    return t


def _pill(text, tone):
    bg, fg = TONES[tone]
    t = Table([[text]], hAlign="RIGHT")
    t.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), bg), ("ROUNDEDCORNERS", [8, 8, 8, 8]),
                           ("FONTNAME", (0, 0), (-1, -1), "Helvetica-Bold"), ("FONTSIZE", (0, 0), (-1, -1), 8.5),
                           ("TEXTCOLOR", (0, 0), (-1, -1), fg),
                           ("LEFTPADDING", (0, 0), (-1, -1), 9), ("RIGHTPADDING", (0, 0), (-1, -1), 9),
                           ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 5)]))
    return t


def _detail_text(meta) -> str:
    if not meta:
        return ""
    if not isinstance(meta, dict):
        return str(meta)
    parts = []
    for k, v in meta.items():
        if v in (None, "", [], {}):
            continue
        if isinstance(v, (dict, list)):
            v = json.dumps(v, default=str)
        parts.append(f"{DETAIL_KEYS.get(k, k)}: {v}")
    return " · ".join(parts)[:400]


def build_pr_pdf(pr: dict, route: list, bills: list, billed: float, left: float, logs: list, *,
                 fund_label: str = "", base_currency: str = "", bill_labels: dict | None = None,
                 tz_name: str | None = None) -> bytes:
    clock = _Clock(tz_name)
    ccy = pr.get("currency", "")
    money = lambda n, c=None: f"{c or ccy} {float(n or 0):,.2f}"
    status = str(pr.get("status") or "")
    status_text, tone = STATUS.get(status, (status.replace("_", " ").capitalize(), "none"))
    if pr.get("payment_mode") == "claim" and status in ("approved", "closed"):
        status_text = "Approved · for staff claims" if status == "approved" else "Approved · closed"
    ref = pr.get("reference", "")

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=16 * mm, rightMargin=16 * mm, topMargin=29 * mm,
                            bottomMargin=20 * mm, title=f"{ref} — Purchase Request", author="Hexamatics Group · APEX")
    story = []

    # ── Title ──
    title = Table([[[Paragraph(escape(ref), S["ref"]), Spacer(1, 3), _p(pr.get("title", ""), "title")],
                    _pill(status_text, tone)]],
                  colWidths=[W - 60 * mm, 60 * mm])
    title.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("ALIGN", (1, 0), (1, 0), "RIGHT"),
                               ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0)]))
    story += [title, Spacer(1, 10)]

    # ── Key figures ──
    total_sub = f"≈ {money(pr.get('total_base'), base_currency)}" if pr.get("exchange_rate") and pr.get("total_base") else \
        (f"incl. tax {money(pr.get('tax_total'))}" if pr.get("tax_total") else "")
    po = pr.get("zoho_po_number") or "Not issued yet"
    kpis = [("ENTITY", pr.get("entity") or "", pr.get("entity_name") or ""),
            ("ESTIMATED TOTAL", money(pr.get("total_amount")), total_sub),
            ("NEEDED BY", _date(pr.get("needed_by")), ""),
            ("PURCHASE ORDER", po, f"Left: {money(left)}" if pr.get("zoho_po_number") else "")]
    cells = [[Paragraph(k, S["kpi_l"]), Spacer(1, 3), _p(v, "kpi_v"), _p(s, "kpi_s")] for k, v, s in kpis]
    strip = Table([cells], colWidths=[W / 4] * 4)
    strip.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), SOFT), ("BOX", (0, 0), (-1, -1), 0.5, LINE),
                               ("LINEAFTER", (0, 0), (-2, -1), 0.5, LINE), ("VALIGN", (0, 0), (-1, -1), "TOP"),
                               ("LEFTPADDING", (0, 0), (-1, -1), 9), ("TOPPADDING", (0, 0), (-1, -1), 8),
                               ("BOTTOMPADDING", (0, 0), (-1, -1), 8)]))
    story.append(strip)

    # ── Request ──
    claim_pr = pr.get("payment_mode") == "claim"
    rows = [("Paid by", "The employee, repaid by staff claims (no purchase order)") if claim_pr
            else ("Vendor", pr.get("vendor_name") or "Not chosen yet"), ("Fund type", fund_label or pr.get("fund_type", ""))]
    if pr.get("department"):
        rows.append(("Department", pr["department"]))
    rows.append(("Justification", pr.get("business_purpose", "")))
    if pr.get("exchange_rate"):
        rows.append(("Exchange rate", f"1 {ccy} = {pr['exchange_rate']} {base_currency}"))
    if pr.get("tags"):
        rows.append(("Reporting tags", " · ".join(f"{t['tag_name']}: {t['option_name']}" for t in pr["tags"])))
    docs = ", ".join(d.get("name", "") for d in pr.get("documents") or []) or "None attached"
    if pr.get("quotes_required"):
        docs += f"  (policy: {pr['quotes_required']} required)"
    rows.append(("Quotations", docs))
    if pr.get("single_source_reason"):
        rows.append(("Single-source reason", pr["single_source_reason"]))
    story += _section("Request", _details(rows))

    # ── Items ──
    items = []
    for i, l in enumerate(pr.get("lines") or [], 1):
        tax = f"{l['tax_name']}\n{money(l.get('tax_amount'))}" if l.get("tax_name") else "—"
        items.append([str(i), [_p(l.get("description") or ""), _p(l.get("account_name") or "", "cell_m")],
                      f"{float(l.get('quantity') or 0):g}", f"{float(l.get('rate') or 0):,.2f}", _p(tax, "cell_m"),
                      money(l.get("amount"))])
    sub = sum(float(l.get("amount") or 0) for l in pr.get("lines") or [])
    blank = ["", "", "", ""]
    foot = [blank + [_p("Subtotal", "cell_m"), _p(money(sub), "num")],
            blank + [_p("Tax", "cell_m"), _p(money(pr.get("tax_total")), "num")],
            blank + [Paragraph("<b>Total</b>", S["cell"]), Paragraph(f"<b>{escape(money(pr.get('total_amount')))}</b>", S["num_b"])]]
    story += _section("Items", _grid(["#", "Item and account", "Qty", "Unit price", "Tax", "Amount"], items,
                                     [8 * mm, 78 * mm, 14 * mm, 24 * mm, 26 * mm, 28 * mm], right=(2, 3, 5), foot=foot))

    # ── Approvals ──
    def ip_of(*events):
        """IP address of the latest of these audit events (where the decision was made)."""
        hits = [e for e in logs if e.get("event_type") in events and e.get("ip_address")]
        return _p(hits[-1]["ip_address"], "cell_m") if hits else _p("—", "cell_m")

    decided = {"done": ("Approved", "good"), "current": ("Waiting", "wait"), "rejected": ("Rejected", "bad"),
               "cancelled": ("Cancelled", "none")}
    appr = [["Requested", [_p(pr.get("prepared_by_name", "")), _p(pr.get("prepared_by_email", ""), "cell_m")],
             _tone_text("Submitted", "good"), clock.at(pr.get("created_at")), ip_of("PR_SUBMITTED")]]
    if route:
        for st in route:
            text, t = decided.get(st.get("state"), ("Not reached", "none"))
            done = st.get("state") == "done"
            appr.append([st.get("label", ""), st.get("who") or "—", _tone_text(text, t),
                         clock.at(st.get("at")) if done else "",
                         ip_of(f"PR_{str(st.get('step', '')).upper()}_APPROVED") if done else ""])
    else:
        for label, name, at, ev in (("Reviewer", "reviewer_name", "reviewed_at", "PR_REVIEWER_APPROVED"),
                                    ("1st approver", "first_approver_name", "first_approved_at", "PR_APPROVER_APPROVED"),
                                    ("Final approval", "final_approver_name", "approved_at", "PR_FINAL_APPROVED")):
            if pr.get(name):
                appr.append([label, pr[name], _tone_text("Approved", "good"), clock.at(pr.get(at)), ip_of(ev)])
    if pr.get("rejection_reason"):
        appr.append(["Rejected", _p(pr["rejection_reason"]), _tone_text("Rejected", "bad"), clock.at(pr.get("rejected_at")),
                     ip_of("PR_REJECTED")])
    if pr.get("zoho_po_number") or pr.get("po_issued_by"):
        appr.append(["Purchase order", [_p(pr.get("zoho_po_number") or "—"), _p(f"Issued by {pr.get('po_issued_by') or '—'}", "cell_m")],
                     _tone_text("Issued in Zoho", "good"), clock.at(pr.get("po_issued_at")), ""])
    if pr.get("close_reason"):
        appr.append(["Closed", pr["close_reason"], _tone_text("Closed", "none"), "", ip_of("PR_CLOSED")])
    story += _section("Approvals", _grid(["Step", "Person", "Decision", f"Date and time ({clock.abbr})", "IP address"], appr,
                                         [30 * mm, 54 * mm, 30 * mm, 36 * mm, 28 * mm]))

    # ── Bills against the PO ──
    if claim_pr and (bills or status in ("approved", "closed")):
        crows = [[b.get("reference", ""), b.get("vendor_name") or "",
                  (bill_labels or {}).get(b.get("status"), (str(b.get("status", "")).replace("_", " ").capitalize(),))[0],
                  b.get("zoho_bill_number") or "—", money(b.get("gross_amount") or b.get("total_amount"), b.get("currency"))]
                 for b in bills]
        blank3 = ["", "", ""]
        foot = [blank3 + [_p("Approved budget", "cell_m"), _p(money(pr.get("total_amount")), "num")],
                blank3 + [_p("Claimed so far", "cell_m"), _p(money(billed), "num")],
                blank3 + [_p("Left on the PR", "cell"), Paragraph(f"<b>{escape(money(left))}</b>", S["num_b"])]]
        span = None
        if not crows:
            crows, span = [[_p("No staff claims raised against this PR yet", "cell_m"), "", "", "", ""]], [("SPAN", (0, 1), (-1, 1))]
        story += _section("Staff claims against this PR", _grid(["Claim", "Repaid to", "Status", "Zoho bill", "Amount"], crows,
                                                                [36 * mm, 38 * mm, 40 * mm, 30 * mm, 34 * mm], right=(4,),
                                                                foot=foot, extra=span))
    elif bills or status in ("po_issued", "closed"):
        labels = bill_labels or {}
        brows = [[b.get("reference", ""), b.get("invoice_number") or "",
                  labels.get(b.get("status"), (str(b.get("status", "")).replace("_", " ").capitalize(),))[0],
                  b.get("zoho_bill_number") or "—", money(b.get("gross_amount") or b.get("total_amount"), b.get("currency"))]
                 for b in bills]
        blank3 = ["", "", ""]
        foot = [blank3 + [_p("PO total", "cell_m"), _p(money(pr.get("total_amount")), "num")],
                blank3 + [_p("Billed so far", "cell_m"), _p(money(billed), "num")],
                blank3 + [_p("Left on the PO", "cell"), Paragraph(f"<b>{escape(money(left))}</b>", S["num_b"])]]
        span = None
        if not brows:
            brows, span = [[_p("No bills raised against this PO yet", "cell_m"), "", "", "", ""]], [("SPAN", (0, 1), (-1, 1))]
        story += _section("Bills against this PO", _grid(["Bill", "Vendor invoice", "Status", "Zoho bill", "Amount"], brows,
                                                         [36 * mm, 38 * mm, 40 * mm, 30 * mm, 34 * mm], right=(4,), foot=foot,
                                                         extra=span))

    # ── Audit trail ──
    story.append(PageBreak())
    trail = [[clock.at(e.get("created_at")), EVENTS.get(e.get("event_type", ""), str(e.get("event_type", "")).replace("_", " ").capitalize()),
              [_p(e.get("performed_by") or "System")] + ([_p(f"IP {e['ip_address']}", "small")] if e.get("ip_address") else []),
              _p(_detail_text(e.get("metadata")), "small")] for e in logs]
    head = Table([[[Paragraph("AUDIT TRAIL", S["eyebrow"]), Spacer(1, 3), Paragraph(escape(ref), S["ref"]), Spacer(1, 4),
                    _p(f"{len(logs)} events, oldest first. Times in {clock.name} ({clock.abbr}).", "cell_m")]]], colWidths=[W])
    head.setStyle(TableStyle([("LEFTPADDING", (0, 0), (-1, -1), 0), ("TOPPADDING", (0, 0), (-1, -1), 0)]))
    story += [head, Spacer(1, 10),
              _grid(["Date and time", "Event", "By", "Details"], trail or [["", _p("No events recorded", "cell_m"), "", ""]],
                    [32 * mm, 42 * mm, 36 * mm, 68 * mm])]

    generated = "Generated " + clock.at(datetime.now(timezone.utc), with_zone=True)
    doc.build(story, canvasmaker=lambda *a, **k: _Pages(*a, ref=ref, generated=generated, **k))
    return buf.getvalue()


def _tone_text(text, tone):
    return Paragraph(f"<b>{escape(text)}</b>", _st("tone", 8.5, TONES[tone][1]))
