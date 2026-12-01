from __future__ import annotations

from dataclasses import dataclass, field

import pandas as pd

from .config import AppConfig
from .model import Block, Sheet
from .normalize import parse_labels_json
from .periods import MONTHLY, Period, ReportPlan
from .text import format_inr, normalize_token

EMAIL_LIMIT = 15
SHEET_NAME = "Label Changes"


@dataclass
class LabelCheck:
    name: str
    current: Period
    previous: Period
    count: int
    new_keys: int
    first_time: int
    per_key: dict[str, int]
    detail: pd.DataFrame = field(default_factory=pd.DataFrame)
    missing: pd.DataFrame = field(default_factory=pd.DataFrame)
    missing_per_key: dict[str, int] = field(default_factory=dict)

    @property
    def missing_count(self) -> int:
        return len(self.missing)

    @property
    def headline(self) -> str:
        parts = []
        if self.count:
            keys = ", ".join(f"{key}: {count}" for key, count in self.per_key.items())
            parts.append(f"{self.count} new label(s) ({keys})")
        else:
            parts.append("no new labels")
        if self.missing_count:
            keys = ", ".join(f"{key}: {count}" for key, count in self.missing_per_key.items())
            parts.append(f"{self.missing_count} missing label(s) ({keys})")
        else:
            parts.append("no missing labels")
        return f"{self.current.label} vs {self.previous.label}: " + "; ".join(parts) + "."


def _checks(plan: ReportPlan) -> list[tuple[str, Period, Period]]:
    if plan.report_type == MONTHLY:
        return [("Month", plan.period("month"), plan.period("prev_month"))]
    checks = [("Day", plan.period("day"), plan.period("prev_day"))]
    if any(p.key == "week" for p in plan.periods):
        checks.append(("Week", plan.period("week"), plan.period("prev_week")))
    return checks


def _as_passed(config: AppConfig, labels_json: str) -> dict[str, list[str]]:
    result: dict[str, list[str]] = {}
    for raw_key, raw_value in parse_labels_json(labels_json):
        token = normalize_token(raw_key)
        canonical = config.key_aliases.get(token, token)
        result.setdefault(canonical, []).append(f"{raw_key}={raw_value}")
    return result


def explode_labels(facts: pd.DataFrame, config: AppConfig) -> pd.DataFrame:
    import json

    subset = facts[facts["project_id"].isin(config.label_projects)]
    records = []
    for payload, labels_json in subset[["lp_all", "labels_json"]].drop_duplicates().itertuples(index=False, name=None):
        try:
            items = json.loads(payload) if payload else {}
        except (TypeError, ValueError):
            items = {}
        passed = _as_passed(config, labels_json)
        for key, value in items.items():
            records.append((payload, labels_json, key, value if value != "" else "(empty)", ", ".join(passed.get(key, []))))
    mapping = pd.DataFrame(records, columns=["lp_all", "labels_json", "Label key", "Label value", "As passed"])
    return subset.merge(mapping, on=["lp_all", "labels_json"], how="inner")


def _in(frame: pd.DataFrame, period: Period) -> pd.DataFrame:
    return frame[(frame["usage_date"] >= pd.Timestamp(period.start)) & (frame["usage_date"] <= pd.Timestamp(period.end))]


def _join(values, limit: int = 5) -> str:
    unique = sorted({str(v) for v in values if str(v)})
    text = ", ".join(unique[:limit])
    return text + (f" and {len(unique) - limit} more" if len(unique) > limit else "")


def _per_key(frame: pd.DataFrame) -> dict[str, int]:
    if frame.empty:
        return {}
    counts = frame.groupby("Label key").size().sort_values(ascending=False)
    return {str(k): int(v) for k, v in counts.items()}


