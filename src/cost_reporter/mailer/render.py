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


UP = "color: #C00000;"
DOWN = "color: #2E7D32;"


def _management_table(report, summary: bool = False) -> str:
    from ..changes import highlight, management_columns, row_change, visible_rows

    plan = report.plan
    columns = management_columns(plan, summary)
    rows = visible_rows(report.management, plan, summary)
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
    for column in columns:
        if column.kind == "pct":
            parts.append(f'<th style="{HEADER}">% change<br>vs {_e(change_previous_label(plan))}</th>')
        else:
            parts.append(f'<th style="{HEADER}">Total Cost (&#8377;)<br>{_e(column.label)}</th>')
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
            for column in columns:
                if column.kind == "pct":
                    text = row_change(row, plan)[3]
                    direction = highlight(row, plan, report.config)
                    colour = UP if direction == "up" else DOWN if direction == "down" else ""
                    parts.append(f'<td style="{NUMBER} {style} {colour}">{_e(text)}</td>')
                else:
                    parts.append(f'<td style="{NUMBER} {style}">{format_inr(row.values.get(column.label, 0.0))}</td>')
            parts.append("</tr>")
    parts.append("</table>")
    return "".join(parts)


def change_previous_label(plan) -> str:
    from ..changes import change_pair

    return change_pair(plan)[1].label


def _change_rows(frame: pd.DataFrame) -> list[list[str]]:
    rows = []
    for record in frame.to_dict("records"):
        rows.append(
            [
                record["Owner"],
                record["Service / Line Item"],
                format_inr(record["Previous"]),
                format_inr(record["Current"]),
                format_inr(record["Change"]),
                record["Change % text"],
            ]
        )
    return rows


def _biggest_changes_html(report) -> str:
    result = report.extra.get("biggest_changes")
    if result is None:
        return ""
    headers = ["Owner", "Service / Line Item", f"{_e(result.previous.label)} (&#8377;)", f"{_e(result.current.label)} (&#8377;)", "Change (&#8377;)", "Change %"]
    parts = [f'<p style="{FONT} font-weight: bold;">Biggest changes, {_e(result.current.label)} vs {_e(result.previous.label)}</p>']
    if result.minimum > 0:
        parts.append(f'<p style="{FONT} color: #595959;">Lines where the current or previous cost is at least &#8377;{format_inr(result.minimum)}.</p>')
    sections = (("Largest increases", result.increases), ("Largest decreases", result.decreases), ("New cost lines", result.new_lines))
    shown = False
    for title, frame in sections:
        if frame.empty:
            continue
        shown = True
        parts.append(f'<p style="{FONT}">{title}</p>')
        parts.append(_simple_table(headers, _change_rows(frame), {2, 3, 4, 5}))
    if not shown:
        parts.append(f'<p style="{FONT}">No line changed.</p>')
    return "".join(parts)


def _anomalies_html(report) -> str:
    from ..anomalies import email_items

    frame = report.extra.get("anomalies")
    if frame is None:
        return ""
    day = report.plan.report_day
    parts = [f'<p style="{FONT} font-weight: bold;">Anomalies to question, {day:%d %b %Y}</p>']
    if frame.empty:
        parts.append(f'<p style="{FONT}">No anomalies detected.</p>')
        return "".join(parts)
    items = email_items(frame, report.config.changes.anomaly_email_max)
    rows = [[r["Owner"], r["Service / Line Item"], format_inr(r["Report day"]), format_inr(r["Excess"]), r["Reason"]] for r in items.to_dict("records")]
    parts.append(_simple_table(["Owner", "Service / Line Item", "Cost (&#8377;)", "Above usual (&#8377;)", "Why it is flagged"], rows, {2, 3}))
    remaining = frame.groupby(["Owner", "Service / Line Item"]).ngroups - len(items)
    if remaining > 0:
        parts.append(f'<p style="{FONT} color: #595959;">{remaining} more on the Movers and Anomalies sheet.</p>')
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


def _label_table(columns: list[str], rows: list[dict], cost_header: str) -> str:
    parts = [f'<table style="border-collapse: collapse; {FONT}"><tr>']
    parts.append("".join(f'<th style="{HEADER}">{cost_header if c == "Cost" else _e(c)}</th>' for c in columns))
    parts.append("</tr>")
    for row in rows:
        parts.append("<tr>")
        for column in columns:
            style = NUMBER if column == "Cost" else CELL
            parts.append(f'<td style="{style}">{_e(row[column])}</td>')
        parts.append("</tr>")
    parts.append("</table>")
    return "".join(parts)


