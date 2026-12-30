import logging

import resend as resend_sdk
from app.config import RESEND_API_KEY, EMAIL_FROM, APP_URL
from app.services.bank_files import DOC_GATE_CODES
from app.services.currency import fmt_currency

logger = logging.getLogger("hexa.email")

LOGO_IMG = f'<img src="{APP_URL}/hexa-logo.png" alt="Hexa" style="height:28px;margin-bottom:24px"/>'


def _wrap(body: str) -> str:
    return (
        f'<div style="font-family:Inter,sans-serif;max-width:600px;margin:0 auto;padding:32px 24px">'
        f'{LOGO_IMG}{body}'
        f'<p style="color:#999;font-size:12px;margin-top:32px">Hexa Finance · hexamatics.finance · Do not forward this link.</p>'
        f'</div>'
    )


def _row(k: str, v: str) -> str:
    return f'<tr><td style="padding:6px 0;color:#888;width:170px">{k}</td><td style="color:#111;font-weight:600">{v}</td></tr>'


def _fmt_rm(n) -> str:
    """MYR-only fallback for call sites with no case/currency context."""
    return fmt_currency(n, "MYR")


def _send(to: str | list, subject: str, html: str) -> None:
    if not RESEND_API_KEY:
        logger.error("Email NOT sent — RESEND_API_KEY not configured | to=%s | subject=%s", to, subject)
        raise RuntimeError("RESEND_API_KEY is not configured — email delivery is disabled on this deployment")
    resend_sdk.api_key = RESEND_API_KEY
    try:
        resend_sdk.Emails.send({
            "from": EMAIL_FROM,
            "to": to if isinstance(to, list) else [to],
            "subject": subject,
            "html": html,
        })
        logger.info("Email sent | to=%s | subject=%s", to, subject)
    except Exception:
        # Log with traceback, then re-raise so the caller can decide whether the
        # failure should block the workflow or just be recorded.
        logger.exception("Email send FAILED | to=%s | subject=%s", to, subject)
        raise


def send_invite(to: str, name: str, invite_url: str, role: str = "") -> None:
    role_label = {"preparer": "Preparer", "reviewer": "Reviewer", "approver": "Approver", "admin": "Administrator"}.get(role, "User")
    _send(to, f"You've been invited to Hexa Finance — {role_label}", _wrap(f"""
        <h2 style="font-size:20px;font-weight:700;color:#111;margin:0 0 8px">You're invited to Hexa Finance</h2>
        <p style="color:#555;font-size:14px;line-height:1.6;margin:0 0 16px">
          Hi {name or to},<br/><br/>
          You have been added to <strong>Hexa Finance</strong> as a <strong>{role_label}</strong>.
          Click the button below to set your password and activate your account.
        </p>
        <a href="{invite_url}" style="display:inline-block;background:#6366f1;color:#fff;padding:12px 28px;border-radius:8px;text-decoration:none;font-weight:600;font-size:14px">Accept Invitation</a>
        <p style="color:#999;font-size:12px;margin-top:24px">This link expires in 48 hours. If you did not expect this invitation, you can ignore this email.</p>
        <p style="color:#999;font-size:12px;margin-top:8px">© 2026 Hexamatics Nepal Private Limited</p>
    """))


def _esc(v) -> str:
    import html
    return html.escape(str(v if v is not None else ""))


