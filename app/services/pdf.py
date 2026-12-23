import io
from datetime import datetime
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from reportlab.lib import colors
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.platypus import (
    SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, PageBreak
)
from app.services.currency import fmt_currency

BRAND = colors.HexColor("#6366f1")
MUTED = colors.HexColor("#64748b")
DARK = colors.HexColor("#0f172a")
SUCCESS = colors.HexColor("#166534")
LIGHT_BG = colors.HexColor("#f8fafc")
BORDER = colors.HexColor("#e2e8f0")
STRIPE = colors.HexColor("#f1f5f9")


def _styles():
    base = getSampleStyleSheet()
    return {
        "h1": ParagraphStyle("h1", fontSize=18, textColor=BRAND, fontName="Helvetica-Bold", spaceAfter=4),
        "h2": ParagraphStyle("h2", fontSize=13, textColor=DARK, fontName="Helvetica-Bold", spaceAfter=2),
        "h3": ParagraphStyle("h3", fontSize=10, textColor=BRAND, fontName="Helvetica-Bold", spaceBefore=8, spaceAfter=4, textTransform="uppercase"),
        "meta": ParagraphStyle("meta", fontSize=9, textColor=MUTED, spaceAfter=2),
        "body": ParagraphStyle("body", fontSize=9, textColor=DARK, spaceAfter=2),
        "small": ParagraphStyle("small", fontSize=7, textColor=MUTED),
        "mono": ParagraphStyle("mono", fontSize=7, fontName="Courier", textColor=MUTED),
        "flag": ParagraphStyle("flag", fontSize=9, textColor=colors.HexColor("#991b1b"), spaceAfter=2),
        "ok": ParagraphStyle("ok", fontSize=9, textColor=SUCCESS, spaceAfter=2),
    }


def _fmt_rm(n) -> str:
    """MYR-only fallback for call sites with no case/currency context."""
    return fmt_currency(n, "MYR")


def _kv_table(rows: list[tuple[str, str]]) -> Table:
    data = [[Paragraph(k, ParagraphStyle("k", fontSize=9, textColor=MUTED, fontName="Helvetica")),
             Paragraph(str(v), ParagraphStyle("v", fontSize=9, textColor=DARK, fontName="Helvetica-Bold"))]
            for k, v in rows]
    t = Table(data, colWidths=[50*mm, 110*mm])
    t.setStyle(TableStyle([
        ("ROWBACKGROUNDS", (0, 0), (-1, -1), [colors.white, LIGHT_BG]),
        ("LINEBELOW", (0, 0), (-1, -1), 0.3, BORDER),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ("LEFTPADDING", (0, 0), (-1, -1), 4),
    ]))
    return t