def _new_labels_html(report) -> str:
    from ..new_labels import SHEET_NAME, email_missing_rows, email_rows

    checks = report.extra.get("new_labels") or []
    if not checks:
        return ""
    parts = [f'<p style="{FONT} font-weight: bold;">Label changes</p>']
    for check in checks:
        parts.append(f'<p style="{FONT}">{_e(check.name)} check, {_e(check.headline)}</p>')
        rows = email_rows(check)
        if rows:
            parts.append(f'<p style="{FONT}">New labels</p>')
            parts.append(_label_table(["Label key", "Label value", "Portfolio", "Cost", "Seen earlier"], rows, "Cost (&#8377;)"))
            if check.count > len(rows):
                parts.append(f'<p style="{FONT} color: #595959;">{check.count - len(rows)} more on the {SHEET_NAME} sheet.</p>')
        missing = email_missing_rows(check)
        if missing:
            parts.append(f'<p style="{FONT}">Missing labels (present in {_e(check.previous.label)}, not in {_e(check.current.label)})</p>')
            parts.append(_label_table(["Label key", "Label value", "Portfolio", "Cost", "Key still used"], missing, "Cost before (&#8377;)"))
            if check.missing_count > len(missing):
                parts.append(f'<p style="{FONT} color: #595959;">{check.missing_count - len(missing)} more on the {SHEET_NAME} sheet.</p>')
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
        several = "Model" in result.actuals.columns and result.actuals["Model"].nunique() > 1
        for record in result.actuals.to_dict("records"):
            saving = record.get("GSU saving (negative = overspend)")
            util = record.get("Utilisation")
            rows.append(
                [
                    f"{record['Model']}, {record['Period']}" if several else record["Period"],
                    "" if util is None or pd.isna(util) else f"{util:.1%}",
                    format_inr(record["GSU cost"]),
                    "" if saving is None or pd.isna(saving) else format_inr(saving),
                    "" if record.get("Shared cost (estimate)") is None or pd.isna(record.get("Shared cost (estimate)")) else format_inr(record["Shared cost (estimate)"]),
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
    basis = f"Usage cost in INR on {config.time_basis}, before credits; tax and adjustments excluded."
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
        f"{_biggest_changes_html(report)}"
        f"{_anomalies_html(report)}"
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
    lines.extend(_management_text(report))
    biggest = report.extra.get("biggest_changes")
    if biggest is not None and not biggest.increases.empty:
        lines.append("")
        lines.append(f"Largest increases, {biggest.current.label} vs {biggest.previous.label}:")
        for record in biggest.increases.to_dict("records"):
            lines.append(f"- {record['Owner']} | {record['Service / Line Item']} | {format_inr(record['Previous'])} to {format_inr(record['Current'])} ({record['Change % text']})")
    anomaly_frame = report.extra.get("anomalies")
    if anomaly_frame is not None and not anomaly_frame.empty:
        from ..anomalies import email_items

        lines.append("")
        lines.append("Anomalies to question:")
        for record in email_items(anomaly_frame, report.config.changes.anomaly_email_max).to_dict("records"):
            lines.append(f"- {record['Owner']} | {record['Service / Line Item']} | {record['Reason']}")
    result = report.extra.get("gsu")
    if _gsu_in_email(report) and result.available:
        lines.append("")
        lines.append(f"GSU economics, {report.plan.main_period.label}:")
        lines.extend(f"- {key}: {value}" for key, value in result.summary)
    checks = report.extra.get("new_labels") or []
    if checks:
        lines.append("")
        lines.append("Label changes:")
        lines.extend(f"- {check.name} check, {check.headline}" for check in checks)
    lines.append("")
    lines.append("Points to review:")
    lines.extend(f"- {flag}" for flag in flags or ["No data-quality issues detected."])
    return report.subject, body, "\n".join(lines)


def _management_text(report, summary: bool = False) -> list[str]:
    from ..changes import management_columns, row_change, visible_rows

    plan = report.plan
    columns = management_columns(plan, summary)
    header = ["Portfolio", "Service / Line Item"] + [c.header for c in columns]
    lines = [" | ".join(header)]
    for row in visible_rows(report.management, plan, summary):
        cells = [row.group, row.line]
        for column in columns:
            if column.kind == "pct":
                cells.append(row_change(row, plan)[3])
            else:
                cells.append(format_inr(row.values.get(column.label, 0.0)))
        lines.append(" | ".join(cells))
    return lines


def summary_subject(report) -> str:
    from ..changes import change_pair

    plan = report.plan
    email = report.config.email
    current = change_pair(plan)[0]
    if plan.report_type == "monthly":
        subject = f"{email.summary_monthly_subject} | {current.label}"
    else:
        label = current.label[len("Week "):] if current.label.startswith("Week ") else current.label
        subject = f"{email.summary_weekly_subject} | {label}"
    check = report.extra.get("data_check")
    if check and check.get("failed"):
        subject += " | Data check failed"
    elif report.provisional:
        subject += " | Provisional"
    return subject


def render_summary_email(report) -> tuple[str, str, str]:
    from ..changes import change_pair

    plan = report.plan
    config = report.config
    current = change_pair(plan)[0]
    total = report.grand_totals.get(current.label, 0.0)
    if plan.report_type == "monthly":
        sentence = f"The total GCP cost for {current.label} is INR {format_inr(total)}."
        html_sentence = f"The total GCP cost for {_e(current.label)} is &#8377;{format_inr(total)}."
    else:
        label = current.label[len("Week "):] if current.label.startswith("Week ") else current.label
        sentence = f"The total GCP cost for the week {label} is INR {format_inr(total)}."
        html_sentence = f"The total GCP cost for the week {_e(label)} is &#8377;{format_inr(total)}."
    footnote = ""
    if config.email.summary_include_footnote and config.management_footnote:
        footnote = f'<p style="{FONT}">{_e(config.management_footnote)}</p>'
    body = (
        f'<html><body style="{FONT}">'
        f"<p>Hello,</p>"
        f"<p>{html_sentence}</p>"
        f"{_management_table(report, summary=True)}"
        f"{footnote}"
        f'<p style="{FONT} color: #595959;">This report was generated automatically.</p>'
        f"</body></html>"
    )
    lines = ["Hello,", "", sentence, ""]
    lines.extend(_management_text(report, summary=True))
    if footnote:
        lines.extend(["", config.management_footnote])
    return summary_subject(report), body, "\n".join(lines)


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