def email_check_approval(to: str, name: str, role: str, kase: dict, approve_url: str, reject_url: str) -> None:
    check = kase.get("check_data") or {}
    # Shadows the module-level MYR-only _fmt_rm for this function (and its
    # nested closures below, via normal closure lookup) with one resolved to
    # this case's own currency.
    _fmt_rm = lambda n: fmt_currency(n, check.get("currency", "MYR"))
    entities = (kase.get("parsed_data") or {}).get("entities", [])
    label = "CSI Payroll" if kase.get("type") == "CSI" else "Internal Payroll"

    all_employees = [
        {**emp, "entity": ent["sheetName"]}
        for ent in entities
        for emp in ent.get("employees", [])
    ]

    # Split into Approved for Payment vs Hold for Payment using the same
    # DOC_GATE_CODES the bank-file builder uses to drop rows.
    held_ids = {
        str(f.get("employeeId") or f.get("employee") or "").strip()
        for f in (check.get("flags") or [])
        if f.get("code") in DOC_GATE_CODES
    } - {""}
    approved_emps = [e for e in all_employees if str(e.get("employeeId","")).strip() not in held_ids]
    held_emps     = [e for e in all_employees if str(e.get("employeeId","")).strip() in held_ids]
    # Internal payroll: staff marked "not paid this month" (left out of the
    # bank file, still accrued) and every remark, for the reviewer/approver.
    staff = check.get("staffConfirmations") or {}
    not_paid_ids = {str(r.get("employeeId")) for r in staff.get("rows") or [] if r.get("status") == "missing"}
    not_paid_emps = [e for e in approved_emps if str(e.get("employeeId","")).strip() in not_paid_ids]
    approved_emps = [e for e in approved_emps if str(e.get("employeeId","")).strip() not in not_paid_ids]
    remark_rows = "".join(
        f'<tr><td style="padding:5px 8px;border-bottom:1px solid #e2e8f0;font-size:12px">{_esc(r.get("name"))}</td>'
        f'<td style="padding:5px 8px;border-bottom:1px solid #e2e8f0;font-size:12px;color:{"#b91c1c" if r.get("status") == "missing" else "#15803d"}">'
        f'{"Not paid this month" if r.get("status") == "missing" else "Paid"}</td>'
        f'<td style="padding:5px 8px;border-bottom:1px solid #e2e8f0;font-size:12px">{_esc(r.get("remarks") or "—")}</td>'
        f'<td style="padding:5px 8px;border-bottom:1px solid #e2e8f0;font-size:12px;color:#64748b">{_esc(r.get("by"))}</td></tr>'
        for r in staff.get("rows") or [])
    staff_section = "" if not staff else (
        f'<p style="font-size:12px;font-weight:700;color:#6366f1;text-transform:uppercase;margin:16px 0 6px">'
        f'Staff confirmation — {staff.get("paid", 0)} paid · {staff.get("missing", 0)} not paid this month</p>'
        + (f'<table style="width:100%;border-collapse:collapse;margin-bottom:16px"><thead><tr>'
           f'<th style="text-align:left;font-size:11px;color:#64748b;padding:4px 8px">Name</th>'
           f'<th style="text-align:left;font-size:11px;color:#64748b;padding:4px 8px">Status</th>'
           f'<th style="text-align:left;font-size:11px;color:#64748b;padding:4px 8px">Remarks</th>'
           f'<th style="text-align:left;font-size:11px;color:#64748b;padding:4px 8px">By</th></tr></thead>'
           f'<tbody>{remark_rows}</tbody></table>' if remark_rows else
           '<p style="font-size:12px;color:#64748b;margin:0 0 16px">Everyone confirmed to be paid; no remarks.</p>'))

    def _emp_table_rows(emps, bg_even="#fff", bg_odd="#f8fafc"):
        return "".join(f"""
        <tr style="background:{bg_even if i % 2 == 0 else bg_odd}">
          <td style="padding:5px 8px;border-bottom:1px solid #e2e8f0;font-size:12px">{emp['employeeId']}</td>
          <td style="padding:5px 8px;border-bottom:1px solid #e2e8f0;font-size:12px">{emp['name']}</td>
          <td style="padding:5px 8px;border-bottom:1px solid #e2e8f0;font-size:12px">{emp['entity']}</td>
          <td style="padding:5px 8px;border-bottom:1px solid #e2e8f0;font-size:12px">{emp.get('category','')}</td>
          <td style="padding:5px 8px;border-bottom:1px solid #e2e8f0;font-size:12px;text-align:right">{_fmt_rm(emp.get('grossSalary'))}</td>
          <td style="padding:5px 8px;border-bottom:1px solid #e2e8f0;font-size:12px;text-align:right">{_fmt_rm(emp.get('netSalary'))}</td>
          <td style="padding:5px 8px;border-bottom:1px solid #e2e8f0;font-size:12px;text-align:right;font-weight:600">{_fmt_rm(emp.get('ctcHexa'))}</td>
          <td style="padding:5px 8px;border-bottom:1px solid #e2e8f0;font-size:12px;text-align:right">{_fmt_rm(emp.get('epfEmployer'))}</td>
          <td style="padding:5px 8px;border-bottom:1px solid #e2e8f0;font-size:12px;text-align:right">{_fmt_rm(emp.get('mtd'))}</td>
        </tr>""" for i, emp in enumerate(emps[:100]))

    _TABLE_HEAD = """<thead><tr style="background:#f1f5f9">
              <th style="padding:6px 8px;text-align:left;border-bottom:2px solid #e2e8f0">Emp ID</th>
              <th style="padding:6px 8px;text-align:left;border-bottom:2px solid #e2e8f0">Name</th>
              <th style="padding:6px 8px;text-align:left;border-bottom:2px solid #e2e8f0">Entity</th>
              <th style="padding:6px 8px;text-align:left;border-bottom:2px solid #e2e8f0">Category</th>
              <th style="padding:6px 8px;text-align:right;border-bottom:2px solid #e2e8f0">Gross</th>
              <th style="padding:6px 8px;text-align:right;border-bottom:2px solid #e2e8f0">Net</th>
              <th style="padding:6px 8px;text-align:right;border-bottom:2px solid #e2e8f0">CTC</th>
              <th style="padding:6px 8px;text-align:right;border-bottom:2px solid #e2e8f0">EPF</th>
              <th style="padding:6px 8px;text-align:right;border-bottom:2px solid #e2e8f0">MTD</th>
            </tr></thead>"""

    def _table_foot(emps):
        return f"""<tfoot><tr style="background:#f8fafc;font-weight:700">
              <td colspan="4" style="padding:6px 8px;border-top:2px solid #e2e8f0">TOTAL ({len(emps)})</td>
              <td style="padding:6px 8px;border-top:2px solid #e2e8f0;text-align:right">{_fmt_rm(sum(float(e.get('grossSalary') or 0) for e in emps))}</td>
              <td style="padding:6px 8px;border-top:2px solid #e2e8f0;text-align:right">{_fmt_rm(sum(float(e.get('netSalary') or 0) for e in emps))}</td>
              <td style="padding:6px 8px;border-top:2px solid #e2e8f0;text-align:right">{_fmt_rm(sum(float(e.get('ctcHexa') or 0) for e in emps))}</td>
              <td colspan="2" style="padding:6px 8px;border-top:2px solid #e2e8f0"></td>
            </tr></tfoot>"""

    stat_rows = "".join(
        _row(k.upper(), _fmt_rm(v))
        for k, v in (check.get("statutory") or {}).items()
    )

    flag_color = "#ef4444" if check.get("flagCount", 0) > 0 else "#22c55e"
    flag_section = ""
    if check.get("flagCount", 0) > 0:
        flags_html = "".join(
            f'<div style="margin-bottom:4px">⚠ <strong>{f["code"]}</strong>'
            f'{" — " + f["employee"] if f.get("employee") else ""}'
            f'{" (" + f["entity"] + ")" if f.get("entity") else ""}'
            f'</div>'
            for f in check.get("flags", [])
        )
        flag_section = f'<div style="background:#fef2f2;border-left:4px solid #ef4444;padding:12px 16px;margin-bottom:20px;font-size:13px;color:#991b1b">{flags_html}</div>'
    else:
        flag_section = '<div style="background:#f0fdf4;border-left:4px solid #22c55e;padding:10px 14px;margin-bottom:20px;font-size:13px;color:#166534">✓ No exceptions — all checks passed.</div>'

    is_final = role.lower().startswith("final")
    reviewed_by = kase.get("check_reviewer_name")   # none for entities with no reviewer step (HNPL)
    reviewer_line = f'{_row("Reviewed by", reviewed_by)}' if is_final and reviewed_by else ""
    intro = (
        f'<b>{reviewed_by}</b> has reviewed and approved the payroll check for <b>{kase["reference"]}</b>.<br/>'
        f'Your final sign-off is required to generate the bank payment file and post accruals to Zoho Books.'
        if is_final and reviewed_by else
        f'A payroll check file for <b>{kase.get("entity_name") or kase.get("entity","")}</b> ({kase.get("period","")}) is pending your final approval.<br/>'
        f'Your sign-off is required to generate the bank payment file and post accruals to Zoho Books.'
        if is_final else
        f'A payroll check file for <b>{kase.get("entity_name") or kase.get("entity","")}</b> ({kase.get("period","")}) is pending your review.<br/>'
        f'Please review the summary below and approve or reject.'
    )
    _send(to, f"[Hexa Finance] {label} Check — {role} Required | {kase['reference']}", _wrap(f"""
        <h2 style="font-size:18px;font-weight:700;color:#111;margin:0 0 8px">Payroll Check — {role}</h2>
        <p style="color:#555;font-size:14px;line-height:1.6;margin:0 0 20px">Hi {name},<br/><br/>{intro}</p>

        <table style="width:100%;border-collapse:collapse;font-size:14px;margin-bottom:16px">
          {_row('Reference', f'<span style="color:#6366f1;font-weight:700">{kase["reference"]}</span>')}
          {_row('Entity', kase.get('entity_name') or kase.get('entity', ''))}
          {_row('Period', kase.get('period', ''))}
          {_row('Payment Date', kase.get('payment_date') or '—')}
          {_row('Consultants', str(check.get('consultantCount', '—')))}
          {_row('Category', f"{check.get('localCount',0)} Local · {check.get('foreignCount',0)} Foreign · {check.get('contractorCount',0)} Contractor")}
          {_row('Gross Payroll', _fmt_rm(check.get('grossPayrollTotal')))}
          {_row('Net Salary', _fmt_rm(check.get('netSalaryTotal')))}
          {_row('Total CTC (Hexa)', f'<strong style="font-size:15px;color:#111">{_fmt_rm(check.get("ctcTotal"))}</strong>')}
          {_row('Total Revenue (Billing)', _fmt_rm(check.get('totalRevenue') or check.get('totalBilling'))) if (check.get('totalRevenue') or check.get('totalBilling')) else ''}
          {_row('Total Mgmt Fee' + (' (Billing − CTC Client)' if check.get('mgmtFeeDerivedCount') else ''), _fmt_rm(check.get('totalMgmtFee'))) if check.get('totalMgmtFee') else ''}
          {_row('Total CTC (Client)', _fmt_rm(check.get('totalCtcClient'))) if check.get('totalCtcClient') is not None else ''}
          {_row('Total GP (Billing − CTC Client)', f'<strong style="color:#22c55e">{_fmt_rm(check.get("totalGP"))}</strong>') if check.get('totalGP') is not None else ''}
          {_row('GP Margin (Mgmt Fee / Billing)', f'<strong style="color:#22c55e">{check.get("gpMarginPct")}%</strong>') if check.get('gpMarginPct') is not None else ''}
          {_row('Mark Up (Mgmt Fee / CTC Client)', f'<strong style="color:#22c55e">{check.get("markupPct")}%</strong>') if check.get('markupPct') is not None else ''}
          {_row('Exceptions', f'<span style="color:{flag_color};font-weight:700">{check.get("flagCount",0)} flag(s)</span>')}
          {reviewer_line}
        </table>

        <p style="font-size:12px;font-weight:700;color:#6366f1;text-transform:uppercase;margin:16px 0 6px">Statutory Breakdown</p>
        <table style="width:100%;border-collapse:collapse;font-size:14px;margin-bottom:16px">{stat_rows}</table>

        {flag_section}

        {staff_section}

        <p style="font-size:12px;font-weight:700;color:#22c55e;text-transform:uppercase;margin:16px 0 6px">✓ Approved for Payment ({len(approved_emps)})</p>
        <div style="overflow-x:auto;margin-bottom:{"24px" if not held_emps else "16px"}">
          <table style="width:100%;border-collapse:collapse;font-size:12px">
            {_TABLE_HEAD}<tbody>{_emp_table_rows(approved_emps)}</tbody>{_table_foot(approved_emps)}
          </table>
        </div>
        {"" if not not_paid_emps else f"""
        <p style="font-size:12px;font-weight:700;color:#ef4444;text-transform:uppercase;margin:16px 0 6px">⏸ Not Paid This Month — left out of the bank file, still accrued ({len(not_paid_emps)})</p>
        <div style="background:#fef2f2;border:1px solid #fecaca;border-radius:6px;padding:4px;margin-bottom:16px;overflow-x:auto">
          <table style="width:100%;border-collapse:collapse;font-size:12px">
            {_TABLE_HEAD}<tbody>{_emp_table_rows(not_paid_emps, "#fff8f8", "#fff2f2")}</tbody>{_table_foot(not_paid_emps)}
          </table>
        </div>
        """}
        {"" if not held_emps else f"""
        <p style="font-size:12px;font-weight:700;color:#ef4444;text-transform:uppercase;margin:16px 0 6px">⏸ Hold for Payment — Documents Incomplete ({len(held_emps)})</p>
        <div style="background:#fef2f2;border:1px solid #fecaca;border-radius:6px;padding:4px;margin-bottom:24px;overflow-x:auto">
          <table style="width:100%;border-collapse:collapse;font-size:12px">
            {_TABLE_HEAD}<tbody>{_emp_table_rows(held_emps, "#fff8f8", "#fff2f2")}</tbody>{_table_foot(held_emps)}
          </table>
        </div>
        """}

        <div style="margin:24px 0">
          <a href="{approve_url}" style="display:inline-block;background:#22c55e;color:#fff;padding:12px 28px;border-radius:8px;text-decoration:none;font-weight:600;font-size:14px;margin-right:12px">Approve</a>
          <a href="{reject_url}" style="display:inline-block;background:#ef4444;color:#fff;padding:12px 28px;border-radius:8px;text-decoration:none;font-weight:600;font-size:14px">Reject</a>
        </div>
        <p style="color:#999;font-size:12px">Single-use link — do not forward.</p>
    """))