def build_check_report_pdf(kase: dict) -> bytes:
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=20*mm, rightMargin=20*mm, topMargin=20*mm, bottomMargin=20*mm)
    s = _styles()
    story = []
    check = kase.get("check_data") or {}
    _fmt_rm = lambda n: fmt_currency(n, check.get("currency", "MYR"))
    entities = (kase.get("parsed_data") or {}).get("entities", [])

    # Header
    story += [
        Paragraph("Hexamatics Finance", s["h1"]),
        Paragraph("Payroll Check Report", s["h2"]),
        Paragraph(f"Ref: {kase.get('reference')}  ·  Generated: {datetime.utcnow().isoformat()}", s["meta"]),
        Spacer(1, 6),
    ]

    # Case details
    story.append(Paragraph("CASE DETAILS", s["h3"]))
    story.append(_kv_table([
        ("Reference", kase.get("reference", "—")),
        ("Type", kase.get("type", "—")),
        ("Entity", kase.get("entity_name") or kase.get("entity", "—")),
        ("Period", kase.get("period", "—")),
        ("Payment Date", kase.get("payment_date") or "—"),
        ("Uploaded by", kase.get("uploaded_by_name", "—")),
        ("Upload Timestamp", str(kase.get("uploaded_at", "—"))),
        ("File Hash (SHA-256)", (kase.get("original_file_hash") or "—")[:40] + "…"),
    ]))
    story.append(Spacer(1, 8))

    # Summary
    story.append(Paragraph("PAYROLL SUMMARY", s["h3"]))
    story.append(_kv_table([
        ("Consultants", str(check.get("consultantCount", "—"))),
        ("Gross Payroll", _fmt_rm(check.get("grossPayrollTotal"))),
        ("Net Salary Total", _fmt_rm(check.get("netSalaryTotal"))),
        ("Total CTC (Hexa)", _fmt_rm(check.get("ctcTotal"))),
    ]))
    story.append(Spacer(1, 8))

    # Statutory
    statutory = check.get("statutory") or {}
    if statutory:
        story.append(Paragraph("STATUTORY BREAKDOWN", s["h3"]))
        my_labels = {"epf": "EPF (Employer)", "eis": "EIS (Employer)", "socso": "SOCSO (Employer)",
                     "hrdf": "HRDF", "mtd": "MTD / PCB"}
        if set(statutory) <= set(my_labels):
            rows = [(lbl, _fmt_rm(statutory.get(k))) for k, lbl in my_labels.items()]
        else:   # other countries: their own keys (e.g. SG cpf/sdl/shg, PH sss/philhealth)
            rows = [(k.upper(), _fmt_rm(v)) for k, v in statutory.items()]
        story.append(_kv_table(rows))
        story.append(Spacer(1, 8))

    # Flags
    flag_count = check.get("flagCount", 0)
    story.append(Paragraph(f"EXCEPTIONS ({flag_count} FLAGS)", s["h3"]))
    if flag_count == 0:
        story.append(Paragraph("✓ No exceptions — all checks passed.", s["ok"]))
    else:
        for f in check.get("flags", []):
            line = f"⚠ {f['code']}"
            if f.get("employee"):
                line += f" — {f['employee']}"
            if f.get("entity"):
                line += f" ({f['entity']})"
            if f.get("diff"):
                line += f"  Δ {_fmt_rm(f['diff'])}"
            story.append(Paragraph(line, s["flag"]))
    story.append(Spacer(1, 8))

    # Approval stamps
    story.append(Paragraph("APPROVAL STAMPS", s["h3"]))
    cert = kase.get("check_approval_cert") or {}
    pay_cert = kase.get("payment_approval_cert") or {}
    story.append(_kv_table([
        ("Check Reviewer", kase.get("check_reviewer_name") or "—"),
        ("Reviewer Approved", str(kase.get("check_reviewer_approved_at") or "—")),
        ("Final Approver", kase.get("check_final_approver_name") or "—"),
        ("Final Approved", str(kase.get("check_approved_at") or "—")),
        ("Approval Stamp", cert.get("stamp", "—")[:80] if cert.get("stamp") else "—"),
        ("Payment Approved by", kase.get("payment_approved_by") or "—"),
        ("Payment Approved at", str(kase.get("payment_approved_at") or "—")),
        ("Payment Stamp", pay_cert.get("stamp", "—")[:80] if pay_cert.get("stamp") else "—"),
    ]))

    # Consultant detail table (new page)
    story.append(PageBreak())
    story += [
        Paragraph("Hexamatics Finance", s["h1"]),
        Paragraph("Consultant Detail List", s["h2"]),
        Paragraph(f"Ref: {kase.get('reference')}", s["meta"]),
        Spacer(1, 6),
    ]

    col_headers = ["#", "Emp ID", "Name", "Entity", "Gross", "Net", "CTC", "EPF", "MTD"]
    col_widths = [8*mm, 16*mm, 42*mm, 30*mm, 22*mm, 22*mm, 22*mm, 22*mm, 22*mm]
    table_data = [col_headers]
    row_num = 1
    for ent in entities:
        for emp in ent.get("employees", []):
            table_data.append([
                str(row_num),
                emp.get("employeeId", ""),
                emp.get("name", "")[:22],
                ent.get("sheetName", "")[:14],
                _fmt_rm(emp.get("grossSalary")),
                _fmt_rm(emp.get("netSalary")),
                _fmt_rm(emp.get("ctcHexa")),
                _fmt_rm(emp.get("epfEmployer")),
                _fmt_rm(emp.get("mtd")),
            ])
            row_num += 1

    emp_table = Table(table_data, colWidths=col_widths, repeatRows=1)
    emp_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), BRAND),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), 7),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, STRIPE]),
        ("LINEBELOW", (0, 0), (-1, -1), 0.3, BORDER),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ("LEFTPADDING", (0, 0), (-1, -1), 3),
        ("ALIGN", (4, 0), (-1, -1), "RIGHT"),
    ]))
    story.append(emp_table)

    story.append(Spacer(1, 6))
    story.append(Paragraph(
        f"TOTAL  {_fmt_rm(check.get('grossPayrollTotal'))} gross  |  "
        f"{_fmt_rm(check.get('netSalaryTotal'))} net  |  {_fmt_rm(check.get('ctcTotal'))} CTC",
        ParagraphStyle("tot", fontSize=9, textColor=BRAND, fontName="Helvetica-Bold"),
    ))

    doc.build(story)
    return buf.getvalue()


