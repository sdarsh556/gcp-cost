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


def _simple_table(headers: list[str], rows: list[list[str]], numeric: set[int]) -> str:
    parts = [f'<table style="border-collapse: collapse; {FONT}"><tr>']
    parts.append("".join(f'<th style="{HEADER}">{h}</th>' for h in headers))
    parts.append("</tr>")
    for row in rows:
        style_total = TOTAL if row and str(row[0]) == "Total" else ""
        parts.append("<tr>")
        for index, value in enumerate(row):
            style = NUMBER if index in numeric else CELL
            parts.append(f'<td style="{style} {style_total}">{_e(value)}</td>')
        parts.append("</tr>")
    parts.append("</table>")
    return "".join(parts)


def _pct(value) -> str:
    return "" if value is None or pd.isna(value) else f"{value:+.1%}"


def _tokens_html(report) -> str:
    table = report.extra.get("tokens_email")
    if table is None or len(table) == 0:
        return ""
    headers = []
    for column in table.columns:
        headers.append("Cost per 1M tokens (&#8377;)" if column == "Cost per 1M tokens" else _e(column))
    rows = []
    for record in table.to_dict("records"):
        row = []
        for column in table.columns:
            value = record[column]
            if column == "Owner":
                row.append(str(value))
            elif column.startswith("Tokens (M)"):
                row.append(f"{value:,.2f}")
            elif column.startswith("Change"):
                row.append(_pct(value))
            else:
                row.append("" if value is None or pd.isna(value) else format_inr(value, 2))
        rows.append(row)
    totals = ["Total"]
    for column in table.columns[1:]:
        if column.startswith("Tokens (M)"):
            totals.append(f"{table[column].sum():,.2f}")
        else:
            totals.append("")
    rows.append(totals)
    numeric = set(range(1, len(table.columns)))
    return (
        f'<p style="{FONT} font-weight: bold;">Billed tokens by owner</p>'
        f'<p style="{FONT}">Pay-as-you-go tokens from billing, in millions. Tokens served by the GSUs are not billed per token; see the GSU Economics sheet.</p>'
        + _simple_table(headers, rows, numeric)
    )


def _gsu_in_email(report) -> bool:
    return bool(report.config.email.include_gsu_section) and report.extra.get("gsu") is not None


def _email_flags(report) -> list[str]:
    result = report.extra.get("gsu")
    if result is None or _gsu_in_email(report):
        return list(report.flags)
    excluded = set(result.flags)
    return [flag for flag in report.flags if flag not in excluded]


def _gsu_html(report) -> str:
    if not _gsu_in_email(report):
        return ""
    result = report.extra.get("gsu")
    if not result.available:
        return f'<p style="{FONT} font-weight: bold;">GSU economics</p><p style="{FONT}">{_e(result.flags[0] if result.flags else "Not available.")}</p>'
    main = report.plan.main_period.label
    parts = [f'<p style="{FONT} font-weight: bold;">GSU economics, {_e(main)}</p>']
    parts.append(_simple_table(["Item", "Value"], [[k, v] for k, v in result.summary], {1}))
    if len(result.actuals) > 1:
        rows = []
        for record in result.actuals.to_dict("records"):
            saving = record.get("GSU saving (negative = overspend)")
            util = record.get("Utilisation")
            rows.append(
                [
                    record["Period"],
                    "" if util is None or pd.isna(util) else f"{util:.1%}",
                    format_inr(record["GSU cost"]),
                    "" if saving is None or pd.isna(saving) else format_inr(saving),
                    "" if record.get("Shared cost (estimate)") is None else format_inr(record["Shared cost (estimate)"]),
                ]
            )
        parts.append("<p></p>")
        parts.append(_simple_table(["Period", "Utilisation", "GSU cost (&#8377;)", "GSU saving (&#8377;, negative = overspend)", "Shared cost (&#8377;)"], rows, {1, 2, 3, 4}))
    teams = result.teams
    if teams is not None and len(teams):
        shared = teams[teams["Estimated shared tokens"] > 0].head(10)
        if len(shared):
            rows = [
                [
                    r["Portfolio"],
                    r["Team"],
                    r["Classification"],
                    f"{r['Estimated shared tokens'] / 1e6:,.2f}",
                    format_inr(r["Estimated shared cost"]),
                    "" if r["Estimated shared share"] is None or pd.isna(r["Estimated shared share"]) else f"{r['Estimated shared share']:.0%}",
                ]
                for r in shared.to_dict("records")
            ]
            parts.append(f'<p style="{FONT}">Teams sending shared traffic that bypasses the GSUs (top 10 by estimated shared cost; full list on the GSU Economics sheet):</p>')
            parts.append(_simple_table(["Portfolio", "Team", "Classification", "Shared tokens (M)", "Shared cost (&#8377;)", "Shared share"], rows, {3, 4, 5}))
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
    flags = _email_flags(report)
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
        f"{_tokens_html(report)}"
        f"{_gsu_html(report)}"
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
    result = report.extra.get("gsu")
    if _gsu_in_email(report) and result.available:
        lines.append("")
        lines.append(f"GSU economics, {report.plan.main_period.label}:")
        lines.extend(f"- {key}: {value}" for key, value in result.summary)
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