_NOT_APPROVED_LABELS = {
    "missingDocs":     "Missing documents (not yet sighted)",
    "noFavouriteCode": "No Favourite Beneficiary Code on file",
    "docGate":         "Failed a document gate",
    "idConflict":      "Employee ID conflict",
    "noBankAccount":   "No bank account on file",
}


def _payment_approval_breakdown_html(check: dict) -> str:
    """Payable-vs-held-back breakdown for the PIR (Payment Approval) email —
    older check_data (generated before this field existed) has no
    'paymentApproval' key, so this renders nothing rather than a false total."""
    pa = check.get("paymentApproval")
    if not pa:
        return ""
    _fmt_rm = lambda n: fmt_currency(n, check.get("currency", "MYR"))
    reasons = pa.get("notApprovedBreakdown") or {}
    reason_lines = "".join(
        f'<li style="margin-bottom:2px">{_NOT_APPROVED_LABELS.get(k, k)}: <strong>{v}</strong></li>'
        for k, v in reasons.items() if v
    )
    return f"""
        <div style="background:#f9fafb;border:1px solid #e5e7eb;border-radius:8px;padding:16px 18px;margin-bottom:20px">
          <table style="width:100%;border-collapse:collapse;font-size:14px">
            <tr>
              <td style="padding:4px 0;color:#059669;font-weight:700">Payment for Approval</td>
              <td style="padding:4px 0;text-align:right;font-weight:700;color:#059669">
                {pa.get('payableCount', 0)} consultant(s) — {_fmt_rm(pa.get('payableTotal'))}
              </td>
            </tr>
            <tr>
              <td style="padding:4px 0;color:#dc2626;font-weight:700">Not Approved for Payment</td>
              <td style="padding:4px 0;text-align:right;font-weight:700;color:#dc2626">
                {pa.get('notApprovedCount', 0)} consultant(s)
              </td>
            </tr>
          </table>
          {f'<ul style="margin:10px 0 0;padding-left:18px;font-size:12px;color:#666">{reason_lines}</ul>' if reason_lines else ''}
        </div>
    """