def build_audit_package_pdf(kase: dict, logs: list[dict]) -> bytes:
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=20*mm, rightMargin=20*mm, topMargin=20*mm, bottomMargin=20*mm)
    s = _styles()
    story = []
    check = kase.get("check_data") or {}
    _fmt_rm = lambda n: fmt_currency(n, check.get("currency", "MYR"))

    story += [
        Paragraph("Hexamatics Finance", s["h1"]),
        Paragraph(f"Audit Package — {kase.get('reference')}", s["h2"]),
        Paragraph(f"Retention: 7 years  ·  Read-only  ·  {datetime.utcnow().isoformat()}", s["meta"]),
        Spacer(1, 8),
    ]

    story.append(Paragraph("CASE OVERVIEW", s["h3"]))
    story.append(_kv_table([
        ("Reference", kase.get("reference", "—")),
        ("Type", kase.get("type", "—")),
        ("Entity", kase.get("entity_name") or kase.get("entity", "—")),
        ("Period", kase.get("period", "—")),
        ("Payment Date", kase.get("payment_date") or "—"),
        ("Status", kase.get("status", "—")),
        ("Consultants", str(check.get("consultantCount", "—"))),
        ("Total CTC", _fmt_rm(check.get("ctcTotal"))),
    ]))
    story.append(Spacer(1, 8))

    # Document registry
    story.append(Paragraph("DOCUMENT REGISTRY", s["h3"]))
    doc_rows = [["#", "Document", "Detail", "Stamp / Hash"]]
    docs = [
        ("1", "Original File", kase.get("original_file_name") or "—", (kase.get("original_file_hash") or "")[:32] + "…"),
        ("2", "Check File", str(kase.get("check_generated_at") or "—"), f"Flags: {check.get('flagCount', 0)}"),
        ("3", "Check Approval Cert", str(kase.get("check_approved_at") or "—"), (kase.get("check_approval_cert") or {}).get("stamp", "")[:60]),
        ("4", "RCGEN2 Macro Workbook", kase.get("bank_file_name") or "—", (kase.get("bank_file_hash") or "")[:32] + "…"),
        ("5", "RCgen TXT", kase.get("bank_receipt_name") or "Generated by maker (RCGEN2 → Generate)", ""),
        ("6", "Payment Approval Cert", str(kase.get("payment_approved_at") or "—"), (kase.get("payment_approval_cert") or {}).get("stamp", "")[:60]),
        ("7", "Zoho Journal", ((kase.get("zoho_journal_ids") or [None])[0] or "—"), str(kase.get("zoho_posted_at") or "")),
        ("8", "Audit Log", f"{len(logs)} events", ""),
    ]
    for num, name, detail, stamp in docs:
        doc_rows.append([num, name, detail[:40], stamp[:40]])

    reg_table = Table(doc_rows, colWidths=[8*mm, 45*mm, 70*mm, 55*mm], repeatRows=1)
    reg_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), BRAND),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), 7),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, STRIPE]),
        ("LINEBELOW", (0, 0), (-1, -1), 0.3, BORDER),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ("LEFTPADDING", (0, 0), (-1, -1), 3),
    ]))
    story.append(reg_table)

    # Audit log (new page)
    story.append(PageBreak())
    story += [
        Paragraph("Hexamatics Finance", s["h1"]),
        Paragraph("Immutable Audit Log", s["h2"]),
        Paragraph(f"Ref: {kase.get('reference')}  ·  {len(logs)} events", s["meta"]),
        Spacer(1, 6),
    ]

    log_data = [["Event Type", "Performed By", "Date-Time", "IP"]]
    for lg in logs:
        log_data.append([
            lg.get("event_type", ""),
            lg.get("performed_by") or "System",
            str(lg.get("created_at") or "")[:19],
            lg.get("ip_address") or "",
        ])

    log_table = Table(log_data, colWidths=[48*mm, 40*mm, 48*mm, 28*mm], repeatRows=1)
    log_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), BRAND),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), 7),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, STRIPE]),
        ("LINEBELOW", (0, 0), (-1, -1), 0.3, BORDER),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ("LEFTPADDING", (0, 0), (-1, -1), 3),
    ]))
    story.append(log_table)

    doc.build(story)
    return buf.getvalue()


