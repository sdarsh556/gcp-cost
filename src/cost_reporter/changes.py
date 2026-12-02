from __future__ import annotations

from dataclasses import dataclass

import pandas as pd

from .config import AppConfig
from .periods import DAILY, MONTHLY, WEEKLY, Period, ReportPlan

ZERO = 0.005
NEW = "New"


@dataclass(frozen=True)
class Column:
    kind: str
    label: str
    header: str


def change_pair(plan: ReportPlan) -> tuple[Period, Period]:
    if plan.report_type == MONTHLY:
        return plan.period("month"), plan.period("prev_month")
    if plan.report_type == WEEKLY:
        return plan.period("week"), plan.period("prev_week")
    return plan.period("day"), plan.period("prev_day")


def management_columns(plan: ReportPlan, summary: bool = False) -> list[Column]:
    current, previous = change_pair(plan)
    pct = Column("pct", "% change", f"% change vs {previous.label}")
    if summary:
        return [Column("value", current.label, f"Total Cost ({current.label})"), pct]
    if plan.report_type == DAILY:
        mtd = plan.period("mtd")
        return [
            Column("value", previous.label, f"Total Cost ({previous.label})"),
            Column("value", current.label, f"Total Cost ({current.label})"),
            pct,
            Column("value", mtd.label, f"Total Cost ({mtd.label})"),
        ]
    if plan.report_type == WEEKLY:
        return [
            Column("value", plan.period("day").label, f"Total Cost ({plan.period('day').label})"),
            Column("value", current.label, f"Total Cost ({current.label})"),
            pct,
            Column("value", plan.period("mtd").label, f"Total Cost ({plan.period('mtd').label})"),
        ]
    return [Column("value", current.label, f"Total Cost ({current.label})"), pct]


def pct_change(current: float, previous: float) -> tuple[float | None, str]:
    if abs(previous) < ZERO:
        if abs(current) < ZERO:
            return None, ""
        return None, NEW
    value = (current - previous) / previous
    return value, f"{value:+.1%}"


def row_change(row, plan: ReportPlan) -> tuple[float, float, float | None, str]:
    current, previous = change_pair(plan)
    cur = float(row.values.get(current.label, 0.0))
    prev = float(row.values.get(previous.label, 0.0))
    value, text = pct_change(cur, prev)
    return cur, prev, value, text


def highlight(row, plan: ReportPlan, config: AppConfig) -> str:
    cur, prev, value, text = row_change(row, plan)
    minimum = max(config.changes.min_amount(plan.report_type), ZERO)
    if text == NEW and cur >= minimum:
        return "up"
    if value is None:
        return ""
    if cur - prev >= minimum:
        return "up"
    if prev - cur >= minimum:
        return "down"
    return ""


def _line_rows(rows, plan: ReportPlan) -> pd.DataFrame:
    records = []
    for row in rows:
        if row.kind != "line":
            continue
        cur, prev, value, text = row_change(row, plan)
        records.append(
            {
                "Owner": row.group,
                "Service / Line Item": row.line,
                "Previous": prev,
                "Current": cur,
                "Change": cur - prev,
                "Change %": value,
                "Change % text": text,
            }
        )
    return pd.DataFrame(records, columns=["Owner", "Service / Line Item", "Previous", "Current", "Change", "Change %", "Change % text"])


@dataclass
class BiggestChanges:
    current: Period
    previous: Period
    minimum: float
    increases: pd.DataFrame
    decreases: pd.DataFrame
    new_lines: pd.DataFrame


def biggest_changes(rows, plan: ReportPlan, config: AppConfig) -> BiggestChanges:
    current, previous = change_pair(plan)
    settings = config.changes
    minimum = settings.min_amount(plan.report_type)
    lines = _line_rows(rows, plan)
    sizeable = lines[(lines["Current"] >= minimum) | (lines["Previous"] >= minimum)]
    existing = sizeable[sizeable["Change %"].notna()]
    increases = existing[existing["Change"] >= ZERO].sort_values(["Change %", "Change"], ascending=[False, False]).head(settings.top_increases)
    decreases = existing[existing["Change"] <= -ZERO].sort_values(["Change %", "Change"], ascending=[True, True]).head(settings.top_decreases)
    new_lines = lines[(lines["Change % text"] == NEW) & (lines["Current"] >= max(minimum, ZERO))].sort_values("Current", ascending=False).head(settings.top_new)
    return BiggestChanges(
        current=current,
        previous=previous,
        minimum=minimum,
        increases=increases.reset_index(drop=True),
        decreases=decreases.reset_index(drop=True),
        new_lines=new_lines.reset_index(drop=True),
    )


def for_sheet(frame: pd.DataFrame, result: BiggestChanges) -> pd.DataFrame:
    if frame.empty:
        return pd.DataFrame(columns=["Owner", "Service / Line Item", result.previous.label, result.current.label, "Change", "Change %"])
    out = frame.rename(columns={"Previous": result.previous.label, "Current": result.current.label})
    return out[["Owner", "Service / Line Item", result.previous.label, result.current.label, "Change", "Change %"]]


SHOWN_ZERO = 0.5


def visible_rows(rows, plan: ReportPlan, summary: bool = False) -> list:
    labels = [c.label for c in management_columns(plan, summary) if c.kind == "value"]
    previous = change_pair(plan)[1]
    cost_labels = [label for label in labels if label != previous.label] or labels

    def shown(row) -> bool:
        return any(abs(float(row.values.get(label, 0.0))) >= SHOWN_ZERO for label in cost_labels)

    lines_kept: dict[tuple[str, str], int] = {}
    for row in rows:
        if row.kind == "line" and shown(row):
            key = (row.section, row.group)
            lines_kept[key] = lines_kept.get(key, 0) + 1
    result = []
    for row in rows:
        if row.kind == "grand":
            result.append(row)
        elif row.kind == "line":
            if shown(row):
                result.append(row)
        elif lines_kept.get((row.section, row.group), 0) or shown(row):
            result.append(row)
    return result


def management_frame(rows, plan: ReportPlan, summary: bool = False) -> pd.DataFrame:
    columns = management_columns(plan, summary)
    records = []
    for row in visible_rows(rows, plan, summary):
        record = {"Portfolio": row.group, "Service / Line Item": row.line}
        for column in columns:
            if column.kind == "pct":
                value, text = row_change(row, plan)[2:]
                record[column.header] = text
            else:
                record[column.header] = float(row.values.get(column.label, 0.0))
        records.append(record)
    return pd.DataFrame(records, columns=["Portfolio", "Service / Line Item"] + [c.header for c in columns])