def email_payment_approval(kase: dict, approve_url: str, reject_url: str, director: dict) -> None:
    check = kase.get("check_data") or {}
    _fmt_rm = lambda n: fmt_currency(n, check.get("currency", "MYR"))
    pa = check.get("paymentApproval")
    label = "CSI Payroll" if kase.get("type") == "CSI" else "Internal Payroll"
    # Prefer the actual payable count/total (only the consultants in this bank
    # file) over check.consultantCount/ctcTotal, which cover everyone accrued
    # this cycle — including those still pending document sighting.
    release_total = _fmt_rm(pa["payableTotal"]) if pa else _fmt_rm(check.get('ctcTotal'))
    release_count = pa["payableCount"] if pa else check.get('consultantCount', '—')
    _send(director["email"], f"[Hexa Finance] Payment Approval Required | {kase['reference']} | {release_total}", _wrap(f"""
        <h2 style="font-size:18px;font-weight:700;color:#111;margin:0 0 8px">Payment Approval Required</h2>
        <p style="color:#555;font-size:14px;line-height:1.6;margin:0 0 20px">
          Dear {director['name']},<br/><br/>
          The payroll run for <b>{kase.get('entity_name') or kase.get('entity','')}</b> ({kase.get('period','')}) has been checked, approved, and uploaded to the bank portal (Ref: <b>{kase.get('bank_portal_ref') or '—'}</b>).<br/>
          Your approval is required to release <b>{release_total}</b> in salary payments to {release_count} consultants.
        </p>
        {_payment_approval_breakdown_html(check)}
        <table style="width:100%;border-collapse:collapse;font-size:14px;margin-bottom:20px">
          {_row('Reference', f'<span style="color:#6366f1;font-weight:700">{kase["reference"]}</span>')}
          {_row('Entity', kase.get('entity_name') or kase.get('entity',''))}
          {_row('Period', kase.get('period',''))}
          {_row('Consultants Accrued', str(check.get('consultantCount','—')))}
          {_row('Gross Payroll', _fmt_rm(check.get('grossPayrollTotal')))}
          {_row('Total CTC (accrued)', f'<strong style="font-size:15px;color:#111">{_fmt_rm(check.get("ctcTotal"))}</strong>')}
          {_row('Total CTC (Client)', _fmt_rm(check.get('totalCtcClient'))) if check.get('totalCtcClient') is not None else ''}
          {_row('Total Billing', _fmt_rm(check.get('totalRevenue') or check.get('totalBilling'))) if (check.get('totalRevenue') or check.get('totalBilling')) else ''}
          {_row('Total Mgmt Fee' + (' (Billing − CTC Client)' if check.get('mgmtFeeDerivedCount') else ''), _fmt_rm(check.get('totalMgmtFee'))) if check.get('totalMgmtFee') else ''}
          {_row('Total GP (Billing − CTC Client)', f'<strong style="color:#22c55e">{_fmt_rm(check.get("totalGP"))}</strong>') if check.get('totalGP') is not None else ''}
          {_row('GP Margin (Mgmt Fee / Billing)', f'<strong style="color:#22c55e">{check.get("gpMarginPct")}%</strong>') if check.get('gpMarginPct') is not None else ''}
          {_row('Mark Up (Mgmt Fee / CTC Client)', f'<strong style="color:#22c55e">{check.get("markupPct")}%</strong>') if check.get('markupPct') is not None else ''}
          {_row('Bank Portal Ref', kase.get('bank_portal_ref') or '—')}
          {_row('Checked by', kase.get('check_reviewer_name') or '—')}
          {_row('Approved by', kase.get('check_final_approver_name') or '—')}
        </table>
        <div style="margin:24px 0">
          <a href="{approve_url}" style="display:inline-block;background:#22c55e;color:#fff;padding:14px 36px;border-radius:8px;text-decoration:none;font-weight:700;font-size:15px;margin-right:12px">Approve Payment</a>
          <a href="{reject_url}" style="display:inline-block;background:#ef4444;color:#fff;padding:14px 36px;border-radius:8px;text-decoration:none;font-weight:700;font-size:15px">Reject</a>
        </div>
        <p style="color:#999;font-size:12px">Single-use link — do not forward.</p>
    """))