# ─── AP (vendor bills) ────────────────────────────────────────────────────────

def _grid(rows: list, widths: list) -> Table:
    t = Table(rows, colWidths=widths, repeatRows=1)
    t.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), BRAND), ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"), ("FONTSIZE", (0, 0), (-1, -1), 7),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, STRIPE]),
        ("LINEBELOW", (0, 0), (-1, -1), 0.3, BORDER), ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING", (0, 0), (-1, -1), 3), ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ("LEFTPADDING", (0, 0), (-1, -1), 3),
    ]))
    return t


def _log_rows(logs: list) -> list:
    import json as _json
    cell = ParagraphStyle("c", fontSize=6.5, textColor=MUTED)
    out = [["Date-Time (UTC)", "Event", "By", "Detail"]]
    for lg in logs:
        meta = lg.get("metadata")
        out.append([str(lg.get("created_at") or "")[:19].replace("T", " "), lg.get("event_type", ""),
                    lg.get("performed_by") or "System",
                    Paragraph(_json.dumps(meta, default=str)[:400] if meta else "", cell)])
    return out


def build_ap_request_pdf(req: dict, logs: list, payment: dict | None = None) -> bytes:
    """One vendor bill: what was approved, by whom, the Zoho bill, payment and
    the full audit trail."""
    from xml.sax.saxutils import escape as esc
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=18*mm, rightMargin=18*mm, topMargin=18*mm, bottomMargin=18*mm)
    s = _styles()
    ccy = req.get("currency", "")
    money = lambda n: f"{ccy} {float(n or 0):,.2f}"
    check = req.get("amount_check") or {}
    story = [Paragraph("Hexamatics Finance", s["h1"]),
             Paragraph(f"Vendor Bill Audit Record — {esc(req.get('reference', ''))}", s["h2"]),
             Paragraph(f"Generated {datetime.utcnow().isoformat()[:19]} UTC  ·  Read-only", s["meta"]),
             Spacer(1, 6), Paragraph("BILL", s["h3"])]
    rows = [("Entity", req.get("entity_name") or req.get("entity", "")), ("Vendor", req.get("vendor_name", "")),
            ("Vendor invoice", f"{req.get('invoice_number', '')} dated {str(req.get('invoice_date', ''))[:10]}, "
                               f"due {str(req.get('due_date', ''))[:10]}"),
            ("Due to vendor", money(req.get("total_amount")))]
    if req.get("tax_total") or req.get("wht_amount"):
        rows.insert(3, ("Invoice total", f"{money(req.get('gross_amount'))} (before tax {money(req.get('subtotal'))}, "
                                         f"tax {money(req.get('tax_total'))})"))
    if req.get("wht_amount"):
        rows.append(("Withholding tax", f"{req.get('wht_label')} − {money(req['wht_amount'])} → {req.get('wht_account_name')}"))
    if req.get("tags"):
        rows.append(("Reporting tags", " · ".join(f"{t['tag_name']}: {t['option_name']}" for t in req["tags"])))
    if req.get("exchange_rate"):
        rows.append(("Base currency", f"rate {req['exchange_rate']} → {float(req.get('total_base') or 0):,.2f}"))
    if check:
        rows.append(("Invoice check", f"{check.get('status', '')}: {check.get('message', '')}"))
    rows += [("Fund type", req.get("fund_type", "")), ("Business purpose", req.get("business_purpose", "")),
             ("Contract on file", req.get("contract_on_file", "")),
             ("Vendor registration form", req.get("vendor_registration", "")),
             ("Invoice file", f"{req.get('document_name', '')} · SHA-256 {(req.get('document_hash') or '')[:32]}…"),
             ("Status", req.get("status", ""))]
    story += [_kv_table([(k, esc(str(v))) for k, v in rows]), Paragraph("LINES", s["h3"])]
    story.append(_grid([["Account", "Description", "Tax", "Amount"]] +
                       [[esc(l.get("account_name", "")), Paragraph(esc(l.get("description") or ""), s["small"]),
                         Paragraph(esc(f"{l['tax_name']} {money(l.get('tax_amount'))}" if l.get("tax_name") else "—"), s["small"]),
                         money(l.get("amount"))] for l in req.get("lines") or []], [50*mm, 62*mm, 32*mm, 30*mm]))
    story.append(Paragraph("APPROVAL AND POSTING", s["h3"]))
    appr = [("Prepared by", f"{req.get('prepared_by_name', '')} ({req.get('prepared_by_email', '')}) · "
                            f"{str(req.get('created_at') or '')[:19]}")]
    if req.get("reviewer_name"):
        appr.append(("Reviewer approval", f"{req['reviewer_name']} · {str(req.get('reviewed_at') or '')[:19]}"))
    if req.get("first_approver_name"):
        appr.append(("1st approval", f"{req['first_approver_name']} · {str(req.get('first_approved_at') or '')[:19]}"))
    if req.get("final_approver_name"):
        appr.append(("Finance approval" if req.get("approval_route") else "Final approval",
                     f"{req['final_approver_name']} · {str(req.get('approved_at') or '')[:19]}"))
    if req.get("rejection_reason"):
        appr.append(("Rejected", req["rejection_reason"]))
    if req.get("zoho_bill_id"):
        appr.append(("Zoho Bill", f"{req.get('zoho_bill_number', '')} (id {req['zoho_bill_id']}) · "
                                  f"{str(req.get('zoho_bill_at') or '')[:19]}"))
    if payment:
        appr.append(("Payment batch", f"{payment.get('reference', '')} · payout {str(payment.get('payout_date'))[:10]}"
                                      f" · approved by {payment.get('approved_by') or '—'}"))
    if req.get("paid_at"):
        appr.append(("Paid", f"{str(req['paid_at'])[:10]} · Zoho payment {req.get('zoho_payment_id') or '—'}"))
    story += [_kv_table([(k, esc(str(v))) for k, v in appr]), PageBreak(),
              Paragraph("Audit Trail", s["h2"]), Paragraph(f"{len(logs)} events", s["meta"]), Spacer(1, 4),
              _grid(_log_rows(logs), [30*mm, 42*mm, 34*mm, 68*mm])]
    doc.build(story)
    return buf.getvalue()


