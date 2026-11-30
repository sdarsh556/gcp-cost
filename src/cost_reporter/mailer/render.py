from __future__ import annotations

import html
from datetime import date

import pandas as pd

from ..text import format_inr

FONT = "font-family: Calibri, Arial, sans-serif; font-size: 13px; color: #222222;"
CELL = "border: 1px solid #BFBFBF; padding: 4px 8px;"
HEADER = f"{CELL} background-color: #1F3864; color: #FFFFFF; font-weight: bold; text-align: center;"
NUMBER = f"{CELL} text-align: right; white-space: nowrap;"
TOTAL = "background-color: #D9E1F2; font-weight: bold;"
GRAND = "background-color: #B4C6E7; font-weight: bold;"


def _e(value) -> str:
    return html.escape("" if value is None else str(value))


def _management_table(report) -> str:
    labels = [p.label for p in report.plan.periods]
    rows = report.management
    segments = []
    for row in rows:
        grouped = row.section not in ("central", "grand")
        if grouped and segments and segments[-1][0].section == row.section and segments[-1][0].group == row.group:
            segments[-1].append(row)
        else:
            segments.append([row])

    parts = [f'<table style="border-collapse: collapse; {FONT}">']
    parts.append("<tr>")
    parts.append(f'<th style="{HEADER}">Portfolio</th><th style="{HEADER}">Service / Line Item</th>')
    for label in labels:
        parts.append(f'<th style="{HEADER}">Total Cost (&#8377;)<br>{_e(label)}</th>')
    parts.append("</tr>")
    for segment in segments:
        for position, row in enumerate(segment):
            style = GRAND if row.kind == "grand" else TOTAL if row.kind == "total" else ""
            parts.append("<tr>")
            if position == 0:
                span = f' rowspan="{len(segment)}"' if len(segment) > 1 else ""
                group_style = GRAND if row.kind == "grand" else "font-weight: bold; vertical-align: middle;"
                parts.append(f'<td style="{CELL} {group_style}"{span}>{_e(row.group)}</td>')
            parts.append(f'<td style="{CELL} {style}">{_e(row.line)}</td>')
            for label in labels:
                parts.append(f'<td style="{NUMBER} {style}">{format_inr(row.values.get(label, 0.0))}</td>')
            parts.append("</tr>")
    parts.append("</table>")
    return "".join(parts)


def _headline_table(report) -> str:
    frame: pd.DataFrame = report.headline
    parts = [f'<table style="border-collapse: collapse; {FONT}">']
    parts.append("<tr>" + "".join(f'<th style="{HEADER}">{h}</th>' for h in ("Period", "Amount (&#8377;)", "Compared with", "Comparison (&#8377;)", "Change (&#8377;)", "Change %")) + "</tr>")
    for record in frame.to_dict("records"):
        change_pct = record.get("Change %")
        pct = "" if change_pct is None or pd.isna(change_pct) else f"{change_pct:+.1%}"
        comparison = record.get("Comparison amount")
        change = record.get("Change")
        parts.append(
            "<tr>"
            f'<td style="{CELL}">{_e(record["Period"])}</td>'
            f'<td style="{NUMBER}">{format_inr(record["Amount"])}</td>'
            f'<td style="{CELL}">{_e(record["Compared with"])}</td>'
            f'<td style="{NUMBER}">{"" if comparison is None or pd.isna(comparison) else format_inr(comparison)}</td>'
            f'<td style="{NUMBER}">{"" if change is None or pd.isna(change) else format_inr(change)}</td>'
            f'<td style="{NUMBER}">{pct}</td>'
            "</tr>"
        )
    parts.append("</table>")
    return "".join(parts)