def email_return_to_preparer(to: str, kase: dict, returned_by: str) -> None:
    """Notify the Preparer that their run was returned — Arranger is fixing the data."""
    if not to:
        return
    check = kase.get("check_data") or {}
    label = "CSI Payroll" if kase.get("type") == "CSI" else "Internal Payroll"
    case_url = f"{APP_URL}/cases/{kase['id']}"
    _send(to, f"[Hexa Finance] Run Returned — Awaiting Arranger Fix | {kase['reference']}", _wrap(f"""
        <h2 style="font-size:18px;font-weight:700;color:#d97706;margin:0 0 8px">Run Returned for Data Correction</h2>
        <p style="color:#555;font-size:14px;line-height:1.6;margin:0 0 20px">
          Your {label} run <strong>{kase['reference']}</strong> ({kase.get('entity_name') or kase.get('entity','')} — {kase.get('period','')})
          has been returned by <strong>{returned_by}</strong> due to <strong>{check.get('flagCount', 0)} exception(s)</strong>.<br/><br/>
          The <strong>Arranger</strong> has been notified to fix the consultant records in the database.
          Once the data is corrected, please re-upload the updated file using the Re-upload button in Step 1.
        </p>
        <table style="width:100%;border-collapse:collapse;font-size:14px;margin-bottom:20px">
          {_row('Reference', f'<span style="color:#6366f1;font-weight:700">{kase["reference"]}</span>')}
          {_row('Entity', kase.get('entity_name') or kase.get('entity',''))}
          {_row('Period', kase.get('period',''))}
          {_row('Exceptions', str(check.get('flagCount', 0)))}
          {_row('Returned by', returned_by)}
        </table>
        <a href="{case_url}" style="display:inline-block;background:#6366f1;color:#fff;padding:12px 28px;border-radius:8px;text-decoration:none;font-weight:600;font-size:14px">
          View Case →
        </a>
        <p style="color:#999;font-size:12px;margin-top:16px">Wait for the Arranger to confirm the data is fixed, then re-upload via Step 1.</p>
    """))


