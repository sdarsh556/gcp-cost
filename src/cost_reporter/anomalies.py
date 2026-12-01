from __future__ import annotations

from datetime import timedelta

import numpy as np
import pandas as pd

from .config import AppConfig
from .periods import ReportPlan
from .text import format_inr

ZERO = 0.005
COLUMNS = ["Check", "Owner", "Service / Line Item", "Report day", "Baseline", "Excess", "Reason"]

CHECK_UNUSUAL = "Unusual for this line"
CHECK_WEEKDAY = "Same day last week"
CHECK_SUSTAINED = "Sustained rise"
CHECK_NEW = "New cost line"
CHECK_STOPPED = "Cost stopped"
CHECK_UNIT_COST = "Gemini unit cost"


def _daily_matrix(included: pd.DataFrame, start, end) -> pd.DataFrame:
    dates = pd.date_range(start, end, freq="D")
    if included.empty:
        return pd.DataFrame(columns=dates)
    window = included[(included["usage_date"] >= pd.Timestamp(start)) & (included["usage_date"] <= pd.Timestamp(end))]
    matrix = window.pivot_table(index=["owner_label", "line_item"], columns="usage_date", values="amount", aggfunc="sum", fill_value=0.0)
    return matrix.reindex(columns=dates, fill_value=0.0)


def _record(check, owner, line, today, baseline, reason) -> dict:
    return {
        "Check": check,
        "Owner": owner,
        "Service / Line Item": line,
        "Report day": float(today),
        "Baseline": float(baseline),
        "Excess": float(today - baseline),
        "Reason": reason,
    }


def detect(included: pd.DataFrame, plan: ReportPlan, config: AppConfig) -> pd.DataFrame:
    settings = config.changes
    day = plan.report_day
    minimum = max(settings.min_amount_daily, ZERO)
    history_start = max(plan.window_start, day - timedelta(days=settings.anomaly_history_days))
    matrix = _daily_matrix(included, history_start, day)
    records: list[dict] = []
    if matrix.empty or pd.Timestamp(day) not in matrix.columns:
        return pd.DataFrame(columns=COLUMNS)

    today = matrix[pd.Timestamp(day)]
    history = matrix.drop(columns=[pd.Timestamp(day)])
    enough_history = history.shape[1] >= settings.anomaly_min_history_days

    for (owner, line), value in today.items():
        past = history.loc[(owner, line)].to_numpy(dtype=float) if history.shape[1] else np.array([])

        if enough_history and len(past):
            median = float(np.median(past))
            mad = float(np.median(np.abs(past - median)))
            scale = max(1.4826 * mad, settings.anomaly_scale_floor * median, ZERO)
            z = (value - median) / scale
            if value - median >= minimum and z >= settings.anomaly_z_threshold and median > ZERO:
                times = f"{value / median:.1f} times"
                records.append(
                    _record(
                        CHECK_UNUSUAL,
                        owner,
                        line,
                        value,
                        median,
                        f"{times} its usual daily cost (median of the last {len(past)} days: {format_inr(median)})",
                    )
                )

        last_week = pd.Timestamp(day - timedelta(days=7))
        if last_week in matrix.columns:
            previous = float(matrix.loc[(owner, line), last_week])
            if previous > ZERO and value - previous >= minimum and value >= settings.weekday_ratio * previous:
                records.append(
                    _record(CHECK_WEEKDAY, owner, line, value, previous, f"{value / previous:.1f} times the same day last week ({format_inr(previous)})")
                )

        if len(past) and float(np.max(past)) <= ZERO and value >= minimum:
            records.append(_record(CHECK_NEW, owner, line, value, 0.0, f"no cost in the previous {len(past)} days"))

        if len(past) >= 7 and value <= ZERO:
            prior = past[-7:]
            average = float(prior.mean())
            if float(prior.min()) > ZERO and average >= minimum:
                records.append(
                    _record(CHECK_STOPPED, owner, line, value, average, f"no cost on the report day after {format_inr(average)} per day over the previous 7 days")
                )

    last7_dates = [pd.Timestamp(day - timedelta(days=offset)) for offset in range(7)]
    prior7_dates = [pd.Timestamp(day - timedelta(days=offset)) for offset in range(7, 14)]
    if all(d in matrix.columns for d in last7_dates + prior7_dates):
        last7 = matrix[last7_dates].sum(axis=1)
        prior7 = matrix[prior7_dates].sum(axis=1)
        for (owner, line), recent in last7.items():
            before = float(prior7.loc[(owner, line)])
            if before > ZERO and recent - before >= max(settings.min_amount_weekly, ZERO) and recent / before - 1 >= settings.sustained_rise_pct:
                records.append(
                    _record(
                        CHECK_SUSTAINED,
                        owner,
                        line,
                        recent / 7.0,
                        before / 7.0,
                        f"last 7 days {recent / before - 1:+.0%} on the 7 days before ({format_inr(recent)} against {format_inr(before)})",
                    )
                )

    records.extend(_unit_cost(included, plan, config))
    frame = pd.DataFrame(records, columns=COLUMNS)
    if frame.empty:
        return frame
    return frame.sort_values("Excess", ascending=False).reset_index(drop=True)


def _unit_cost(included: pd.DataFrame, plan: ReportPlan, config: AppConfig) -> list[dict]:
    if "is_token" not in included.columns:
        return []
    settings = config.changes
    day = pd.Timestamp(plan.report_day)
    start = pd.Timestamp(plan.report_day - timedelta(days=7))
    tokens = included[included["is_token"] & (included["usage_date"] >= start) & (included["usage_date"] <= day)]
    if tokens.empty:
        return []
    records = []
    for owner, frame in tokens.groupby("owner_label"):
        today = frame[frame["usage_date"] == day]
        before = frame[frame["usage_date"] < day]
        cost_today, tokens_today = float(today["amount"].sum()), float(today["tokens"].sum())
        cost_before, tokens_before = float(before["amount"].sum()), float(before["tokens"].sum())
        if tokens_today <= 0 or tokens_before <= 0 or cost_today < settings.min_amount_daily:
            continue
        unit_today = cost_today / tokens_today * 1_000_000
        unit_before = cost_before / tokens_before * 1_000_000
        if unit_before > ZERO and unit_today >= settings.unit_cost_ratio * unit_before:
            expected = tokens_today * unit_before / 1_000_000
            records.append(
                _record(
                    CHECK_UNIT_COST,
                    owner,
                    "Gemini tokens",
                    cost_today,
                    expected,
                    f"cost per 1M tokens {format_inr(unit_today, 1)} against {format_inr(unit_before, 1)} over the previous 7 days; check for a model change or lost caching",
                )
            )
    return records


def email_items(frame: pd.DataFrame, limit: int) -> pd.DataFrame:
    if frame.empty:
        return frame
    grouped = (
        frame.groupby(["Owner", "Service / Line Item"], sort=False)
        .agg(**{"Report day": ("Report day", "max"), "Excess": ("Excess", "max"), "Reason": ("Reason", lambda r: "; ".join(dict.fromkeys(r)))})
        .reset_index()
        .sort_values("Excess", ascending=False)
    )
    return grouped.head(limit).reset_index(drop=True)
