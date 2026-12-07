from __future__ import annotations

import logging
import re
from datetime import date

import numpy as np
import pandas as pd

from .attribute import BUCKET_CENTRAL, GSU_RULE_ID, METHOD_CENTRAL_UNIT, SCALED_COLUMNS
from .config import AppConfig
from .gsu import normal_term, pair_billing_key, parse_term
from .periods import ReportPlan

log = logging.getLogger(__name__)

UNIDENTIFIED = "GSU (model not identified)"
SOURCE_MONITORING = "Cloud Monitoring"
SOURCE_HISTORY = "GSU history (BigQuery)"
SOURCE_ORDERS = "gsu_orders.yaml"
SOURCE_NONE = "Not identified"
MIN_MONITORED_HOURS = 20
TOLERANCE = 0.01


def model_display_name(model: str, config: AppConfig) -> str:
    names = config.gsu.model_names or {}
    if model in names:
        return names[model]
    key = pair_billing_key(model, config)
    for name_key, name in names.items():
        if pair_billing_key(name_key, config) == key:
            return name
    words = [part if re.match(r"^\d", part) else part.capitalize() for part in key.split("-") if part]
    return " ".join(words) or model


def line_name(model: str, config: AppConfig) -> str:
    template = config.gsu.line_name or "{model} GSU"
    return template.replace("{model}", model_display_name(model, config))


def _local_dates(stamps: pd.Series, tz: str) -> pd.Series:
    return pd.to_datetime(stamps, utc=True).dt.tz_convert(tz).dt.tz_localize(None).dt.normalize()


def _monitoring_weights(monitoring, config: AppConfig) -> dict[pd.Timestamp, dict[str, float]]:
    limits = getattr(monitoring, "limits", None) if monitoring is not None else None
    if limits is None or len(limits) == 0 or "model" not in limits.columns:
        return {}
    frame = limits[["hour", "model", "gsu_limit"]].copy()
    frame["gsu_limit"] = pd.to_numeric(frame["gsu_limit"], errors="coerce")
    frame = frame.dropna(subset=["gsu_limit"])
    if frame.empty:
        return {}
    frame["hour"] = pd.to_datetime(frame["hour"], utc=True).dt.floor("h")
    frame["usage_date"] = _local_dates(frame["hour"], config.timezone)
    coverage = frame.groupby("usage_date")["hour"].nunique()
    hourly = frame.groupby(["usage_date", "hour", "model"])["gsu_limit"].max().reset_index()
    totals = hourly[hourly["gsu_limit"] > 0].groupby(["usage_date", "model"])["gsu_limit"].sum()
    result: dict[pd.Timestamp, dict[str, float]] = {}
    for (day, model), value in totals.items():
        if coverage.get(day, 0) >= MIN_MONITORED_HOURS:
            result.setdefault(pd.Timestamp(day), {})[str(model)] = float(value)
    return result


def _history_weights(history: pd.DataFrame | None) -> dict[pd.Timestamp, dict[str, float]]:
    if history is None or len(history) == 0 or not {"usage_date", "model", "gsus"} <= set(history.columns):
        return {}
    frame = history.copy()
    frame["usage_date"] = pd.to_datetime(frame["usage_date"]).dt.normalize()
    frame["gsus"] = pd.to_numeric(frame["gsus"], errors="coerce").fillna(0.0)
    frame = frame[frame["gsus"] > 0]
    result: dict[pd.Timestamp, dict[str, float]] = {}
    for (day, model), value in frame.groupby(["usage_date", "model"])["gsus"].sum().items():
        result.setdefault(pd.Timestamp(day), {})[str(model)] = float(value)
    return result


def _order_weights(config: AppConfig, day: date) -> dict[str, float]:
    weights: dict[str, float] = {}
    for order in config.gsu_orders:
        hours = order.hours_on(day)
        if hours > 0 and order.gsus > 0:
            weights[order.model] = weights.get(order.model, 0.0) + order.gsus * hours
    return weights


def _merge_keys(weights: dict[str, float], config: AppConfig) -> dict[str, tuple[str, float]]:
    merged: dict[str, tuple[str, float]] = {}
    for model, value in weights.items():
        key = pair_billing_key(model, config)
        name, total = merged.get(key, (model, 0.0))
        merged[key] = (name, total + value)
    return merged


def daily_model_weights(days, config: AppConfig, monitoring=None, history: pd.DataFrame | None = None) -> dict[pd.Timestamp, tuple[str, dict[str, tuple[str, float]]]]:
    monitored = _monitoring_weights(monitoring, config)
    recorded = _history_weights(history)
    result = {}
    for day in days:
        stamp = pd.Timestamp(day).normalize()
        for source, weights in (
            (SOURCE_MONITORING, monitored.get(stamp)),
            (SOURCE_HISTORY, recorded.get(stamp)),
            (SOURCE_ORDERS, _order_weights(config, stamp.date()) if config.gsu_orders else None),
        ):
            if weights and sum(weights.values()) > 0:
                result[stamp] = (source, _merge_keys(weights, config))
                break
    return result


def _term_models(config: AppConfig, day: date, term: str, models: dict) -> set[str]:
    if not term or not config.gsu_orders:
        return set()
    terms: dict[str, set[str]] = {}
    for order in config.gsu_orders:
        if order.active_on(day) and order.term:
            terms.setdefault(pair_billing_key(order.model, config), set()).add(normal_term(order.term))
    if any(key not in terms for key in models):
        return set()
    return {key for key in models if term in terms[key]}