def email_notify(to: str, kase: dict, title: str, body: str) -> None:
    if not to:
        return
    _send(to, f"[Hexa Finance] {title} | {kase['reference']}", _wrap(f"""
        <h2 style="font-size:18px;font-weight:700;color:#111;margin:0 0 8px">{title}</h2>
        <p style="color:#555;margin:0 0 12px">{body}</p>
        <p style="color:#888;font-size:13px">Reference: <strong>{kase['reference']}</strong></p>
    """))


def email_arranger_exceptions(to_list: list, kase: dict) -> None:
    if not to_list:
        return
    check = kase.get("check_data") or {}
    _fmt_rm = lambda n: fmt_currency(n, check.get("currency", "MYR"))
    flags = check.get("flags") or []
    flag_rows = "".join(
        f'<tr style="background:{"#fff" if i % 2 == 0 else "#fef2f2"}">'
        f'<td style="padding:6px 10px;border-bottom:1px solid #fecaca;font-size:13px;color:#b45309;font-weight:600">{f["code"]}</td>'
        f'<td style="padding:6px 10px;border-bottom:1px solid #fecaca;font-size:13px">{f.get("employee") or "—"}</td>'
        f'<td style="padding:6px 10px;border-bottom:1px solid #fecaca;font-size:13px">{f.get("entity") or "—"}</td>'
        f'<td style="padding:6px 10px;border-bottom:1px solid #fecaca;font-size:13px;text-align:right">'
        f'{_fmt_rm(f["diff"]) if f.get("diff") else "—"}</td>'
        f'</tr>'
        for i, f in enumerate(flags)
    )
    consultant_url = f"{APP_URL}/consultants"
    _send(
        to_list,
        f"[Hexa Finance] CSI Exceptions Flagged — {kase['reference']} ({check.get('flagCount', 0)} issues)",
        _wrap(f"""
        <h2 style="font-size:18px;font-weight:700;color:#d97706;margin:0 0 8px">CSI Exceptions Flagged — Action Required</h2>
        <p style="color:#555;font-size:14px;line-height:1.6;margin:0 0 20px">
          A new CSI run <strong>{kase['reference']}</strong> for <strong>{kase.get('entity_name') or kase.get('entity','')}</strong>
          ({kase.get('period','')}) has been processed and <strong>{check.get('flagCount', 0)} exception(s)</strong> were flagged.<br/><br/>
          Please review the exceptions below and update the relevant consultant records in the Consultant Database so the preparer can re-upload a corrected file.
        </p>

        <div style="background:#fffbeb;border:1px solid #fde68a;border-radius:8px;padding:16px;margin-bottom:20px">
          <p style="margin:0 0 10px;font-weight:700;color:#92400e;font-size:14px">
            Flagged Exceptions ({check.get('flagCount', 0)})
          </p>
          <div style="overflow-x:auto">
            <table style="width:100%;border-collapse:collapse;font-size:13px">
              <thead><tr style="background:#fef3c7">
                <th style="padding:6px 10px;text-align:left;border-bottom:2px solid #fde68a">Code</th>
                <th style="padding:6px 10px;text-align:left;border-bottom:2px solid #fde68a">Consultant</th>
                <th style="padding:6px 10px;text-align:left;border-bottom:2px solid #fde68a">Entity</th>
                <th style="padding:6px 10px;text-align:right;border-bottom:2px solid #fde68a">Variance</th>
              </tr></thead>
              <tbody>{flag_rows}</tbody>
            </table>
          </div>
        </div>

        <table style="width:100%;border-collapse:collapse;font-size:14px;margin-bottom:20px">
          {_row('Reference', f'<span style="color:#6366f1;font-weight:700">{kase["reference"]}</span>')}
          {_row('Entity', kase.get('entity_name') or kase.get('entity',''))}
          {_row('Period', kase.get('period',''))}
          {_row('Uploaded by', kase.get('uploaded_by_name') or '—')}
          {_row('Total consultants', str(check.get('consultantCount','—')))}
        </table>

        <a href="{consultant_url}" style="display:inline-block;background:#d97706;color:#fff;padding:12px 28px;border-radius:8px;text-decoration:none;font-weight:600;font-size:14px">
          Open Consultant Database →
        </a>
        <p style="color:#999;font-size:12px;margin-top:16px">
          Update the flagged consultant records, then notify the preparer to re-upload.
        </p>
    """))