def build_ap_batch_pdf(batch: dict, logs: list) -> bytes:
    """One payment batch: payees, approval, bank file, Zoho payments, audit trail."""
    from xml.sax.saxutils import escape as esc
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=18*mm, rightMargin=18*mm, topMargin=18*mm, bottomMargin=18*mm)
    s = _styles()
    story = [Paragraph("Hexamatics Finance", s["h1"]),
             Paragraph(f"Vendor Payment Audit Record — {esc(batch.get('reference', ''))}", s["h2"]),
             Paragraph(f"Generated {datetime.utcnow().isoformat()[:19]} UTC  ·  Read-only", s["meta"]),
             Spacer(1, 6), Paragraph("BATCH", s["h3"]),
             _kv_table([(k, esc(str(v))) for k, v in [
                 ("Entity", batch.get("entity", "")), ("Payout date", str(batch.get("payout_date"))[:10]),
                 ("Paid from", batch.get("paid_through_name") or ""),
                 ("Total", f"{batch.get('currency', '')} {float(batch.get('total_amount') or 0):,.2f}"),
                 ("Status", batch.get("status", "")), ("Created by", batch.get("created_by_name") or ""),
                 ("Approved by", f"{batch.get('approved_by') or '—'} · {str(batch.get('approved_at') or '')[:19]}"),
                 ("Bank file", f"{batch.get('upload_name') or '— (manual)'} · run {batch.get('run_number') or '—'}"),
                 ("Paid", f"{str(batch.get('paid_at') or '—')[:10]} · bank ref {batch.get('bank_reference') or '—'}"),
             ]]), Paragraph("PAYEES", s["h3"])]
    zr = {(r["vendorId"], r["currency"]): r for r in batch.get("zoho_results") or []}
    rows = [["Vendor", "Bank / account", "Amount", "Via", "Bills", "Zoho payment"]]
    for p in batch.get("payees") or []:
        r = zr.get((p["vendorId"], p["currency"]))
        rows.append([Paragraph(esc(p["vendorName"]), s["small"]),
                     Paragraph(esc(f"{p['bank'].get('bank_name') or ''} {p['bank'].get('account_number') or ''}"), s["small"]),
                     f"{p['currency']} {float(p['amount']):,.2f}",
                     Paragraph(esc(p.get("reason") or "Bank file"), s["small"]),
                     Paragraph(esc(", ".join(f"{x['reference']} ({x['invoiceNumber']})" for x in p["bills"])), s["small"]),
                     Paragraph(esc((r.get("paymentId") if r.get("ok") else f"FAILED: {r.get('error')}") if r else "—"), s["small"])])
    story += [_grid(rows, [30*mm, 32*mm, 24*mm, 30*mm, 34*mm, 24*mm]), PageBreak(),
              Paragraph("Audit Trail", s["h2"]), Paragraph(f"{len(logs)} events", s["meta"]), Spacer(1, 4),
              _grid(_log_rows(logs), [30*mm, 42*mm, 34*mm, 68*mm])]
    doc.build(story)
    return buf.getvalue()