def _split_rows(fee: pd.DataFrame, plan: ReportPlan, config: AppConfig, weights: dict) -> tuple[pd.DataFrame, list[str], pd.DataFrame]:
    flags: list[str] = []
    unidentified: list[pd.Timestamp] = []
    approximate: list[pd.Timestamp] = []
    records = []
    summary = []
    terms_by_day = fee.assign(_term=fee["sku"].map(lambda s: normal_term(parse_term(s)))).groupby("usage_date")["_term"].nunique()
    for _, row in fee.iterrows():
        day = pd.Timestamp(row["usage_date"]).normalize()
        base = row.to_dict()
        chosen = weights.get(day)
        if chosen is None:
            base.update({"line_item": UNIDENTIFIED, "owner_label": UNIDENTIFIED, "gsu_model": "", "gsu_split_source": SOURCE_NONE})
            records.append(base)
            summary.append({"usage_date": day, "model": "", "line": UNIDENTIFIED, "source": SOURCE_NONE, "share": 1.0, "amount": float(row["amount"])})
            if abs(float(row["amount"])) > TOLERANCE:
                unidentified.append(day)
            continue
        source, models = chosen
        term = normal_term(parse_term(row["sku"]))
        on_term = _term_models(config, day.date(), term, models)
        selected = {key: value for key, value in models.items() if key in on_term} if on_term else {}
        if not selected:
            selected = models
            if terms_by_day.get(row["usage_date"], 1) > 1 and len(models) > 1:
                approximate.append(day)
        total = sum(value for _, value in selected.values())
        keys = list(selected)
        shares = [selected[key][1] / total for key in keys]
        remaining = {column: float(row[column]) for column in SCALED_COLUMNS if column in row}
        for position, key in enumerate(keys):
            model = selected[key][0]
            copy = dict(base)
            last = position == len(keys) - 1
            for column in remaining:
                original = float(row[column])
                value = remaining[column] if last else original * shares[position]
                copy[column] = value
                remaining[column] -= 0.0 if last else value
            name = line_name(model, config)
            copy.update({"line_item": name, "owner_label": name, "gsu_model": model, "gsu_split_source": source})
            records.append(copy)
            summary.append({"usage_date": day, "model": model, "line": name, "source": source, "share": shares[position], "amount": float(copy["amount"])})
    out = pd.DataFrame(records, columns=list(fee.columns) + [c for c in ("gsu_model", "gsu_split_source") if c not in fee.columns])
    if unidentified:
        days = sorted(set(unidentified))
        listed = ", ".join(f"{d:%d %b %Y}" for d in days[:5]) + (f" and {len(days) - 5} more" if len(days) > 5 else "")
        flags.append(
            f"The GSU fee on {len(days)} day(s) ({listed}) could not be assigned to a model (no Cloud Monitoring data, GSU history or "
            f"gsu_orders.yaml entry for those days); it is shown as '{UNIDENTIFIED}'. The total is unchanged."
        )
    if approximate:
        days = sorted(set(approximate))
        flags.append(
            f"GSU fees for more than one term were billed on {len(days)} day(s) ({', '.join(f'{d:%d %b}' for d in days[:5])}) and gsu_orders.yaml does not say which model "
            "is on which term, so the fee was split by GSU-hours only. Add the term to each order for an exact split."
        )
    return out, flags, pd.DataFrame(summary)


def split_gsu_fee(
    facts: pd.DataFrame,
    plan: ReportPlan,
    config: AppConfig,
    monitoring=None,
    history: pd.DataFrame | None = None,
) -> tuple[pd.DataFrame, list[str], pd.DataFrame]:
    empty = pd.DataFrame(columns=["usage_date", "model", "line", "source", "share", "amount"])
    if facts is None or facts.empty or "rule_id" not in facts.columns:
        return facts, [], empty
    facts = facts.copy()
    for column in ("gsu_model", "gsu_split_source"):
        if column not in facts.columns:
            facts[column] = ""
    mask = (facts["bucket"] == BUCKET_CENTRAL) & (facts["rule_id"] == GSU_RULE_ID)
    if not mask.any():
        return facts, [], empty
    flags: list[str] = []
    by_unit = facts.loc[mask & (facts["method"] == METHOD_CENTRAL_UNIT), "sku"].dropna().unique()
    if len(by_unit):
        flags.append(
            "GSU fee identified by its billing unit (seconds at a monthly price), not by name, for SKU(s): "
            f"{', '.join(sorted(by_unit)[:5])}. Add the name or SKU ID to the gsu rule in rules.yaml to confirm it."
        )
    if not config.gsu.split_fee_by_model:
        return facts, flags, empty
    fee = facts[mask]
    rest = facts[~mask]
    try:
        weights = daily_model_weights(sorted(fee["usage_date"].unique()), config, monitoring, history)
        split, split_flags, summary = _split_rows(fee, plan, config, weights)
        before = fee.groupby("usage_date")["amount"].sum()
        after = split.groupby("usage_date")["amount"].sum().reindex(before.index, fill_value=0.0)
        if len(split) == 0 or (before - after).abs().max() > TOLERANCE or abs(float(before.sum()) - float(split["amount"].sum())) > TOLERANCE:
            raise ValueError(f"split total {float(split['amount'].sum()):.2f} does not equal the fee {float(before.sum()):.2f}")
    except Exception as exc:
        log.warning("GSU fee could not be split by model: %s", exc)
        flags.append(f"The GSU fee could not be split by model ({type(exc).__name__}: {exc}); it is shown as one line. The total is unchanged.")
        return facts, flags, empty
    flags.extend(split_flags)
    split = split[facts.columns].copy()
    for column in facts.columns:
        try:
            split[column] = split[column].astype(facts[column].dtype)
        except (TypeError, ValueError):
            continue
    out = pd.concat([rest, split], ignore_index=True) if len(rest) else split.reset_index(drop=True)
    return out, flags, summary