# ─── AP (vendor bills) ──────────────────────────────────────────────────────

def _ap_rows(req: dict) -> str:
    import html as _h
    ccy = req.get("currency", "")
    return "".join([
        _row("Reference", _h.escape(req.get("reference", ""))),
        _row("Entity", _h.escape(req.get("entity_name") or req.get("entity", ""))),
        _row("Vendor", _h.escape(req.get("vendor_name", ""))),
        _row("Invoice", f"{_h.escape(req.get('invoice_number', ''))} · due {str(req.get('due_date', ''))[:10]}"),
        *([_row("Invoice total", f"{ccy} {float(req.get('gross_amount') or 0):,.2f}")] if req.get("tax_total") or req.get("wht_amount") else []),
        *([_row("Withholding tax", f"{_h.escape(req.get('wht_label') or '')} − {ccy} {float(req['wht_amount']):,.2f}")] if req.get("wht_amount") else []),
        _row("Due to vendor", f"{ccy} {float(req.get('total_amount') or 0):,.2f}"),
        _row("Purpose", _h.escape(req.get("business_purpose", ""))),
        _row("Prepared by", _h.escape(req.get("prepared_by_name", ""))),
        *([_row("Reviewed by", _h.escape(req["reviewer_name"]))] if req.get("reviewer_name") else []),
    ])


def email_ap_approval(to: str, name: str, role: str, req: dict, review_url: str) -> None:
    """Ask an approver to review an AP request. The link opens the request;
    approving or rejecting is a button press on that page."""
    ccy = req.get("currency", "")
    _send(to, f"[APEX AP] {req.get('reference')} — {role} approval: {req.get('vendor_name')} "
              f"{ccy} {float(req.get('total_amount') or 0):,.2f}", _wrap(f"""
        <h2 style="font-size:20px;font-weight:700;color:#111;margin:0 0 8px">Vendor bill for your approval</h2>
        <p style="color:#555;font-size:14px;margin:0 0 16px">Hi {name}, this vendor invoice needs your approval as {role}.</p>
        <table style="width:100%;font-size:14px;border-collapse:collapse;margin-bottom:20px">{_ap_rows(req)}</table>
        <a href="{review_url}" style="display:inline-block;background:#6366f1;color:#fff;padding:12px 28px;border-radius:8px;text-decoration:none;font-weight:600;font-size:14px">Review and approve</a>
    """))


def email_ap_outcome(to: str, req: dict, title: str, body: str) -> None:
    import html as _h
    _send(to, f"[APEX AP] {req.get('reference')} — {title}", _wrap(f"""
        <h2 style="font-size:20px;font-weight:700;color:#111;margin:0 0 8px">{_h.escape(title)}</h2>
        <p style="color:#555;font-size:14px;margin:0 0 16px">{_h.escape(body)}</p>
        <table style="width:100%;font-size:14px;border-collapse:collapse">{_ap_rows(req)}</table>
        <p style="margin-top:20px"><a href="{APP_URL}/ap/{req.get('id')}">Open in APEX</a></p>
    """))


def _pr_rows(pr: dict) -> str:
    import html as _h
    ccy = pr.get("currency", "")
    return "".join([
        _row("Reference", _h.escape(pr.get("reference", ""))),
        _row("Entity", _h.escape(pr.get("entity_name") or pr.get("entity", ""))),
        _row("What", _h.escape(pr.get("title", ""))),
        _row("Vendor", _h.escape(pr.get("vendor_name") or "Not chosen yet")),
        _row("Estimated total", f"{ccy} {float(pr.get('total_amount') or 0):,.2f}"),
        _row("Needed by", str(pr.get("needed_by", ""))[:10]),
        _row("Justification", _h.escape(pr.get("business_purpose", ""))),
        _row("Requested by", _h.escape(pr.get("prepared_by_name", ""))),
        *([_row("Reviewed by", _h.escape(pr["reviewer_name"]))] if pr.get("reviewer_name") else []),
    ])


def email_pr_approval(to: str, name: str, role: str, pr: dict, review_url: str) -> None:
    """Ask an approver to approve a purchase request (before anything is bought)."""
    ccy = pr.get("currency", "")
    _send(to, f"[APEX PR] {pr.get('reference')} — {role} approval: {pr.get('title')} "
              f"{ccy} {float(pr.get('total_amount') or 0):,.2f}", _wrap(f"""
        <h2 style="font-size:20px;font-weight:700;color:#111;margin:0 0 8px">Purchase request for your approval</h2>
        <p style="color:#555;font-size:14px;margin:0 0 16px">Hi {name}, this purchase needs your approval as {role}
        before a purchase order is issued.</p>
        <table style="width:100%;font-size:14px;border-collapse:collapse;margin-bottom:20px">{_pr_rows(pr)}</table>
        <a href="{review_url}" style="display:inline-block;background:#6366f1;color:#fff;padding:12px 28px;border-radius:8px;text-decoration:none;font-weight:600;font-size:14px">Review and approve</a>
    """))


