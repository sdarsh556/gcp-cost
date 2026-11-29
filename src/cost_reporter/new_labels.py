from __future__ import annotations

from dataclasses import dataclass, field

import pandas as pd

from .config import AppConfig
from .model import Block, Sheet
from .normalize import parse_labels_json
from .periods import MONTHLY, Period, ReportPlan
from .text import format_inr, normalize_token

EMAIL_LIMIT = 15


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

    @property
    def headline(self) -> str:
        if not self.count:
            return f"{self.current.label} vs {self.previous.label}: no new labels."
        keys = ", ".join(f"{key}: {count}" for key, count in self.per_key.items())
        return f"{self.current.label} vs {self.previous.label}: {self.count} new label(s) ({keys})."


def _checks(plan: ReportPlan) -> list[tuple[str, Period, Period]]:
    if plan.report_type == MONTHLY:
        return []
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


def compute(facts: pd.DataFrame, plan: ReportPlan, config: AppConfig) -> list[LabelCheck]:
    checks = _checks(plan)
    if not checks:
        return []
    exploded = explode_labels(facts, config)
    results = []
    for name, current, previous in checks:
        cur = _in(exploded, current)
        prev = _in(exploded, previous)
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
            per_key = detail.groupby("Label key").size().sort_values(ascending=False).to_dict()
            new_keys = detail.loc[detail["New key"] == "Yes", "Label key"].nunique()
            first_time = int((detail["Seen earlier in window"] == "No, first time").sum())
        else:
            per_key, new_keys, first_time = {}, 0, 0
        results.append(LabelCheck(name, current, previous, len(detail), int(new_keys), first_time, {k: int(v) for k, v in per_key.items()}, detail))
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
            }
            for c in checks
        ]
    )
    by_key = pd.DataFrame(
        [{"Check": c.name, "Period": c.current.label, "Label key": k, "New values": v} for c in checks for k, v in c.per_key.items()],
        columns=["Check", "Period", "Label key", "New values"],
    )
    details = [c.detail for c in checks if len(c.detail)]
    detail = pd.concat(details, ignore_index=True) if details else pd.DataFrame()
    note = (
        f"A label is a key and value after normalization, counted in {projects}. It is new when it appears in the period "
        f"but not in the period it is compared with. 'Seen earlier in window' shows whether it appeared at any time since "
        f"{plan.window_start:%d %b %Y}, which separates labels that are genuinely new from labels that skipped a day."
    )
    return Sheet(
        "New Labels",
        [
            Block(summary, title="New labels compared with the previous period", note=note, integers=["New labels", "New keys", "First time in window"]),
            Block(by_key, title="New labels by key", integers=["New values"]),
            Block(detail, title="New labels in detail", money=["Cost in period"], dates=["First date"]),
        ],
    )


def flags(checks: list[LabelCheck]) -> list[str]:
    return [f"New labels, {c.name.lower()} check: {c.headline}" for c in checks]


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