def build_ap_pr_pdf(pr: dict, route: list, bills: list, billed: float, left: float, logs: list,
                    fund_label: str = "", base_currency: str = "", bill_labels: dict | None = None) -> bytes:
    """One purchase request: what was asked for, who approved it and when, the
    PO and the bills against it, and the full audit trail."""
    from xml.sax.saxutils import escape as esc
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=18*mm, rightMargin=18*mm, topMargin=18*mm, bottomMargin=18*mm,
                            title=f"{pr.get('reference', '')} Purchase Request")
    s = _styles()
    ccy = pr.get("currency", "")
    money = lambda n, c=None: f"{c or ccy} {float(n or 0):,.2f}"
    when = lambda v: str(v or "")[:16].replace("T", " ")
    status = str(pr.get("status") or "")
    labels = {"pending_review": "Waiting for review", "pending_approval": "Waiting for approval",
              "pending_final": "Waiting for finance approval", "approved": "Approved", "po_failed": "Approved (PO not issued)",
              "po_issued": "Approved · PO issued", "closed": "Approved · PO closed", "rejected": "Rejected",
              "cancelled": "Cancelled", "deleted": "Deleted"}
    approved = status in ("approved", "po_failed", "po_issued", "closed")
    story = [Paragraph("Hexamatics Finance", s["h1"]),
             Paragraph(f"Purchase Request — {esc(pr.get('reference', ''))}", s["h2"]),
             Paragraph(f"Generated {datetime.utcnow().isoformat()[:19]} UTC  ·  Read-only", s["meta"]),
             Paragraph(f"<b>{esc(labels.get(status, status))}</b>", s["ok" if approved else "flag" if status in
                                                                     ("rejected", "cancelled", "deleted") else "body"]),
             Paragraph("REQUEST", s["h3"])]
    total = money(pr.get("total_amount"))
    if pr.get("tax_total"):
        total += f" (tax {money(pr['tax_total'])})"
    if pr.get("exchange_rate"):
        total += f" · rate {pr['exchange_rate']} → {money(pr.get('total_base'), base_currency)}"
    rows = [("Entity", pr.get("entity_name") or pr.get("entity", "")), ("What", pr.get("title", "")),
            ("Vendor", pr.get("vendor_name") or "Not chosen yet"), ("Needed by", str(pr.get("needed_by") or "")[:10]),
            ("Estimated total", total), ("Fund type", fund_label or pr.get("fund_type", ""))]
    if pr.get("department"):
        rows.append(("Department", pr["department"]))
    rows.append(("Justification", pr.get("business_purpose", "")))
    if pr.get("tags"):
        rows.append(("Reporting tags", " · ".join(f"{t['tag_name']}: {t['option_name']}" for t in pr["tags"])))
    docs = ", ".join(d.get("name", "") for d in pr.get("documents") or []) or "None attached"
    if pr.get("quotes_required"):
        docs += f" (policy: {pr['quotes_required']})"
    rows.append(("Quotations", docs))
    if pr.get("single_source_reason"):
        rows.append(("Single-source reason", pr["single_source_reason"]))
    story += [_kv_table([(k, esc(str(v))) for k, v in rows]), Paragraph("ITEMS", s["h3"])]
    story.append(_grid([["Account", "Item", "Qty", "Unit price", "Tax", "Amount"]] +
                       [[Paragraph(esc(l.get("account_name") or ""), s["small"]), Paragraph(esc(l.get("description") or ""), s["small"]),
                         f"{float(l.get('quantity') or 0):g}", f"{float(l.get('rate') or 0):,.2f}",
                         Paragraph(esc(f"{l['tax_name']} {money(l.get('tax_amount'))}" if l.get("tax_name") else "—"), s["small"]),
                         money(l.get("amount"))] for l in pr.get("lines") or []],
                       [36*mm, 56*mm, 12*mm, 22*mm, 26*mm, 22*mm]))

    story.append(Paragraph("APPROVALS (times in UTC)", s["h3"]))
    appr = [("Requested by", f"{pr.get('prepared_by_name', '')} ({pr.get('prepared_by_email', '')}) · {when(pr.get('created_at'))}")]
    if route:
        state = {"done": "Approved", "current": "Waiting", "rejected": "Rejected", "cancelled": "Cancelled"}
        for st in route:
            who = st.get("who") or ""
            appr.append((st.get("label", ""), f"{who} · {state.get(st.get('state'), 'Not reached')}"
                                              f"{' ' + when(st.get('at')) if st.get('state') == 'done' and st.get('at') else ''}"))
    else:
        if pr.get("reviewer_name"):
            appr.append(("Reviewed by", f"{pr['reviewer_name']} · {when(pr.get('reviewed_at'))}"))
        if pr.get("first_approver_name"):
            appr.append(("1st approval", f"{pr['first_approver_name']} · {when(pr.get('first_approved_at'))}"))
        if pr.get("final_approver_name"):
            appr.append(("Final approval", f"{pr['final_approver_name']} · {when(pr.get('approved_at'))}"))
    if pr.get("rejection_reason"):
        appr.append(("Rejected", pr["rejection_reason"]))
    if pr.get("zoho_po_number") or pr.get("po_issued_by"):
        appr.append(("Purchase order", f"{pr.get('zoho_po_number') or '—'} · issued by {pr.get('po_issued_by') or '—'} "
                                       f"· {when(pr.get('po_issued_at'))}"))
    if pr.get("close_reason"):
        appr.append(("Closed", pr["close_reason"]))
    story.append(_kv_table([(k, esc(str(v))) for k, v in appr]))

    if bills or status in ("po_issued", "closed"):
        story += [Paragraph("BILLS AGAINST THIS PO", s["h3"]),
                  _kv_table([("PO total", money(pr.get("total_amount"))), ("Billed so far", money(billed)),
                             ("Left on the PO", money(left))])]
        if bills:
            story += [Spacer(1, 4), _grid([["Reference", "Invoice", "Invoice total", "Status", "Zoho Bill"]] +
                                          [[b.get("reference", ""), esc(str(b.get("invoice_number") or "")),
                                            money(b.get("gross_amount") or b.get("total_amount"), b.get("currency")),
                                            (bill_labels or {}).get(b.get("status"), (str(b.get("status", "")).replace("_", " "),))[0],
                                            b.get("zoho_bill_number") or "—"]
                                           for b in bills], [30*mm, 40*mm, 34*mm, 36*mm, 34*mm])]
    story += [PageBreak(), Paragraph("Audit Trail", s["h2"]), Paragraph(f"{len(logs)} events", s["meta"]), Spacer(1, 4),
              _grid(_log_rows(logs), [30*mm, 42*mm, 34*mm, 68*mm])]
    doc.build(story)
    return buf.getvalue()