def email_pr_outcome(to: str, pr: dict, title: str, body: str) -> None:
    import html as _h
    _send(to, f"[APEX PR] {pr.get('reference')} — {title}", _wrap(f"""
        <h2 style="font-size:20px;font-weight:700;color:#111;margin:0 0 8px">{_h.escape(title)}</h2>
        <p style="color:#555;font-size:14px;margin:0 0 16px">{_h.escape(body)}</p>
        <table style="width:100%;font-size:14px;border-collapse:collapse">{_pr_rows(pr)}</table>
        <p style="margin-top:20px"><a href="{APP_URL}/ap/pr/{pr.get('id')}">Open in APEX</a></p>
    """))


def email_ap_payment_approval(to: str, name: str, batch: dict, review_url: str) -> None:
    """Ask the payment approver to release an AP payment batch."""
    import html as _h
    ccy = batch.get("currency", "")
    vendors = "".join(_row(_h.escape(p["vendorName"]), f"{p['currency']} {float(p['amount']):,.2f}")
                      for p in batch.get("payees") or [])
    _send(to, f"[APEX AP] Payment {batch.get('reference')} — {batch.get('entity')} "
              f"{str(batch.get('payout_date'))[:10]}: {ccy} {float(batch.get('total_amount') or 0):,.2f}", _wrap(f"""
        <h2 style="font-size:20px;font-weight:700;color:#111;margin:0 0 8px">Vendor payment for your approval</h2>
        <p style="color:#555;font-size:14px;margin:0 0 16px">Hi {name}, {_h.escape(batch.get('entity', ''))} vendor
        payments for {str(batch.get('payout_date'))[:10]} need your approval before the bank file is released.</p>
        <table style="width:100%;font-size:14px;border-collapse:collapse;margin-bottom:20px">{vendors}</table>
        <a href="{review_url}" style="display:inline-block;background:#6366f1;color:#fff;padding:12px 28px;border-radius:8px;text-decoration:none;font-weight:600;font-size:14px">Review and approve</a>
    """))


def email_ap_inbox(to: list, item: dict, title: str, body: str, link: str, button: str) -> None:
    """An emailed vendor invoice is ready to submit, or needs a person."""
    import html as _h
    ccy = item.get("currency") or ""
    rows = "".join([
        _row("From", _h.escape(item.get("from_name") or item.get("from_address") or "")),
        _row("Subject", _h.escape(item.get("subject") or "")),
        _row("File", _h.escape(item.get("document_name") or "")),
        *([_row("Entity", _h.escape(item["entity"]))] if item.get("entity") else []),
        *([_row("Vendor", _h.escape(item["vendor_name"]))] if item.get("vendor_name") else []),
        *([_row("Invoice", _h.escape(item["invoice_number"]))] if item.get("invoice_number") else []),
        *([_row("Total", f"{_h.escape(ccy)} {float(item['total_amount']):,.2f}")] if item.get("total_amount") else []),
    ])
    _send(to, f"[APEX AP Inbox] {title}: {item.get('vendor_name') or item.get('from_address') or ''} "
              f"{item.get('invoice_number') or ''}".rstrip(), _wrap(f"""
        <h2 style="font-size:20px;font-weight:700;color:#111;margin:0 0 8px">{_h.escape(title)}</h2>
        <p style="color:#555;font-size:14px;margin:0 0 16px">{_h.escape(body)}</p>
        <table style="width:100%;font-size:14px;border-collapse:collapse;margin-bottom:20px">{rows}</table>
        <a href="{link}" style="display:inline-block;background:#6366f1;color:#fff;padding:12px 28px;border-radius:8px;text-decoration:none;font-weight:600;font-size:14px">{_h.escape(button)}</a>
    """))


def email_ap_inbox_stale(to: list, mailbox: str, minutes: int, last_error: str = "") -> None:
    import html as _h
    _send(to, f"[APEX AP Inbox] Mailbox {mailbox} has not been checked for {minutes} minutes", _wrap(f"""
        <h2 style="font-size:20px;font-weight:700;color:#111;margin:0 0 8px">Invoices may not be arriving in APEX</h2>
        <p style="color:#555;font-size:14px;margin:0 0 16px">APEX last checked {_h.escape(mailbox)}
        {minutes} minutes ago. Until it is checked again, invoices emailed there are not reaching the AP Inbox.
        If APEX reads the mailbox itself, check the mailbox password on Vercel (AP_INBOX_IMAP_PASSWORD), for example
        after a password change; if a Gmail script sends it, check the script's executions and authorisation.</p>
        {f'<p style="color:#b91c1c;font-size:14px">Last error: {_h.escape(last_error)}</p>' if last_error else ''}
        <a href="{APP_URL}/ap/inbox">Open the AP Inbox</a>
    """))