def compute(facts: pd.DataFrame, plan: ReportPlan, config: AppConfig) -> list[LabelCheck]:
    checks = _checks(plan)
    if not checks:
        return []
    exploded = explode_labels(facts, config)
    results = []
    for name, current, previous in checks:
        cur = _in(exploded, current)
        prev = _in(exploded, previous)
        current_pairs = set(zip(cur["Label key"], cur["Label value"]))
        current_keys = set(cur["Label key"])
        previous_pairs = set(zip(prev["Label key"], prev["Label value"]))
        previous_keys = set(prev["Label key"])
        earlier = exploded[exploded["usage_date"] < pd.Timestamp(current.start)]
        earlier_pairs = set(zip(earlier["Label key"], earlier["Label value"]))

        rows = []
        for (key, value), group in cur.groupby(["Label key", "Label value"]):
            if (key, value) in previous_pairs:
                continue
            rows.append(
                {
                    "Check": name,
                    "Period": current.label,
                    "Compared with": previous.label,
                    "Label key": key,
                    "Label value": value,
                    "New key": "Yes" if key not in previous_keys else "No",
                    "Seen earlier in window": "Yes" if (key, value) in earlier_pairs else "No, first time",
                    "As passed": _join(", ".join(group["As passed"]).split(", ")),
                    "Portfolio": _join(group["portfolio_label"]),
                    "Project": _join(group["project_id"]),
                    "First date": group["usage_date"].min().date(),
                    "Cost in period": float(group["amount"].sum()),
                }
            )
        detail = pd.DataFrame(rows)
        if len(detail):
            detail = detail.sort_values(["Label key", "Cost in period"], ascending=[True, False]).reset_index(drop=True)
            new_keys = detail.loc[detail["New key"] == "Yes", "Label key"].nunique()
            first_time = int((detail["Seen earlier in window"] == "No, first time").sum())
        else:
            new_keys, first_time = 0, 0

        gone = []
        for (key, value), group in prev.groupby(["Label key", "Label value"]):
            if (key, value) in current_pairs:
                continue
            gone.append(
                {
                    "Check": name,
                    "Period": current.label,
                    "Compared with": previous.label,
                    "Label key": key,
                    "Label value": value,
                    "Key still used": "Yes, with other values" if key in current_keys else "No, key missing",
                    "As passed": _join(", ".join(group["As passed"]).split(", ")),
                    "Portfolio": _join(group["portfolio_label"]),
                    "Project": _join(group["project_id"]),
                    "Last date seen": group["usage_date"].max().date(),
                    "Cost in previous period": float(group["amount"].sum()),
                }
            )
        missing = pd.DataFrame(gone)
        if len(missing):
            missing = missing.sort_values(["Label key", "Cost in previous period"], ascending=[True, False]).reset_index(drop=True)

        results.append(
            LabelCheck(
                name=name,
                current=current,
                previous=previous,
                count=len(detail),
                new_keys=int(new_keys),
                first_time=first_time,
                per_key=_per_key(detail),
                detail=detail,
                missing=missing,
                missing_per_key=_per_key(missing),
            )
        )
    return results


def build_sheet(checks: list[LabelCheck], plan: ReportPlan, config: AppConfig) -> Sheet:
    projects = ", ".join(config.label_projects)
    summary = pd.DataFrame(
        [
            {
                "Check": c.name,
                "Period": c.current.label,
                "Compared with": c.previous.label,
                "New labels": c.count,
                "New keys": c.new_keys,
                "First time in window": c.first_time,
                "Missing labels": c.missing_count,
                "Keys missing entirely": int((c.missing["Key still used"] == "No, key missing").sum()) if c.missing_count else 0,
            }
            for c in checks
        ]
    )
    by_key = pd.DataFrame(
        [{"Check": c.name, "Period": c.current.label, "Label key": k, "New values": v, "Missing values": c.missing_per_key.get(k, 0)} for c in checks for k, v in c.per_key.items()]
        + [
            {"Check": c.name, "Period": c.current.label, "Label key": k, "New values": 0, "Missing values": v}
            for c in checks
            for k, v in c.missing_per_key.items()
            if k not in c.per_key
        ],
        columns=["Check", "Period", "Label key", "New values", "Missing values"],
    )
    details = [c.detail for c in checks if len(c.detail)]
    detail = pd.concat(details, ignore_index=True) if details else pd.DataFrame()
    gone = [c.missing for c in checks if c.missing_count]
    missing = pd.concat(gone, ignore_index=True) if gone else pd.DataFrame()
    note = (
        f"A label is a key and value after normalization, counted in {projects}. It is new when it appears in the period "
        f"but not in the period it is compared with, and missing when it appeared in the compared period but not in this one. "
        f"'Seen earlier in window' shows whether a new label appeared at any time since {plan.window_start:%d %b %Y}, "
        f"which separates labels that are genuinely new from labels that skipped a day."
    )
    return Sheet(
        SHEET_NAME,
        [
            Block(
                summary,
                title="Label changes compared with the previous period",
                note=note,
                integers=["New labels", "New keys", "First time in window", "Missing labels", "Keys missing entirely"],
            ),
            Block(by_key, title="Label changes by key", integers=["New values", "Missing values"]),
            Block(detail, title="New labels in detail", money=["Cost in period"], dates=["First date"]),
            Block(missing, title="Missing labels in detail", money=["Cost in previous period"], dates=["Last date seen"]),
        ],
    )


def flags(checks: list[LabelCheck]) -> list[str]:
    return [f"Label changes, {c.name.lower()} check: {c.headline}" for c in checks]


def email_rows(check: LabelCheck) -> list[dict]:
    if not len(check.detail):
        return []
    top = check.detail.sort_values("Cost in period", ascending=False).head(EMAIL_LIMIT)
    return [
        {
            "Label key": r["Label key"],
            "Label value": r["Label value"],
            "Portfolio": r["Portfolio"],
            "Cost": format_inr(r["Cost in period"]),
            "Seen earlier": r["Seen earlier in window"],
        }
        for r in top.to_dict("records")
    ]


def email_missing_rows(check: LabelCheck) -> list[dict]:
    if not check.missing_count:
        return []
    top = check.missing.sort_values("Cost in previous period", ascending=False).head(EMAIL_LIMIT)
    return [
        {
            "Label key": r["Label key"],
            "Label value": r["Label value"],
            "Portfolio": r["Portfolio"],
            "Cost": format_inr(r["Cost in previous period"]),
            "Key still used": r["Key still used"],
        }
        for r in top.to_dict("records")
    ]