def _new_labels_html(report) -> str:
    from ..new_labels import email_rows

    checks = report.extra.get("new_labels") or []
    if not checks:
        return ""
    parts = [f'<p style="{FONT} font-weight: bold;">New labels</p>']
    columns = ["Label key", "Label value", "Portfolio", "Cost", "Seen earlier"]
    for check in checks:
        parts.append(f'<p style="{FONT}">{_e(check.name)} check, {_e(check.headline)}</p>')
        rows = email_rows(check)
        if not rows:
            continue
        parts.append(f'<table style="border-collapse: collapse; {FONT}"><tr>')
        parts.append("".join(f'<th style="{HEADER}">{"Cost (&#8377;)" if c == "Cost" else _e(c)}</th>' for c in columns))
        parts.append("</tr>")
        for row in rows:
            parts.append("<tr>")
            for column in columns:
                style = NUMBER if column == "Cost" else CELL
                parts.append(f'<td style="{style}">{_e(row[column])}</td>')
            parts.append("</tr>")
        parts.append("</table>")
        if check.count > len(rows):
            parts.append(f'<p style="{FONT} color: #595959;">{check.count - len(rows)} more on the New Labels sheet.</p>')
    return "".join(parts)


def _intro(report) -> str:
    plan = report.plan
    if plan.report_type == "monthly":
        return f"Please find below the GCP cost for the month of {plan.main_period.label}."
    if plan.report_type == "weekly":
        return f"Please find below the GCP cost for {plan.period('day').label}, {plan.period('week').label} and month to date ({plan.period('mtd').label})."
    return f"Please find below the GCP cost for {plan.period('day').label} and month to date ({plan.period('mtd').label})."


def render_email(report, attachment: tuple[bool, str] | None = None) -> tuple[str, str, str]:
    config = report.config
    attachment_note = attachment[1] if attachment else "The attached workbook contains the full analysis."
    basis = f"Usage cost in INR on {config.timezone} days, before credits; tax and adjustments excluded."
    flags = report.flags
    flag_html = "".join(f"<li>{_e(flag)}</li>" for flag in flags) or "<li>No data-quality issues detected.</li>"
    footnote = f'<p style="{FONT}">{_e(config.management_footnote)}</p>' if config.management_footnote else ""
    status = report.completeness.get("status", "Not checked") if report.completeness else "Not checked"
    body = (
        f'<html><body style="{FONT}">'
        f"<p>Hello,</p>"
        f"<p>{_e(_intro(report))} {basis}</p>"
        f"{_headline_table(report)}"
        f"<p></p>"
        f"{_management_table(report)}"
        f"{footnote}"
        f"{_new_labels_html(report)}"
        f'<p style="{FONT} font-weight: bold;">Points to review</p>'
        f'<ul style="{FONT}">{flag_html}</ul>'
        f'<p style="{FONT} color: #595959;">Data completeness: {_e(status)}. {_e(attachment_note)} '
        f"This report was generated automatically.</p>"
        f"</body></html>"
    )

    lines = ["Hello,", "", f"{_intro(report)} {basis}", ""]
    for record in report.headline.to_dict("records"):
        lines.append(f"{record['Period']}: INR {format_inr(record['Amount'])}")
    lines.append("")
    labels = [p.label for p in report.plan.periods]
    for row in report.management:
        values = " | ".join(format_inr(row.values.get(label, 0.0)) for label in labels)
        lines.append(f"{row.group} | {row.line} | {values}")
    checks = report.extra.get("new_labels") or []
    if checks:
        lines.append("")
        lines.append("New labels:")
        lines.extend(f"- {check.name} check, {check.headline}" for check in checks)
    lines.append("")
    lines.append("Points to review:")
    lines.extend(f"- {flag}" for flag in flags or ["No data-quality issues detected."])
    return report.subject, body, "\n".join(lines)


def render_failure(prefix: str, run_date: date, error: str) -> tuple[str, str, str]:
    subject = f"{prefix} | FAILED | run {run_date:%d %b %Y}"
    text = f"The GCP cost report for run date {run_date:%d %b %Y} failed.\n\n{error}\n\nCheck the Cloud Run job logs for details."
    body = (
        f'<html><body style="{FONT}">'
        f"<p>The GCP cost report for run date {run_date:%d %b %Y} failed.</p>"
        f'<pre style="font-family: Consolas, monospace; font-size: 12px; background: #F2F2F2; padding: 8px;">{_e(error)}</pre>'
        f"<p>Check the Cloud Run job logs for details.</p>"
        f"</body></html>"
    )
    return subject, body, text
