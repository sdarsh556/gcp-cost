from __future__ import annotations

import logging
import re
import traceback
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from .attribute import BUCKET_CENTRAL
from .config import AppConfig, GsuOrder
from .genai import classify_token_type, is_cache_storage, parse_model, token_category
from .model import Block, Sheet
from .normalize import LabelNormalizer
from .periods import Period, ReportPlan
from .text import format_inr

log = logging.getLogger(__name__)

FULL_UTILISATION = 0.98
NOT_SET = "(not set)"
NO_PORTFOLIO = "No Portfolio"
STABLE_TOLERANCE = 0.05
MIN_OBSERVED_HOURS = 20
CALIBRATION_MIN_TOKENS = 1_000_000.0
FIT_MIN_HOURS = 24
FIT_MIN_R2 = 0.9

CLASS_OUTSIDE = "Outside GSU region"
CLASS_LOW = "Low volume"
CLASS_SHARED_ONLY = "Shared only: bypasses the GSUs"
CLASS_MIXED = "Shared and spillover"
CLASS_SPILLOVER = "Consistent with spillover: uses the GSUs"
CLASS_UNDETERMINED = "Shared confirmed, split unknown"

WEIGHTS_CONFIGURED = "configured gsu.token_weights"
WEIGHTS_CHARACTERS = "Cloud Monitoring character_count by token type"
WEIGHTS_FITTED = "fitted from Cloud Monitoring throughput and token counts"

MINUTE_COLUMNS = ["minute", "model", "location", "dedicated", "spillover", "shared"]
LIMIT_COLUMNS = ["hour", "model", "location", "token_limit", "gsu_limit"]
TOKEN_COLUMNS = ["hour", "model", "location", "request_type", "type", "tokens"]
CHARACTER_COLUMNS = ["hour", "model", "location", "request_type", "type", "characters"]

DAILY_STORE_COLUMNS = [
    "usage_date",
    "model",
    "location",
    "gsus",
    "capacity_units",
    "dedicated_units",
    "spillover_units",
    "shared_units",
    "gsu_cost",
    "payg_cost",
    "tokens",
    "term",
]


@dataclass
class GsuMonitoring:
    minutes: pd.DataFrame
    limits: pd.DataFrame
    tokens: pd.DataFrame
    characters: pd.DataFrame | None = None
    pairs: list[tuple[str, str]] | None = None
    fallback: bool = False


@dataclass
class GsuInputs:
    monitoring: GsuMonitoring | None = None
    monitoring_error: str | None = None
    hourly_billing: pd.DataFrame | None = None
    billing_error: str | None = None


@dataclass
class GsuResult:
    sheet: Sheet
    flags: list[str] = field(default_factory=list)
    summary: list[tuple[str, str]] = field(default_factory=list)
    actuals: pd.DataFrame = field(default_factory=pd.DataFrame)
    scenarios: pd.DataFrame = field(default_factory=pd.DataFrame)
    teams: pd.DataFrame = field(default_factory=pd.DataFrame)
    hourly: pd.DataFrame = field(default_factory=pd.DataFrame)
    available: bool = False
    sheets: list[Sheet] = field(default_factory=list)
    daily: pd.DataFrame = field(default_factory=pd.DataFrame)
    models: list[str] = field(default_factory=list)
    changes: list[dict] = field(default_factory=list)
    weights: dict = field(default_factory=dict)

    def __post_init__(self):
        if not self.sheets:
            self.sheets = [self.sheet]


@dataclass
class PairSection:
    model: str
    location: str
    blocks: list[Block]
    flags: list[str]
    summary: list[tuple[str, str]]
    actuals: pd.DataFrame
    scenarios: pd.DataFrame
    teams: pd.DataFrame
    hourly: pd.DataFrame
    daily: pd.DataFrame
    minutes: pd.DataFrame
    price: float
    cost_daily: pd.DataFrame
    weights: dict
    weight_source: str
    term: str
    commitment_end: date | None


def error_location(exc: BaseException) -> str:
    frames = traceback.extract_tb(exc.__traceback__)
    if not frames:
        return "unknown location"
    ours = [f for f in frames if "cost_reporter" in f.filename.replace("\\", "/")]
    frame = (ours or frames)[-1]
    return f"{Path(frame.filename).name} line {frame.lineno}, in {frame.name}"


def describe_error(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc} at {error_location(exc)}"


def _guarded(label: str, problems: list[str], fn, default):
    try:
        return fn()
    except Exception as exc:
        log.warning("GSU analysis step '%s' failed: %s", label, describe_error(exc), exc_info=True)
        problems.append(f"{label} ({describe_error(exc)})")
        return default


def model_key(text: str | None) -> str:
    value = str(text or "").strip().lower()
    value = re.sub(r"[\s_]+", "-", value)
    value = re.sub(r"-+", "-", value).strip("-")
    value = re.sub(r"-(preview|exp|experimental)(-.*)?$", "", value)
    value = re.sub(r"-(\d{3}|latest)$", "", value)
    return value


def billing_model_key(sku: str) -> str:
    name = parse_model(sku)
    return model_key(name) if name else ""


def pair_billing_key(model: str, config: AppConfig) -> str:
    return model_key(config.gsu.model_aliases.get(model, model))


_TERM = re.compile(r"(\d+)\s*-?\s*(years?|yrs?|months?|mos?|weeks?|days?)\b", re.IGNORECASE)


def parse_term(sku: str | None) -> str:
    match = _TERM.search(str(sku or ""))
    if not match:
        return ""
    count = int(match.group(1))
    unit = match.group(2).lower()
    if unit.startswith("y"):
        word = "year"
    elif unit.startswith("mo"):
        word = "month"
    elif unit.startswith("w"):
        word = "week"
    else:
        word = "day"
    return f"{count} {word}{'s' if count != 1 else ''}"


def normal_term(term: str | None) -> str:
    text = str(term or "").strip()
    return parse_term(text) or text


def orders_for(config: AppConfig, model: str, location: str) -> list[GsuOrder]:
    key = pair_billing_key(model, config)
    return [
        order
        for order in config.gsu_orders
        if pair_billing_key(order.model, config) == key and order.region.strip().lower() == location.strip().lower()
    ]


def ordered_gsus(orders: list[GsuOrder], day: date) -> float:
    return float(sum(order.gsus for order in orders if order.active_on(day)))


def detect_pairs(limits: pd.DataFrame | None, config: AppConfig, start: date, end: date) -> list[tuple[str, str]]:
    gsu = config.gsu
    if not gsu.auto_detect:
        return [(gsu.model_id, gsu.location)]
    found: dict[tuple[str, str], pd.Timestamp] = {}
    if limits is not None and len(limits) and "model" in limits.columns:
        positive = limits[pd.to_numeric(limits["gsu_limit"], errors="coerce").fillna(0) > 0]
        for (model, location), group in positive.groupby(["model", "location"]):
            found[(str(model), str(location))] = pd.to_datetime(group["hour"], utc=True).min()
    day = start
    while day <= end:
        for order in config.gsu_orders:
            if order.active_on(day):
                pair = (order.model, order.region)
                if not any(pair_billing_key(m, config) == pair_billing_key(order.model, config) and l.lower() == order.region.lower() for m, l in found):
                    found[pair] = pd.Timestamp(datetime(day.year, day.month, day.day, tzinfo=timezone.utc))
        day += timedelta(days=1)
    return [pair for pair, _ in sorted(found.items(), key=lambda item: (item[1], item[0]))]


def hour_window(tz: str, start: date, end: date) -> tuple[datetime, datetime]:
    zone = ZoneInfo(tz)

    def ceil_hour(moment: datetime) -> datetime:
        floored = moment.replace(minute=0, second=0, microsecond=0)
        return floored if floored == moment else floored + timedelta(hours=1)

    first = datetime(start.year, start.month, start.day, tzinfo=zone).astimezone(timezone.utc)
    following = end + timedelta(days=1)
    last = datetime(following.year, following.month, following.day, tzinfo=zone).astimezone(timezone.utc)
    return ceil_hour(first), ceil_hour(last)


def _local_date(stamps: pd.Series, tz: str) -> pd.Series:
    return stamps.dt.tz_convert(tz).dt.tz_localize(None).dt.normalize()


def _in(frame: pd.DataFrame, period: Period) -> pd.DataFrame:
    if frame is None or frame.empty:
        return frame
    return frame[(frame["usage_date"] >= pd.Timestamp(period.start)) & (frame["usage_date"] <= pd.Timestamp(period.end))]


def _select(frame: pd.DataFrame | None, model: str, location: str, config: AppConfig) -> pd.DataFrame:
    if frame is None:
        return pd.DataFrame()
    if frame.empty:
        return frame
    if "model" not in frame.columns:
        if model == config.gsu.model_id and location == config.gsu.location:
            return frame
        return frame.iloc[0:0]
    return frame[(frame["model"].astype(str) == model) & (frame["location"].astype(str) == location)]


def monitoring_category(type_value: str) -> str:
    text = str(type_value or "").lower()
    if not text:
        return ""
    if "cach" in text:
        return "cached_input"
    if "thought" in text or "thinking" in text or "reason" in text:
        return "thinking"
    if "output" in text or "response" in text or "candidate" in text:
        return "output"
    if "input" in text or "prompt" in text:
        return "input"
    return ""


def prepare_minutes(
    monitoring: GsuMonitoring,
    config: AppConfig,
    start: datetime,
    end: datetime,
    model: str | None = None,
    location: str | None = None,
    use_fallback: bool = True,
) -> tuple[pd.DataFrame, float]:
    gsu = config.gsu
    model = model or gsu.model_id
    location = location or gsu.location
    index = pd.date_range(pd.Timestamp(start), pd.Timestamp(end), freq="min", inclusive="left")
    minutes = _select(monitoring.minutes, model, location, config).copy()
    for column in ("dedicated", "spillover", "shared"):
        if column not in minutes.columns:
            minutes[column] = 0.0
    if len(minutes):
        minutes["minute"] = pd.to_datetime(minutes["minute"], utc=True)
        minutes = minutes.groupby("minute")[["dedicated", "spillover", "shared"]].sum()
    else:
        minutes = pd.DataFrame(columns=["dedicated", "spillover", "shared"], dtype=float)
    frame = minutes.reindex(index, fill_value=0.0).astype(float)
    frame.index.name = "minute"
    frame = frame.reset_index()
    frame["hour"] = frame["minute"].dt.floor("h")

    hours = pd.date_range(pd.Timestamp(start), pd.Timestamp(end), freq="h", inclusive="left")
    limits = _select(monitoring.limits, model, location, config).copy()
    if len(limits):
        limits["hour"] = pd.to_datetime(limits["hour"], utc=True).dt.floor("h")
        for column in ("token_limit", "gsu_limit"):
            if column not in limits.columns:
                limits[column] = np.nan
            limits[column] = pd.to_numeric(limits[column], errors="coerce")
        observed = limits.groupby("hour")[["token_limit", "gsu_limit"]].max()
    else:
        observed = pd.DataFrame(columns=["token_limit", "gsu_limit"], dtype=float)
    hourly = observed.reindex(hours)
    has_obs = hourly["gsu_limit"].notna()
    coverage = float(has_obs.sum()) / max(1, len(hours))

    hourly_dedicated = frame.groupby("hour")["dedicated"].sum().reindex(hours, fill_value=0.0)
    pair_orders = orders_for(config, model, location) if config.gsu_orders_loaded else []
    raw_gsu = hourly["gsu_limit"]
    if pair_orders:
        local_hours = hours.tz_convert(config.timezone).tz_localize(None)
        from_orders = pd.Series([sum(o.gsus for o in pair_orders if o.active_at(h.to_pydatetime())) for h in local_hours], index=hours, dtype=float)
        filled = raw_gsu.fillna(from_orders)
    elif has_obs.any():
        filled = raw_gsu.ffill(limit=6).bfill(limit=6).fillna(0.0)
        carried = raw_gsu.ffill().bfill()
        filled = filled.where(~((filled <= 0) & (hourly_dedicated > 0)), carried)
    elif use_fallback:
        filled = pd.Series(float(gsu.fallback_gsus), index=hours)
    else:
        filled = pd.Series(0.0, index=hours)
    filled = filled.fillna(0.0).astype(float)

    ratio = hourly["token_limit"] / hourly["gsu_limit"].where(hourly["gsu_limit"] > 0)
    ratio = ratio.replace([np.inf, -np.inf], np.nan).dropna()
    per_gsu_tps = float(ratio.median()) if len(ratio) else float(gsu.fallback_tokens_per_second_per_gsu)
    token_limit = hourly["token_limit"].where(hourly["token_limit"].notna() & has_obs, filled * per_gsu_tps)
    token_limit = token_limit.where(filled > 0, 0.0).fillna(0.0)

    limits_frame = pd.DataFrame({"gsu_limit": filled, "token_limit": token_limit, "gsu_observed": has_obs}, index=hours)
    frame = frame.merge(limits_frame, left_on="hour", right_index=True, how="left")
    frame["gsu_observed"] = frame["gsu_observed"].fillna(False).astype(bool)
    frame[["gsu_limit", "token_limit"]] = frame[["gsu_limit", "token_limit"]].fillna(0.0)
    frame["capacity"] = frame["token_limit"] * 60.0
    per_gsu = np.where(frame["gsu_limit"] > 0, frame["token_limit"] / frame["gsu_limit"].where(frame["gsu_limit"] > 0, 1), per_gsu_tps)
    frame["per_gsu_capacity"] = per_gsu * 60.0
    frame["idle"] = (frame["capacity"] - frame["dedicated"]).clip(lower=0.0)
    frame["avoidable_shared"] = np.minimum(frame["shared"], frame["idle"])
    frame["usage_date"] = _local_date(frame["hour"], config.timezone)
    frame["local_hour"] = frame["minute"].dt.tz_convert(config.schedule_timezone).dt.hour
    frame["model"] = model
    frame["location"] = location
    return frame, coverage


def prepare_billing(raw: pd.DataFrame, config: AppConfig) -> pd.DataFrame:
    columns = ["usage_hour", "region", "sku_id", "sku", "usage_unit", "pricing_unit", "labels_json", "usage_amount", "cost", "cost_eff_default", "cost_at_list"]
    extra = ["usage_date", "tokens", "units_raw", "token_category", "in_region", "portfolio", "team", "amount", "model_key"]
    if raw is None or raw.empty:
        return pd.DataFrame(columns=columns + extra)
    df = raw.copy()
    for column in ("region", "sku_id", "sku", "usage_unit", "pricing_unit", "labels_json"):
        if column not in df.columns:
            df[column] = ""
        df[column] = df[column].fillna("").astype(str)
    df["labels_json"] = df["labels_json"].replace("", "[]")
    for column in ("usage_amount", "cost", "cost_eff_default", "cost_at_list"):
        if column not in df.columns:
            df[column] = 0.0
        df[column] = pd.to_numeric(df[column], errors="coerce").fillna(0.0).astype(float)
    df["usage_hour"] = pd.to_datetime(df["usage_hour"], utc=True).dt.floor("h")
    df["usage_date"] = _local_date(df["usage_hour"], config.timezone)
    df["amount"] = df[config.measure_column]
    units = set(config.token_units)
    token_type = df["sku"].map(lambda s: classify_token_type(s) or "")
    unit_ok = df["usage_unit"].str.lower().isin(units) | df["pricing_unit"].str.lower().isin(units)
    storage = df["sku"].map(is_cache_storage)
    df = df[(token_type != "") & unit_ok & ~storage].copy()
    df["model_key"] = df["sku"].map(billing_model_key)
    df["token_category"] = df["sku"].map(lambda s: token_category(classify_token_type(s)))
    df["tokens"] = df["usage_amount"]
    weights = config.gsu.token_weights
    df["units_raw"] = df["tokens"] * df["token_category"].map(weights).fillna(1.0)
    location = config.gsu.location.lower()
    df["in_region"] = (df["region"].str.lower() == location) | (df["region"] == "")
    if len(df):
        df = LabelNormalizer(config).annotate(df)
        df["portfolio"] = df["lp_portfolio"].map(lambda v: config.owner_display(v) if isinstance(v, str) and v else NO_PORTFOLIO)
        df["team"] = df["lp_team"].fillna(NOT_SET)
    else:
        df["portfolio"] = []
        df["team"] = []
    return df


def billing_for_pair(billing: pd.DataFrame, model: str, location: str, weights: dict, config: AppConfig) -> pd.DataFrame:
    if billing is None or billing.empty:
        return billing
    key = pair_billing_key(model, config)
    subset = billing[billing["model_key"] == key].copy()
    region = subset["region"].str.lower()
    subset["in_region"] = (region == location.lower()) | (region == "")
    subset["units_raw"] = subset["tokens"] * subset["token_category"].map(weights).fillna(1.0)
    return subset


def gsu_fee_daily(included: pd.DataFrame) -> pd.DataFrame:
    columns = ["usage_date", "term", "amount", "gsu_days"]
    if included is None or included.empty:
        return pd.DataFrame(columns=columns)
    rows = included[(included["bucket"] == BUCKET_CENTRAL) & (included["rule_id"] == "gsu")].copy()
    if rows.empty:
        return pd.DataFrame(columns=columns)
    rows["term"] = rows["sku"].map(parse_term) if "sku" in rows.columns else ""
    rows["gsu_days"] = gsu_days_billed(rows)
    return rows.groupby(["usage_date", "term"], as_index=False, dropna=False).agg(
        amount=("amount", "sum"), gsu_days=("gsu_days", lambda s: s.sum(min_count=1))
    )


def gsu_days_billed(rows: pd.DataFrame) -> pd.Series:
    unit = rows["usage_unit"].fillna("").astype(str).str.strip().str.lower() if "usage_unit" in rows.columns else pd.Series("", index=rows.index)
    usage = pd.to_numeric(rows["usage_amount"], errors="coerce").fillna(0.0) if "usage_amount" in rows.columns else pd.Series(0.0, index=rows.index)
    days_in_month = pd.to_datetime(rows["usage_date"]).dt.days_in_month.astype(float)
    result = pd.Series(np.nan, index=rows.index, dtype=float)
    result[unit.isin(["seconds", "second", "s"])] = usage / 86400.0
    result[unit.isin(["hours", "hour", "h"])] = usage / 24.0
    result[unit.isin(["days", "day", "d"])] = usage
    months = unit.str.startswith("month")
    result[months] = usage[months] * days_in_month[months]
    return result


def fee_by_model(included: pd.DataFrame, config: AppConfig) -> tuple[dict[str, pd.DataFrame], pd.DataFrame]:
    rows = included[(included["bucket"] == BUCKET_CENTRAL) & (included["rule_id"] == "gsu")] if included is not None and len(included) else pd.DataFrame()
    if rows.empty:
        return {}, pd.DataFrame(columns=["usage_date", "amount"])
    model = rows["gsu_model"].fillna("").astype(str) if "gsu_model" in rows.columns else pd.Series("", index=rows.index)
    assigned = {}
    for key, group in rows[model != ""].groupby(model[model != ""].map(lambda m: pair_billing_key(m, config))):
        assigned[key] = group.groupby("usage_date", as_index=False)["amount"].sum()
    unassigned = rows[model == ""].groupby("usage_date", as_index=False)["amount"].sum()
    return assigned, unassigned


def gsu_cost_series(included: pd.DataFrame) -> pd.DataFrame:
    fees = gsu_fee_daily(included)
    return fees.groupby("usage_date", as_index=False)["amount"].sum()


def split_fee(
    fees: pd.DataFrame,
    pair_frames: dict[tuple[str, str], pd.DataFrame],
    config: AppConfig,
) -> tuple[dict[tuple[str, str], pd.DataFrame], list[str]]:
    flags: list[str] = []
    pairs = list(pair_frames)
    result = {pair: pd.DataFrame(columns=["usage_date", "amount"]) for pair in pairs}
    if fees is None or fees.empty or not pairs:
        return result, flags
    gsu_hours = pd.DataFrame(
        {pair: frame.groupby("usage_date")["gsu_limit"].sum() / 60.0 for pair, frame in pair_frames.items()}
    ).fillna(0.0)
    daily_fee = fees.groupby("usage_date")["amount"].sum()
    daily_fee.index = pd.to_datetime(daily_fee.index)
    daily_fee = daily_fee[daily_fee.index.isin(gsu_hours.index)]
    unassigned: list[date] = []
    records: dict[tuple[str, str], list[dict]] = {pair: [] for pair in pairs}
    for day, amount in daily_fee.items():
        stamp = pd.Timestamp(day)
        weights = gsu_hours.loc[stamp] if stamp in gsu_hours.index else pd.Series(0.0, index=pairs)
        total = float(weights.sum())
        if total <= 0:
            if abs(amount) > 1e-6:
                unassigned.append(stamp.date())
            shares = {pair: 1.0 / len(pairs) for pair in pairs}
        else:
            shares = {pair: float(weights.get(pair, 0.0)) / total for pair in pairs}
        for pair in pairs:
            records[pair].append({"usage_date": stamp, "amount": float(amount) * shares[pair]})
    for pair in pairs:
        result[pair] = pd.DataFrame(records[pair], columns=["usage_date", "amount"])
    if unassigned:
        dates = ", ".join(f"{d:%d %b}" for d in unassigned[:5])
        flags.append(
            f"GSU fee was billed on {len(unassigned)} day(s) ({dates}) with no GSUs in Cloud Monitoring or gsu_orders.yaml; the fee was split equally across the GSU models."
        )
    return result, flags


def _gsu_cost(cost_daily: pd.DataFrame, period: Period, minutes: pd.DataFrame, config: AppConfig) -> float:
    override = config.gsu.gsu_cost_per_gsu_day
    subset = _in(minutes, period)
    if override:
        return float(override) * float(subset["gsu_limit"].sum()) / 1440.0
    if cost_daily is None or cost_daily.empty:
        return 0.0
    return float(_in(cost_daily, period)["amount"].sum())


def _ratio(numerator: float, denominator: float) -> float | None:
    if numerator is None or denominator is None:
        return None
    return numerator / denominator if abs(denominator) > 1e-12 else None


def _prepare_tokens(tokens: pd.DataFrame, config: AppConfig) -> pd.DataFrame:
    if tokens is None or tokens.empty:
        return pd.DataFrame(columns=["hour", "request_type", "type", "tokens", "category", "usage_date"])
    frame = tokens.copy()
    frame["hour"] = pd.to_datetime(frame["hour"], utc=True)
    frame["tokens"] = pd.to_numeric(frame["tokens"], errors="coerce").fillna(0.0)
    frame["type"] = frame["type"].fillna("").astype(str) if "type" in frame.columns else ""
    frame["request_type"] = frame["request_type"].fillna("").astype(str).str.lower() if "request_type" in frame.columns else ""
    frame["category"] = frame["type"].map(monitoring_category)
    frame["usage_date"] = _local_date(frame["hour"], config.timezone)
    return frame


def calibrate_weights(tokens: pd.DataFrame, characters: pd.DataFrame | None, minutes: pd.DataFrame, config: AppConfig) -> tuple[dict, str, list[str]]:
    base = dict(config.gsu.token_weights)
    notes: list[str] = []
    if not config.gsu.auto_weights or tokens is None or tokens.empty:
        return base, WEIGHTS_CONFIGURED, notes
    categorised = tokens[tokens["category"] != ""]
    if categorised.empty:
        notes.append("Cloud Monitoring token types could not be mapped to input or output, so the configured weights were used.")
        return base, WEIGHTS_CONFIGURED, notes

    if characters is not None and len(characters) and "type" in characters.columns and characters["type"].fillna("").astype(str).str.len().gt(0).any():
        chars = characters.copy()
        chars["category"] = chars["type"].map(monitoring_category)
        chars["characters"] = pd.to_numeric(chars["characters"], errors="coerce").fillna(0.0)
        units = chars.groupby("category")["characters"].sum() / 4.0
        counts = categorised.groupby("category")["tokens"].sum()
        weights = dict(base)
        used = []
        for category in base:
            tokens_total = float(counts.get(category, 0.0))
            if tokens_total >= CALIBRATION_MIN_TOKENS and category in units.index:
                weights[category] = float(units[category]) / tokens_total
                used.append(category)
        if used:
            return weights, WEIGHTS_CHARACTERS, notes

    pivot = categorised.pivot_table(index="hour", columns="category", values="tokens", aggfunc="sum", fill_value=0.0)
    for category in base:
        if category not in pivot.columns:
            pivot[category] = 0.0
    throughput = minutes.groupby("hour")[["dedicated", "spillover", "shared"]].sum().sum(axis=1)
    joined = pivot.join(throughput.rename("units"), how="inner")
    cached_ratio = base["cached_input"] / base["input"] if base["input"] else 0.0
    thinking_ratio = base["thinking"] / base["output"] if base["output"] else 1.0
    x_in = joined["input"] + joined["cached_input"] * cached_ratio
    x_out = joined["output"] + joined["thinking"] * thinking_ratio
    mask = (joined["units"] > 0) & ((x_in + x_out) > 0)
    if int(mask.sum()) >= FIT_MIN_HOURS:
        design = np.column_stack([x_in[mask].to_numpy(), x_out[mask].to_numpy()])
        target = joined.loc[mask, "units"].to_numpy()
        solution, _, rank, _ = np.linalg.lstsq(design, target, rcond=None)
        a, b = float(solution[0]), float(solution[1])
        fitted = design @ solution
        total = float(((target - target.mean()) ** 2).sum())
        r2 = 1.0 - float(((target - fitted) ** 2).sum()) / total if total > 0 else 0.0
        if rank == 2 and a > 0 and b > 0 and r2 >= FIT_MIN_R2:
            weights = {"input": a, "cached_input": a * cached_ratio, "output": b, "thinking": b * thinking_ratio}
            notes.append(f"Fit over {int(mask.sum())} hours, R squared {r2:.3f}.")
            return weights, WEIGHTS_FITTED, notes
        if rank < 2:
            notes.append("The input and output mix did not vary enough to fit separate weights, so the configured weights were used.")
        else:
            notes.append(f"The weight fit was not reliable (R squared {r2:.2f}), so the configured weights were used.")
    return base, WEIGHTS_CONFIGURED, notes


def _raw_token_value(tokens: pd.DataFrame, billing: pd.DataFrame, period: Period) -> float | None:
    if tokens is None or tokens.empty or billing is None or billing.empty:
        return None
    t = _in(tokens, period)
    b = _in(billing, period)
    if t is None or t.empty or b is None or b.empty:
        return None
    b = b[b["in_region"]]
    prices = b.groupby("token_category").agg(cost=("amount", "sum"), tokens=("tokens", "sum"))
    prices = prices[prices["tokens"] > 0]
    if prices.empty:
        return None
    price = prices["cost"] / prices["tokens"]
    dedicated = t[(t["request_type"] == "dedicated") & (t["category"] != "")].groupby("category")["tokens"].sum()
    if dedicated.empty:
        return None
    value = 0.0
    for category, count in dedicated.items():
        if category in price.index:
            value += float(count) * float(price[category])
        elif category == "thinking" and "output" in price.index:
            value += float(count) * float(price["output"])
        else:
            return None
    return value


def _actuals_row(period: Period, minutes: pd.DataFrame, billing: pd.DataFrame, gsu_cost: float, tokens: pd.DataFrame | None = None) -> dict:
    m = _in(minutes, period)
    capacity = float(m["capacity"].sum())
    dedicated = float(m["dedicated"].sum())
    spillover = float(m["spillover"].sum())
    shared = float(m["shared"].sum())
    payg_units = spillover + shared
    region = _in(billing, period)
    region = region[region["in_region"]] if region is not None and len(region) else region
    payg_cost = float(region["amount"].sum()) if region is not None and len(region) else 0.0
    price = _ratio(payg_cost, payg_units)
    value = dedicated * price if price is not None else None
    minutes_count = len(m)
    full = int(((m["dedicated"] >= FULL_UTILISATION * m["capacity"]) & (m["capacity"] > 0)).sum()) if minutes_count else 0
    break_even = _ratio(gsu_cost, capacity)
    raw_value = _raw_token_value(tokens, billing, period) if tokens is not None else None
    return {
        "Period": period.label,
        "Average GSUs": float(m["gsu_limit"].mean()) if minutes_count else 0.0,
        "GSU capacity (units)": capacity,
        "Served by GSU (units)": dedicated,
        "Utilisation": _ratio(dedicated, capacity),
        "Minutes at full capacity": full,
        "Share of minutes at full capacity": _ratio(full, minutes_count),
        "Spillover (units)": spillover,
        "Shared (units)": shared,
        "GSU cost": gsu_cost,
        "Pay-as-you-go cost (billed)": payg_cost,
        "Pay-as-you-go price per 1M units": price * 1_000_000 if price is not None else None,
        "GSU cost per 1M units of capacity": break_even * 1_000_000 if break_even is not None else None,
        "Break-even utilisation": (break_even / price) if (break_even is not None and price) else None,
        "Pay-as-you-go value of GSU traffic": value,
        "Pay-as-you-go value of GSU traffic (raw tokens x prices)": raw_value,
        "GSU saving (negative = overspend)": (value - gsu_cost) if value is not None else None,
        "Spillover cost (estimate)": spillover * price if price is not None else None,
        "Shared cost (estimate)": shared * price if price is not None else None,
        "Shared sent while GSUs had spare capacity (units)": float(m["avoidable_shared"].sum()),
        "Avoidable shared cost (estimate)": float(m["avoidable_shared"].sum()) * price if price is not None else None,
        "Blended cost per 1M units": _ratio(gsu_cost + payg_cost, dedicated + payg_units) * 1_000_000 if (dedicated + payg_units) else None,
    }


def _scenarios(m: pd.DataFrame, price: float, gsu_cost: float, max_gsus: int, term_prices: dict[str, float] | None = None) -> tuple[pd.DataFrame, pd.DataFrame, dict]:
    demand = (m["dedicated"] + m["spillover"]).to_numpy(dtype=float)
    demand_all = demand + m["shared"].to_numpy(dtype=float)
    per_gsu = m["per_gsu_capacity"].to_numpy(dtype=float)
    shared_total = float(m["shared"].sum())
    gsu_minutes = float(m["gsu_limit"].sum())
    cost_per_gsu_minute = gsu_cost / gsu_minutes if gsu_minutes else 0.0
    minutes = len(m)
    average_gsus = float(m["gsu_limit"].mean()) if minutes else 0.0
    current = int(round(average_gsus))
    top = max(max_gsus, current + 2)
    term_prices = term_prices or {}

    served = [0.0]
    served_all = [0.0]
    for n in range(1, top + 1):
        served.append(float(np.minimum(demand, n * per_gsu).sum()))
        served_all.append(float(np.minimum(demand_all, n * per_gsu).sum()))

    rows = []
    for n in range(0, top + 1):
        gsu_c = n * cost_per_gsu_minute * minutes
        spill = float(demand.sum()) - served[n]
        payg = (spill + shared_total) * price
        spill_all = float(demand_all.sum()) - served_all[n]
        payg_all = spill_all * price
        row = {
            "GSUs": n,
            "Current": (f"Yes (actual average {average_gsus:.1f})" if abs(average_gsus - current) >= 0.05 else "Yes") if n == current else "",
            "GSU cost": gsu_c,
            "Served by GSU (units)": served[n],
            "Utilisation": _ratio(served[n], n * float(per_gsu.sum())) if n else None,
            "Spillover (units)": spill,
            "Pay-as-you-go cost (spillover + shared)": payg,
            "Total cost": gsu_c + payg,
            "If shared traffic used the GSUs: total cost": gsu_c + payg_all,
        }
        for term, day_price in term_prices.items():
            row[f"Total cost at the {term} GSU price"] = n * float(day_price) * minutes / 1440.0 + payg
        rows.append(row)
    table = pd.DataFrame(rows)
    base = table.loc[table["GSUs"] == current, "Total cost"]
    base_all = table.loc[table["GSUs"] == current, "If shared traffic used the GSUs: total cost"]
    base_value = float(base.iloc[0]) if len(base) else float(table["Total cost"].iloc[0])
    table["Difference from current"] = table["Total cost"] - base_value
    best = int(table.loc[table["Total cost"].idxmin(), "GSUs"])
    best_all = int(table.loc[table["If shared traffic used the GSUs: total cost"].idxmin(), "GSUs"])
    table["Cheapest"] = [
        ("Cheapest" if n == best else "") + (" / cheapest if shared used the GSUs" if n == best_all else "") for n in table["GSUs"]
    ]
    table["Cheapest"] = table["Cheapest"].str.lstrip(" /")

    marginal = []
    capacity_one = float(per_gsu.sum())
    for k in range(1, top + 1):
        delta = served[k] - served[k - 1]
        busy = int((demand > (k - 1) * per_gsu).sum())
        value = delta * price
        cost = cost_per_gsu_minute * minutes
        marginal.append(
            {
                "GSU number": k,
                "Owned now": "Yes" if k <= current else "No",
                "Minutes with work": busy,
                "Units served": delta,
                "Utilisation": _ratio(delta, capacity_one),
                "Pay-as-you-go value of units served": value,
                "Cost of this GSU": cost,
                "Net (value minus cost)": value - cost,
                "Verdict": "Pays for itself" if value >= cost else "Costs more than pay-as-you-go",
            }
        )
    simulated_current_spill = float(demand.sum()) - served[current] if current <= top else None
    meta = {
        "current": current,
        "best": best,
        "best_all": best_all,
        "saving_best": base_value - float(table.loc[table["GSUs"] == best, "Total cost"].iloc[0]),
        "saving_best_all": float(base_all.iloc[0]) - float(table.loc[table["GSUs"] == best_all, "If shared traffic used the GSUs: total cost"].iloc[0]) if len(base_all) else 0.0,
        "simulated_spillover": simulated_current_spill,
        "cost_per_gsu_day": cost_per_gsu_minute * 1440.0,
    }
    return table, pd.DataFrame(marginal), meta


def replay_cost(m: pd.DataFrame, gsus: float, price: float, cost_per_gsu_minute: float) -> float:
    if m is None or m.empty:
        return 0.0
    demand = (m["dedicated"] + m["spillover"]).to_numpy(dtype=float)
    per_gsu = m["per_gsu_capacity"].to_numpy(dtype=float)
    served = float(np.minimum(demand, gsus * per_gsu).sum())
    payg_units = float(demand.sum()) - served + float(m["shared"].sum())
    return gsus * cost_per_gsu_minute * len(m) + payg_units * price


def _hour_profile(m: pd.DataFrame) -> pd.DataFrame:
    if m.empty:
        return pd.DataFrame()
    work = m.copy()
    per_day = work.groupby(["usage_date", "local_hour"]).agg(
        dedicated=("dedicated", "sum"),
        spillover=("spillover", "sum"),
        shared=("shared", "sum"),
        capacity=("capacity", "sum"),
        avoidable=("avoidable_shared", "sum"),
    )
    average = per_day.groupby("local_hour").mean()
    work["minute_utilisation"] = np.where(work["capacity"] > 0, work["dedicated"] / work["capacity"].where(work["capacity"] > 0, 1), 0.0)
    peak = work.groupby("local_hour")["minute_utilisation"].max()
    full = work.assign(full=(work["dedicated"] >= FULL_UTILISATION * work["capacity"]) & (work["capacity"] > 0)).groupby("local_hour")["full"].mean()
    table = pd.DataFrame(
        {
            "Hour (IST)": [f"{h:02d}:00" for h in average.index],
            "Average GSU capacity (units)": average["capacity"].to_numpy(),
            "Average served by GSU (units)": average["dedicated"].to_numpy(),
            "Average utilisation": np.where(average["capacity"] > 0, average["dedicated"] / average["capacity"].where(average["capacity"] > 0, 1), 0.0),
            "Peak minute utilisation": peak.reindex(average.index).to_numpy(),
            "Share of minutes at full capacity": full.reindex(average.index).to_numpy(),
            "Average spillover (units)": average["spillover"].to_numpy(),
            "Average shared (units)": average["shared"].to_numpy(),
            "Average shared that fitted in spare capacity (units)": average["avoidable"].to_numpy(),
        }
    )
    return table


def _daily(minutes: pd.DataFrame, billing: pd.DataFrame, cost_daily: pd.DataFrame, period: Period, config: AppConfig, tokens: pd.DataFrame | None = None) -> pd.DataFrame:
    m = _in(minutes, period)
    if m is None or m.empty:
        return pd.DataFrame()
    token_totals = tokens.groupby("usage_date")["tokens"].sum() if tokens is not None and len(tokens) else pd.Series(dtype=float)
    rows = []
    for day in sorted(m["usage_date"].unique()):
        day_ts = pd.Timestamp(day)
        p = Period("d", f"{day_ts:%d %b %Y}", day_ts.date(), day_ts.date())
        row = _actuals_row(p, minutes, billing, _gsu_cost(cost_daily, p, minutes, config))
        rows.append(
            {
                "Date": day_ts.date(),
                "GSUs": row["Average GSUs"],
                "Utilisation": row["Utilisation"],
                "GSU capacity (units)": row["GSU capacity (units)"],
                "Served by GSU (units)": row["Served by GSU (units)"],
                "Spillover (units)": row["Spillover (units)"],
                "Shared (units)": row["Shared (units)"],
                "Tokens (all traffic types)": float(token_totals.get(day_ts, 0.0)),
                "GSU cost": row["GSU cost"],
                "Pay-as-you-go cost (billed)": row["Pay-as-you-go cost (billed)"],
                "Pay-as-you-go value of GSU traffic": row["Pay-as-you-go value of GSU traffic"],
                "GSU saving (negative = overspend)": row["GSU saving (negative = overspend)"],
                "Spillover cost (estimate)": row["Spillover cost (estimate)"],
                "Shared cost (estimate)": row["Shared cost (estimate)"],
            }
        )
    return pd.DataFrame(rows)


def attribute_shared(minutes: pd.DataFrame, billing: pd.DataFrame, period: Period, config: AppConfig) -> tuple[pd.DataFrame, pd.DataFrame, dict]:
    gsu = config.gsu
    m = _in(minutes, period)
    b = _in(billing, period)
    info = {"headroom_hours": 0, "hours": 0, "calibration": None}
    if m is None or m.empty or b is None or b.empty:
        return pd.DataFrame(), pd.DataFrame(), info

    hourly = m.groupby("hour").agg(
        S=("spillover", "sum"),
        Sh=("shared", "sum"),
        avoidable=("avoidable_shared", "sum"),
        capacity=("capacity", "sum"),
        dedicated=("dedicated", "sum"),
    )
    hourly["headroom"] = hourly["S"] <= gsu.headroom_tolerance_units
    info["hours"] = int(len(hourly))
    info["headroom_hours"] = int(hourly["headroom"].sum())

    region = b[b["in_region"]].copy()
    outside = b[~b["in_region"]].copy()

    billed_units = float(region["units_raw"].sum())
    monitored = float((hourly["S"] + hourly["Sh"]).sum())
    factor = monitored / billed_units if billed_units > 0 and monitored > 0 else 1.0
    info["calibration"] = factor if billed_units > 0 and monitored > 0 else None
    region["units"] = region["units_raw"] * factor

    keys = ["portfolio", "team"]
    team_hour = region.groupby(keys + ["usage_hour"], as_index=False).agg(units=("units", "sum"), tokens=("tokens", "sum"), cost=("amount", "sum"))
    team_hour = team_hour.merge(hourly, left_on="usage_hour", right_index=True, how="left")
    team_hour["monitored"] = team_hour["S"].notna()
    for column in ("S", "Sh", "avoidable"):
        team_hour[column] = team_hour[column].fillna(0.0)
    team_hour["headroom"] = team_hour["headroom"].fillna(False).astype(bool) & team_hour["monitored"]

    margin = 1.0 + gsu.confirmed_shared_margin
    team_hour["lower"] = np.where(team_hour["monitored"], (team_hour["units"] - margin * team_hour["S"]).clip(lower=0.0), 0.0)

    headroom_shared = float(hourly.loc[hourly["headroom"], "Sh"].sum())
    headroom_team = team_hour[team_hour["headroom"]].groupby(keys)["units"].sum()
    share = (headroom_team / headroom_shared) if headroom_shared > 0 else pd.Series(dtype=float)
    team_hour["share_of_shared"] = team_hour.set_index(keys).index.map(lambda k: float(share.get(k, 0.0)))
    has_reference = headroom_shared > 0
    estimate = np.where(has_reference, team_hour["share_of_shared"] * team_hour["Sh"], team_hour["lower"])
    estimate = np.minimum(np.maximum(estimate, team_hour["lower"]), team_hour["units"])
    team_hour["estimate"] = np.where(team_hour["monitored"], estimate, 0.0)
    est_total = team_hour.groupby("usage_hour")["estimate"].transform("sum")
    team_hour["avoidable_team"] = np.where(est_total > 0, team_hour["avoidable"] * team_hour["estimate"] / est_total.where(est_total > 0, 1), 0.0)
    team_hour["avoidable_team"] = np.minimum(team_hour["avoidable_team"], team_hour["estimate"])

    unit_to_tokens = np.where(team_hour["units"] > 0, team_hour["tokens"] / team_hour["units"].where(team_hour["units"] > 0, 1), 0.0)
    unit_to_cost = np.where(team_hour["units"] > 0, team_hour["cost"] / team_hour["units"].where(team_hour["units"] > 0, 1), 0.0)
    team_hour["lower_tokens"] = team_hour["lower"] * unit_to_tokens
    team_hour["lower_cost"] = team_hour["lower"] * unit_to_cost
    team_hour["est_tokens"] = team_hour["estimate"] * unit_to_tokens
    team_hour["est_cost"] = team_hour["estimate"] * unit_to_cost
    team_hour["avoidable_cost"] = team_hour["avoidable_team"] * unit_to_cost
    team_hour["active"] = team_hour["tokens"] > 0

    grouped = team_hour.groupby(keys).agg(
        payg_tokens=("tokens", "sum"),
        payg_cost=("cost", "sum"),
        hours=("active", "sum"),
        headroom_hours=("headroom", lambda s: int((s & team_hour.loc[s.index, "active"]).sum())),
        lower_tokens=("lower_tokens", "sum"),
        lower_cost=("lower_cost", "sum"),
        est_tokens=("est_tokens", "sum"),
        est_cost=("est_cost", "sum"),
        avoidable_cost=("avoidable_cost", "sum"),
        unmonitored_tokens=("tokens", lambda s: float(s[~team_hour.loc[s.index, "monitored"]].sum())),
    )
    outside_totals = outside.groupby(keys).agg(outside_tokens=("tokens", "sum"), outside_cost=("amount", "sum"))
    grouped = grouped.join(outside_totals, how="outer").fillna(0.0)

    rows = []
    for (portfolio, team), r in grouped.iterrows():
        total_tokens = r["payg_tokens"] + r["outside_tokens"]
        est_share = _ratio(r["est_tokens"], r["payg_tokens"])
        lower_share = _ratio(r["lower_tokens"], r["payg_tokens"])
        if total_tokens > 0 and r["outside_tokens"] / total_tokens >= 0.5:
            label = CLASS_OUTSIDE
            evidence = "Most of its traffic runs outside the GSU region, so the GSUs cannot serve it."
        elif r["payg_tokens"] < gsu.classification_min_tokens:
            label = CLASS_LOW
            evidence = "Too little pay-as-you-go traffic in the GSU region to classify."
        elif r["lower_tokens"] > gsu.confirmed_shared_min_share * r["payg_tokens"]:
            if not has_reference:
                label = CLASS_UNDETERMINED
                evidence = "Sent more pay-as-you-go traffic in some hours than the total spillover, so part of it was shared. No idle hours in the period to estimate the rest."
            elif (est_share or 0) >= gsu.shared_only_share:
                label = CLASS_SHARED_ONLY
                evidence = f"Pay-as-you-go traffic in {int(r['headroom_hours'])} hour(s) when the GSUs had spare capacity; it keeps the same share of shared traffic in busy hours."
            else:
                label = CLASS_MIXED
                evidence = f"Pay-as-you-go traffic in {int(r['headroom_hours'])} idle-capacity hour(s); in busy hours part of it is spillover."
        else:
            label = CLASS_SPILLOVER
            evidence = "All pay-as-you-go traffic fell in hours where spillover was larger than the team's own traffic."
        rows.append(
            {
                "Portfolio": portfolio,
                "Team": team,
                "Classification": label,
                "Pay-as-you-go tokens (GSU region)": r["payg_tokens"],
                "Pay-as-you-go cost (GSU region)": r["payg_cost"],
                "Hours with pay-as-you-go": int(r["hours"]),
                "Of which hours with spare GSU capacity": int(r["headroom_hours"]),
                "Confirmed shared tokens": r["lower_tokens"],
                "Confirmed shared cost": r["lower_cost"],
                "Estimated shared tokens": r["est_tokens"],
                "Estimated shared cost": r["est_cost"],
                "Estimated spillover tokens": max(0.0, r["payg_tokens"] - r["est_tokens"]),
                "Estimated shared share": est_share,
                "Confirmed shared share": lower_share,
                "Avoidable shared cost (sent while GSUs were idle)": r["avoidable_cost"],
                "Tokens outside GSU region": r["outside_tokens"],
                "Cost outside GSU region": r["outside_cost"],
                "Tokens in hours without Monitoring data": r["unmonitored_tokens"],
                "Evidence": evidence,
            }
        )
    teams = pd.DataFrame(rows)
    if len(teams):
        teams = teams.sort_values(["Estimated shared cost", "Pay-as-you-go cost (GSU region)"], ascending=False).reset_index(drop=True)

    outside_detail = pd.DataFrame()
    if len(outside):
        outside_detail = (
            outside.groupby(["portfolio", "team", "region"], as_index=False)
            .agg(tokens=("tokens", "sum"), cost=("amount", "sum"))
            .rename(columns={"portfolio": "Portfolio", "team": "Team", "region": "Region", "tokens": "Tokens", "cost": "Cost"})
            .sort_values("Cost", ascending=False)
        )
    return teams, outside_detail, info


def _token_traffic(tokens: pd.DataFrame, period: Period) -> pd.DataFrame:
    if tokens is None or tokens.empty:
        return pd.DataFrame()
    frame = _in(tokens, period)
    if frame is None or frame.empty:
        return pd.DataFrame()
    pivot = frame.pivot_table(index="type", columns="request_type", values="tokens", aggfunc="sum", fill_value=0.0)
    for column in ("dedicated", "spillover", "shared"):
        if column not in pivot.columns:
            pivot[column] = 0.0
    pivot = pivot[["dedicated", "spillover", "shared"] + [c for c in pivot.columns if c not in ("dedicated", "spillover", "shared")]]
    pivot["Total"] = pivot.sum(axis=1)
    pivot.loc["Total"] = pivot.sum(axis=0)
    table = pivot.reset_index().rename(
        columns={"type": "Token type", "dedicated": "Served by GSU", "spillover": "Spillover", "shared": "Shared"}
    )
    table.columns = [str(c) for c in table.columns]
    return table


def _empty_result(reason: str, flag: bool = True) -> GsuResult:
    sheet = Sheet("GSU Economics", [Block(pd.DataFrame({"Status": [reason]}), title="GSU economics not available")])
    flags = [f"GSU economics not produced: {reason}"] if flag else []
    return GsuResult(sheet=sheet, flags=flags, available=False)


def _term_prices(config: AppConfig, fees: pd.DataFrame) -> dict[str, float]:
    prices: dict[str, float] = {}
    for term, price in (config.gsu.term_prices or {}).items():
        try:
            prices[normal_term(term)] = float(price)
        except (TypeError, ValueError):
            continue
    for order in config.gsu_orders:
        term = normal_term(order.term)
        if order.price_per_gsu_day and term and term not in prices:
            prices[term] = float(order.price_per_gsu_day)
    if fees is not None and len(fees):
        by_term = fees[fees["term"] != ""].groupby("term")[["amount", "gsu_days"]].sum()
        for term, row in by_term.iterrows():
            if term not in prices and row["gsu_days"] > 0:
                prices[str(term)] = float(row["amount"]) / float(row["gsu_days"])
    return prices


def _pair_term_and_end(config: AppConfig, model: str, location: str, day: date, fees: pd.DataFrame) -> tuple[str, date | None]:
    pair_orders = orders_for(config, model, location)
    active = [order for order in pair_orders if order.active_on(day)]
    if active:
        terms = sorted({normal_term(order.term) for order in active if order.term})
        return ", ".join(terms), max(order.end for order in active)
    term = ""
    if fees is not None and len(fees):
        recent = fees[(fees["term"] != "") & (fees["amount"] > 0)].sort_values("usage_date")
        if len(recent):
            term = str(recent["term"].iloc[-1])
    end = config.gsu.commitment_end if (len(config.gsu_orders) == 0 and model == config.gsu.model_id) else None
    return term, end


def _section(
    model: str,
    location: str,
    minutes: pd.DataFrame,
    billing: pd.DataFrame,
    tokens: pd.DataFrame,
    cost_daily: pd.DataFrame,
    plan: ReportPlan,
    config: AppConfig,
    weights: dict,
    weight_source: str,
    weight_notes: list[str],
    fees: pd.DataFrame,
    term_prices: dict[str, float],
    multi: bool,
) -> PairSection:
    gsu = config.gsu
    prefix = f"{model} ({location}): " if multi else ""
    flags: list[str] = []
    actual_rows = [_actuals_row(p, minutes, billing, _gsu_cost(cost_daily, p, minutes, config), tokens) for p in plan.periods]
    actuals = pd.DataFrame(actual_rows)

    main = plan.main_period
    main_row = actual_rows[-1]
    price = (main_row["Pay-as-you-go price per 1M units"] or 0.0) / 1_000_000
    m_main = _in(minutes, main)
    gsu_cost_main = main_row["GSU cost"]
    term, commitment_end = _pair_term_and_end(config, model, location, plan.report_day, fees)
    scenarios, marginal, meta = (pd.DataFrame(), pd.DataFrame(), {})
    has_gsus = float(m_main["gsu_limit"].sum()) > 0 if len(m_main) else False
    held = m_main[m_main["gsu_limit"] > 0] if has_gsus else m_main
    partial = has_gsus and len(held) < len(m_main)
    held_days = int(held["usage_date"].nunique()) if len(held) else 0
    problems: list[str] = []
    if price > 0 and len(held):
        alternatives = {t: p for t, p in term_prices.items() if t != term}
        scenarios, marginal, meta = _guarded(
            "scenarios", problems, lambda: _scenarios(held, price, gsu_cost_main, gsu.scenario_max_gsus, alternatives), (pd.DataFrame(), pd.DataFrame(), {})
        )
    else:
        flags.append(f"{prefix}No pay-as-you-go price could be derived for {model} in this period, so GSU scenarios were skipped.")

    profile = _guarded("hour-of-day profile", problems, lambda: _hour_profile(held), pd.DataFrame())
    daily = _guarded("daily GSU economics", problems, lambda: _daily(minutes, billing, cost_daily, main, config, tokens), pd.DataFrame())
    teams, outside, info = _guarded(
        "shared traffic by team",
        problems,
        lambda: attribute_shared(minutes, billing, main, config),
        (pd.DataFrame(), pd.DataFrame(), {"headroom_hours": 0, "hours": 0, "calibration": None}),
    )
    traffic = _guarded("tokens by traffic type", problems, lambda: _token_traffic(tokens, main), pd.DataFrame())
    for problem in problems:
        flags.append(f"{prefix}Part of the GSU analysis for {model} could not be produced: {problem}. The other parts are shown.")

    calibration_rows = [
        ("Throughput units", "Burndown-adjusted tokens, as Google measures usage against the GSU limit (consumed_token_throughput)."),
        ("Token weights used for billed tokens", ", ".join(f"{k} {v:.3g}" for k, v in weights.items())),
        ("Source of the token weights", weight_source),
    ]
    calibration_rows += [("Weight calculation note", note) for note in weight_notes]
    calibration_rows += [("Part not produced", problem) for problem in problems]
    calibration_rows.append(
        (
            "Calibration factor (Monitoring pay-as-you-go units / weighted billed tokens)",
            f"{info['calibration']:.3f}" if info.get("calibration") else "Not available",
        )
    )
    calibration_rows.append(("Hours analysed / hours with spare GSU capacity (no spillover)", f"{info['hours']} / {info['headroom_hours']}"))
    per_gsu_tps = float(m_main.loc[m_main["gsu_limit"] > 0, "per_gsu_capacity"].median() / 60.0) if has_gsus else None
    if per_gsu_tps:
        calibration_rows.append(("Capacity per GSU (units per second)", f"{per_gsu_tps:,.0f}"))
    if meta:
        actual_spill = main_row["Spillover (units)"]
        simulated = meta.get("simulated_spillover")
        calibration_rows.append(
            (
                "Simulated spillover at current GSUs vs actual",
                f"{simulated:,.0f} vs {actual_spill:,.0f} units ({_ratio(simulated, actual_spill) or 0:.0%})" if simulated is not None else "n/a",
            )
        )
        calibration_rows.append(("GSU cost per GSU per day (from billing)", format_inr(meta["cost_per_gsu_day"])))
    if term:
        calibration_rows.append(("Term", term))
    if commitment_end:
        calibration_rows.append(("Current commitment ends", f"{commitment_end:%d %b %Y}"))
    calibration_rows += [
        ("Granularity", "Scenarios use per-minute demand. GSU capacity applies per second, so real spillover is slightly higher than simulated; the calibration row above shows the gap."),
        ("Shared traffic", "Requests sent as shared never use the GSUs, even when they are idle. Spillover only happens when the GSUs are full."),
        ("Team attribution", "Monitoring has no team labels. Confirmed shared traffic is a lower bound from hours where a team's pay-as-you-go traffic exceeded total spillover. The estimate applies each team's share of shared traffic in idle-capacity hours to busy hours. Exact per-request attribution needs Vertex AI request-response logging."),
        ("Raw-token check", "The pay-as-you-go value from raw tokens multiplies the GSU-served tokens of each type by that type's billed price. It does not depend on the burndown weights and should be close to the unit-based value."),
        ("Reliability", "Pay-as-you-go traffic has no reserved capacity and can be throttled at peak. Fewer GSUs lowers cost but raises that risk."),
    ]
    if info.get("calibration") and not 0.75 <= info["calibration"] <= 1.33:
        flags.append(
            f"{prefix}GSU calibration factor is {info['calibration']:.2f}; billed tokens and Monitoring units disagree by more than 25%. Check the token weights for {model}."
        )
    base = gsu.token_weights
    if weight_source != WEIGHTS_CONFIGURED:
        moved = [
            f"{category} {weights[category]:.2f} (configured {base[category]:g})"
            for category in ("input", "output")
            if base.get(category) and abs(weights[category] - base[category]) / base[category] > gsu.weight_change_flag
        ]
        if moved:
            flags.append(
                f"Burndown weights for {model} calculated from Cloud Monitoring differ from gsu.token_weights by more than {gsu.weight_change_flag:.0%}: "
                f"{', '.join(moved)}. The calculated weights were used."
            )

    summary: list[tuple[str, str]] = []
    util = main_row["Utilisation"]
    break_even = main_row["Break-even utilisation"]
    saving = main_row["GSU saving (negative = overspend)"]
    if partial:
        summary.append((f"{prefix}GSUs (average while held)", f"{float(held['gsu_limit'].mean()):.1f} on {held_days} day(s) of {int(m_main['usage_date'].nunique())}"))
    else:
        summary.append((f"{prefix}GSUs (average)", f"{main_row['Average GSUs']:.1f}"))
    summary.append((f"{prefix}Utilisation", f"{util:.1%}" if util is not None else "n/a"))
    summary.append((f"{prefix}Break-even utilisation", f"{break_even:.1%}" if break_even is not None else "n/a"))
    summary.append((f"{prefix}GSU cost", format_inr(main_row["GSU cost"])))
    if main_row["Pay-as-you-go value of GSU traffic"] is not None:
        summary.append((f"{prefix}Same traffic at pay-as-you-go prices", format_inr(main_row["Pay-as-you-go value of GSU traffic"])))
    if main_row["Pay-as-you-go value of GSU traffic (raw tokens x prices)"] is not None:
        summary.append((f"{prefix}Same traffic, raw tokens x billed prices", format_inr(main_row["Pay-as-you-go value of GSU traffic (raw tokens x prices)"])))
    if saving is not None:
        summary.append((f"{prefix}GSU saving" if saving >= 0 else f"{prefix}GSU overspend", format_inr(abs(saving))))
    if main_row["Spillover cost (estimate)"] is not None:
        summary.append((f"{prefix}Spillover cost (estimate)", format_inr(main_row["Spillover cost (estimate)"])))
    if main_row["Shared cost (estimate)"] is not None:
        summary.append((f"{prefix}Shared traffic cost (estimate)", format_inr(main_row["Shared cost (estimate)"])))
    if main_row["Avoidable shared cost (estimate)"] is not None:
        summary.append((f"{prefix}Shared sent while GSUs had spare capacity", format_inr(main_row["Avoidable shared cost (estimate)"])))
    if meta:
        summary.append((f"{prefix}Cost-optimal GSU count", f"{meta['best']} (saves {format_inr(meta['saving_best'])} vs {meta['current']} in this period)"))
        summary.append((f"{prefix}Cost-optimal if shared traffic used the GSUs", f"{meta['best_all']} (saves {format_inr(meta['saving_best_all'])})"))
        capacity = main_row["GSU capacity (units)"]
        for alt_term, day_price in term_prices.items():
            if alt_term == term or not capacity or not price:
                continue
            alt_cost = float(day_price) * float(m_main["gsu_limit"].sum()) / 1440.0
            summary.append((f"{prefix}Break-even utilisation at the {alt_term} price", f"{alt_cost / capacity / price:.1%}"))
    if term:
        summary.append((f"{prefix}Term", term))
    if commitment_end:
        summary.append((f"{prefix}Commitment ends", f"{commitment_end:%d %b %Y}"))

    if saving is not None and saving < 0 and has_gsus:
        flags.append(
            f"{prefix}GSUs cost {format_inr(-saving)} more than the same traffic at pay-as-you-go prices in {main.label} "
            f"(utilisation {util:.0%}, break-even {break_even:.0%})."
        )
    if main_row["Avoidable shared cost (estimate)"] and has_gsus:
        flags.append(
            f"{prefix}{format_inr(main_row['Avoidable shared cost (estimate)'])} of shared traffic in {main.label} was sent while the GSUs had spare capacity."
        )
    if meta and meta["best"] != meta["current"]:
        flags.append(f"{prefix}Cost-optimal GSU count for {main.label} is {meta['best']} (currently {meta['current']}), saving {format_inr(meta['saving_best'])}.")
    if len(teams):
        shared_only = teams[teams["Classification"] == CLASS_SHARED_ONLY]
        if len(shared_only):
            names = ", ".join(f"{p} / {t}" for p, t in zip(shared_only["Portfolio"].head(8), shared_only["Team"].head(8)))
            flags.append(f"{prefix}Teams sending only shared traffic (bypassing the GSUs): {names}.")
        outside_teams = teams[teams["Classification"] == CLASS_OUTSIDE]
        if len(outside_teams):
            names = ", ".join(f"{p} / {t}" for p, t in zip(outside_teams["Portfolio"].head(8), outside_teams["Team"].head(8)))
            flags.append(f"Teams calling {model} outside {location}, where the GSUs cannot serve them: {names}.")

    unit_cols = [c for c in actuals.columns if "(units)" in c]
    money_cols = [
        "GSU cost",
        "Pay-as-you-go cost (billed)",
        "Pay-as-you-go price per 1M units",
        "GSU cost per 1M units of capacity",
        "Pay-as-you-go value of GSU traffic",
        "Pay-as-you-go value of GSU traffic (raw tokens x prices)",
        "GSU saving (negative = overspend)",
        "Spillover cost (estimate)",
        "Shared cost (estimate)",
        "Avoidable shared cost (estimate)",
        "Blended cost per 1M units",
    ]
    pct_cols = ["Utilisation", "Share of minutes at full capacity", "Break-even utilisation"]
    title_prefix = f"{model}, {location}: " if multi else ""
    blocks = [
        Block(
            pd.DataFrame([(k[len(prefix):] if prefix and k.startswith(prefix) else k, v) for k, v in summary], columns=["Item", main.label]),
            title=f"GSU verdict, {main.label} ({model}, {location})",
            note="Positive saving means the GSUs cost less than the same traffic would at pay-as-you-go prices.",
        ),
        Block(actuals, title=f"{title_prefix}Actuals by period", money=money_cols, numbers=unit_cols + ["Average GSUs"], integers=["Minutes at full capacity"], percents=pct_cols),
    ]
    if len(scenarios):
        scenario_money = [c for c in scenarios.columns if "cost" in c.lower() or c == "Difference from current"]
        blocks.append(
            Block(
                scenarios,
                title=f"{title_prefix}Scenarios: total cost for 0 to {int(scenarios['GSUs'].max())} GSUs, {main.label}",
                note=(
                    "Each row replays the period minute by minute with that many GSUs. Shared traffic stays pay-as-you-go unless stated. "
                    "Columns at other terms use the price per GSU per day for that term."
                    + (f" Only the {held_days} day(s) when {model} had GSUs are replayed." if partial else "")
                ),
                money=scenario_money,
                numbers=["Served by GSU (units)", "Spillover (units)"],
                percents=["Utilisation"],
                integers=["GSUs"],
            )
        )
        blocks.append(
            Block(
                marginal,
                title=f"{title_prefix}Value of each GSU",
                note="The k-th GSU only serves demand above what the first k-1 GSUs can handle.",
                money=["Pay-as-you-go value of units served", "Cost of this GSU", "Net (value minus cost)"],
                numbers=["Units served"],
                integers=["GSU number", "Minutes with work"],
                percents=["Utilisation"],
            )
        )
    blocks.append(
        Block(
            profile,
            title=f"{title_prefix}Hour-of-day profile (IST), average per day, {main.label}",
            numbers=[c for c in profile.columns if "(units)" in c],
            percents=["Average utilisation", "Peak minute utilisation", "Share of minutes at full capacity"],
        )
    )
    blocks.append(
        Block(
            daily,
            title=f"{title_prefix}Daily GSU economics",
            money=[c for c in daily.columns if "cost" in c.lower() or "value" in c.lower() or "saving" in c.lower()],
            numbers=[c for c in daily.columns if "(units)" in c or "Tokens" in c] + ["GSUs"],
            percents=["Utilisation"],
            dates=["Date"],
        )
    )
    team_money = [c for c in teams.columns if "cost" in c.lower()]
    team_tokens = [c for c in teams.columns if "tokens" in c.lower()]
    blocks.append(
        Block(
            teams,
            title=f"{title_prefix}Shared traffic by portfolio and team, {main.label}",
            note=(
                f"Only {model} pay-as-you-go traffic in {gsu.project}. Confirmed shared is certain; estimated shared uses the team's share of "
                "shared traffic in hours when the GSUs had spare capacity. Teams with no pay-as-you-go traffic do not appear: they run entirely on the GSUs."
            ),
            money=team_money,
            numbers=team_tokens,
            integers=["Hours with pay-as-you-go", "Of which hours with spare GSU capacity"],
            percents=["Estimated shared share", "Confirmed shared share"],
        )
    )
    if len(teams):
        portfolios = (
            teams.groupby("Portfolio", as_index=False)[
                [
                    "Pay-as-you-go tokens (GSU region)",
                    "Pay-as-you-go cost (GSU region)",
                    "Confirmed shared tokens",
                    "Estimated shared tokens",
                    "Estimated shared cost",
                    "Estimated spillover tokens",
                    "Avoidable shared cost (sent while GSUs were idle)",
                    "Tokens outside GSU region",
                    "Cost outside GSU region",
                ]
            ]
            .sum()
            .sort_values("Estimated shared cost", ascending=False)
        )
        blocks.append(
            Block(
                portfolios,
                title=f"{title_prefix}Shared traffic by portfolio",
                money=[c for c in portfolios.columns if "cost" in c.lower()],
                numbers=[c for c in portfolios.columns if "tokens" in c.lower()],
            )
        )
    blocks.append(Block(outside, title=f"{model} traffic outside {location} (never served by the GSUs)", money=["Cost"], numbers=["Tokens"]))
    blocks.append(
        Block(
            traffic,
            title=f"{title_prefix}Tokens by traffic type from Cloud Monitoring, {main.label}",
            note="Served by GSU tokens never appear in the billing export. Monitoring cannot attribute them to portfolios.",
            numbers=[c for c in traffic.columns if c != "Token type"],
        )
    )
    blocks.append(Block(pd.DataFrame(calibration_rows, columns=["Item", "Detail"]), title=f"{title_prefix}Method, calibration and notes"))

    hourly_store = pd.DataFrame()
    if len(m_main):
        store_period = Period("store", "store", plan.report_day, plan.report_day) if plan.report_type != "monthly" else main
        hourly_store = (
            _in(minutes, store_period)
            .groupby("hour", as_index=False)
            .agg(
                gsu_limit=("gsu_limit", "max"),
                capacity=("capacity", "sum"),
                dedicated=("dedicated", "sum"),
                spillover=("spillover", "sum"),
                shared=("shared", "sum"),
            )
        )
        hourly_store.insert(1, "model", model)
        hourly_store.insert(2, "location", location)

    if len(actuals):
        actuals.insert(0, "Model", model)
        actuals.insert(1, "Region", location)
    if len(teams):
        teams.insert(0, "Model", model)

    return PairSection(
        model=model,
        location=location,
        blocks=blocks,
        flags=flags,
        summary=summary,
        actuals=actuals,
        scenarios=scenarios,
        teams=teams,
        hourly=hourly_store,
        daily=daily,
        minutes=minutes,
        price=price,
        cost_daily=cost_daily,
        weights=weights,
        weight_source=weight_source,
        term=term,
        commitment_end=commitment_end,
    )


def _store_daily(section: PairSection, minutes_all: pd.DataFrame, tokens: pd.DataFrame, billing: pd.DataFrame, config: AppConfig) -> pd.DataFrame:
    m = section.minutes
    if m is None or m.empty:
        return pd.DataFrame(columns=DAILY_STORE_COLUMNS)
    grouped = m.groupby("usage_date").agg(
        gsu_minutes=("gsu_limit", "sum"),
        minutes=("gsu_limit", "size"),
        capacity_units=("capacity", "sum"),
        dedicated_units=("dedicated", "sum"),
        spillover_units=("spillover", "sum"),
        shared_units=("shared", "sum"),
    )
    grouped["gsus"] = grouped["gsu_minutes"] / grouped["minutes"].where(grouped["minutes"] > 0, 1)
    fee = section.cost_daily.groupby("usage_date")["amount"].sum() if section.cost_daily is not None and len(section.cost_daily) else pd.Series(dtype=float)
    if config.gsu.gsu_cost_per_gsu_day:
        grouped["gsu_cost"] = float(config.gsu.gsu_cost_per_gsu_day) * grouped["gsu_minutes"] / 1440.0
    else:
        grouped["gsu_cost"] = [float(fee.get(day, 0.0)) for day in grouped.index]
    if billing is not None and len(billing):
        payg = billing[billing["in_region"]].groupby("usage_date")["amount"].sum()
    else:
        payg = pd.Series(dtype=float)
    grouped["payg_cost"] = [float(payg.get(day, 0.0)) for day in grouped.index]
    totals = tokens.groupby("usage_date")["tokens"].sum() if tokens is not None and len(tokens) else pd.Series(dtype=float)
    grouped["tokens"] = [float(totals.get(day, 0.0)) for day in grouped.index]
    grouped["term"] = section.term
    grouped["model"] = section.model
    grouped["location"] = section.location
    grouped = grouped.reset_index()
    return grouped[DAILY_STORE_COLUMNS]


def _stable_state(day_rows: pd.DataFrame) -> tuple | None:
    state = []
    for row in day_rows.itertuples(index=False):
        gsus = float(row.gsus)
        if abs(gsus - round(gsus)) > STABLE_TOLERANCE:
            return None
        if round(gsus) > 0:
            state.append((str(row.model), str(row.location), int(round(gsus))))
    return tuple(sorted(state))


def _describe_state(state: tuple) -> str:
    if not state:
        return "no GSUs"
    return ", ".join(f"{gsus} x {model} ({location})" for model, location, gsus in state)


def _side_metrics(rows: pd.DataFrame, days: list) -> dict:
    subset = rows[rows["usage_date"].isin(days)]
    count = max(1, len(days))
    gsu_cost = float(subset["gsu_cost"].sum()) / count
    payg = float(subset["payg_cost"].sum()) / count
    tokens = float(subset["tokens"].sum()) / count
    capacity = float(subset["capacity_units"].sum())
    dedicated = float(subset["dedicated_units"].sum())
    return {
        "GSU fee per day": gsu_cost,
        "Pay-as-you-go cost per day (billed, GSU models in region)": payg,
        "Total per day": gsu_cost + payg,
        "Tokens per day (Cloud Monitoring, all traffic types)": tokens,
        "Cost per 1M tokens": (gsu_cost + payg) / tokens * 1_000_000 if tokens > 0 else None,
        "Utilisation": dedicated / capacity if capacity > 0 else None,
        "Spillover units per day": float(subset["spillover_units"].sum()) / count,
        "Shared units per day": float(subset["shared_units"].sum()) / count,
    }


def change_analysis(
    daily: pd.DataFrame,
    sections: dict[tuple[str, str], PairSection],
    config: AppConfig,
    max_changes: int = 10,
) -> tuple[list[dict], list[Block]]:
    if daily is None or daily.empty:
        return [], []
    frame = daily.copy()
    frame["usage_date"] = pd.to_datetime(frame["usage_date"])
    days = sorted(frame["usage_date"].unique())
    states: list[tuple[pd.Timestamp, tuple]] = []
    for day in days:
        state = _stable_state(frame[frame["usage_date"] == day])
        if state is not None:
            states.append((pd.Timestamp(day), state))
    window = max(1, int(config.gsu.change_compare_days))
    changes: list[dict] = []
    for index in range(1, len(states)):
        day, state = states[index]
        previous_state = states[index - 1][1]
        if state == previous_state:
            continue
        before = []
        j = index - 1
        while j >= 0 and states[j][1] == previous_state and len(before) < window:
            before.insert(0, states[j][0])
            j -= 1
        after = []
        k = index
        while k < len(states) and states[k][1] == state and len(after) < window:
            after.append(states[k][0])
            k += 1
        transition = [d for d in days if states[index - 1][0] < d < day]
        changes.append({"date": day, "old": previous_state, "new": state, "before": before, "after": after, "transition": transition})
    changes = changes[-max_changes:][::-1]

    blocks: list[Block] = []
    for change in changes:
        before = _side_metrics(frame, change["before"])
        after = _side_metrics(frame, change["after"])
        rows = []
        for metric in before:
            b, a = before[metric], after[metric]
            delta = (a - b) if (a is not None and b is not None) else None
            pct = (delta / b) if (delta is not None and b and metric != "Utilisation") else None
            rows.append({"Measure": metric, "Before": b, "After": a, "Change": delta, "Change %": pct})
        old_pairs = {(m, l): n for m, l, n in change["old"]}
        new_pairs = {(m, l): n for m, l, n in change["new"]}
        replay_note = ""
        if set(old_pairs) == set(new_pairs) and old_pairs:
            replay_total = 0.0
            actual_total = 0.0
            replayed_days = 0
            for pair, old_n in old_pairs.items():
                section = sections.get(pair)
                if section is None:
                    replayed_days = 0
                    break
                m = section.minutes[section.minutes["usage_date"].isin(change["after"])]
                if m.empty or section.price <= 0:
                    replayed_days = 0
                    break
                gsu_minutes = float(m["gsu_limit"].sum())
                pair_days = frame[(frame["model"] == pair[0]) & (frame["location"] == pair[1]) & (frame["usage_date"].isin(m["usage_date"].unique()))]
                fee = float(pair_days["gsu_cost"].sum())
                cost_per_gsu_minute = fee / gsu_minutes if gsu_minutes else 0.0
                replay_total += replay_cost(m, old_n, section.price, cost_per_gsu_minute)
                actual_total += replay_cost(m, float(m["gsu_limit"].mean()), section.price, cost_per_gsu_minute)
                replayed_days = max(replayed_days, int(m["usage_date"].nunique()))
            if replayed_days:
                rows.append({"Measure": "Total per day if the old GSU count had been kept (replayed)", "Before": None, "After": replay_total / replayed_days, "Change": None, "Change %": None})
                rows.append({"Measure": "Total per day with the new count (replayed)", "Before": None, "After": actual_total / replayed_days, "Change": None, "Change %": None})
                rows.append({"Measure": "Saving per day from the change (replayed)", "Before": None, "After": (replay_total - actual_total) / replayed_days, "Change": None, "Change %": None})
                change["replay_saving_per_day"] = (replay_total - actual_total) / replayed_days
                replay_note = (
                    f" The replay re-runs the {replayed_days} later day(s) minute by minute with the old count, using the same demand and prices, "
                    "so it removes the effect of demand growth."
                )
            else:
                replay_note = " No minute-level Cloud Monitoring data for the later days in this run, so no replay."
        elif old_pairs or new_pairs:
            replay_note = " The model changed, so a replay with the old count does not apply."
        table = pd.DataFrame(rows)
        before_text = f"{change['before'][0]:%d %b} to {change['before'][-1]:%d %b}" if change["before"] else "none"
        after_text = f"{change['after'][0]:%d %b} to {change['after'][-1]:%d %b}" if change["after"] else "none"
        transition = f" Changeover day(s) excluded: {', '.join(f'{d:%d %b}' for d in change['transition'])}." if change["transition"] else ""
        blocks.append(
            Block(
                table,
                title=f"Change on {change['date']:%d %b %Y}: {_describe_state(change['old'])} to {_describe_state(change['new'])}",
                note=f"Averages per day. Before: {before_text}. After: {after_text}.{transition}{replay_note} Demand also changes over time, so compare the per-1M-token cost and the replay rather than the totals alone.",
            )
        )
    return changes, blocks


def _format_change_tables(blocks: list[Block]) -> list[Block]:
    formatted = []
    for block in blocks:
        df = block.df.copy()
        for column in ("Before", "After", "Change"):
            df[column] = [
                _format_measure(measure, value)
                for measure, value in zip(df["Measure"], df[column])
            ]
        df["Change %"] = ["" if v is None or pd.isna(v) else f"{v:+.1%}" for v in df["Change %"]]
        formatted.append(Block(df, title=block.title, note=block.note))
    return formatted


def _format_measure(measure: str, value) -> str:
    if value is None or (isinstance(value, float) and np.isnan(value)):
        return ""
    if measure == "Utilisation":
        return f"{value:.1%}"
    if "units" in measure or measure.startswith("Tokens"):
        return f"{value / 1_000_000:,.2f}M"
    return format_inr(value)


def orders_check(
    config: AppConfig,
    plan: ReportPlan,
    fees: pd.DataFrame,
    sections: dict[tuple[str, str], PairSection],
) -> tuple[pd.DataFrame, pd.DataFrame, list[str]]:
    flags: list[str] = []
    orders = config.gsu_orders
    order_rows = []
    for order in orders:
        if order.end <= plan.report_day:
            status = "Expired"
        elif order.start > plan.report_day:
            status = "Not started"
        else:
            status = "Active"
        days_left = (order.end - plan.report_day).days if status == "Active" else None
        order_rows.append(
            {
                "Order": order.order,
                "Model": order.model,
                "Region": order.region,
                "GSUs": order.gsus,
                "Term": order.term,
                "Start": order.start,
                "End": order.end,
                "Status": status,
                "Days left": days_left,
                "Price per GSU per day (from the file)": order.price_per_gsu_day,
            }
        )
        if status == "Active" and days_left is not None and days_left <= config.gsu.renewal_warning_days:
            flags.append(
                f"GSU order {order.order} ({order.gsus:g} x {order.model}, {order.term or 'term not given'}) ends on {order.end:%d %b %Y}, in {days_left} day(s)."
            )
    orders_table = pd.DataFrame(order_rows)

    main = plan.main_period
    day = main.start
    if fees is not None and len(fees):
        billed = fees.groupby("usage_date")["gsu_days"].sum(min_count=1)
        billed.index = pd.to_datetime(billed.index)
    else:
        billed = pd.Series(dtype=float)
    monitor = {}
    observed_hours: dict[pd.Timestamp, set] = {}
    for pair, section in sections.items():
        m = section.minutes
        if m is None or m.empty:
            continue
        hours = m.groupby("hour").agg(gsu=("gsu_limit", "max"), observed=("gsu_observed", "max"), usage_date=("usage_date", "first"))
        observed = hours[hours["observed"]]
        for hour, day_value in zip(observed.index, observed["usage_date"]):
            observed_hours.setdefault(pd.Timestamp(day_value), set()).add(hour)
        monitor[pair] = observed.groupby("usage_date")["gsu"].sum() / 24.0
    fee_days = set(pd.to_datetime(fees["usage_date"])) if fees is not None and len(fees) else set()
    rows = []
    issues: dict[str, list[date]] = {}
    while day <= main.end:
        stamp = pd.Timestamp(day)
        boundary = any(order.start == day or order.end == day for order in orders)
        ordered_total = ordered_gsus(orders, day)
        billed_value = float(billed.get(stamp, np.nan)) if len(billed) else np.nan
        monitored_total = 0.0
        monitored_known = False
        parts = []
        day_known = len(observed_hours.get(stamp, ())) >= MIN_OBSERVED_HOURS
        for pair, by_day in monitor.items():
            if day_known:
                value = round(float(by_day.get(stamp, 0.0)), 2)
                monitored_total += value
                monitored_known = True
                if value > 0:
                    parts.append(f"{value:g} x {pair[0]}")
                pair_ordered = ordered_gsus(orders_for(config, pair[0], pair[1]), day) if config.gsu_orders_loaded else None
                if pair_ordered is not None and not boundary and abs(value - pair_ordered) > 0.5:
                    key = f"Cloud Monitoring shows {value:g} GSUs of {pair[0]} in {pair[1]} but gsu_orders.yaml lists {pair_ordered:g}"
                    issues.setdefault(key, []).append(day)
        status = []
        if boundary:
            status.append("Order start or end day")
        else:
            if config.gsu_orders_loaded and not np.isnan(billed_value) and abs(billed_value - ordered_total) > 0.5:
                key = f"Billing shows GSU fees for {billed_value:.1f} GSUs but gsu_orders.yaml lists {ordered_total:g}"
                issues.setdefault(key, []).append(day)
                status.append("Billing differs from orders")
            if monitored_known and not np.isnan(billed_value) and abs(billed_value - monitored_total) > 0.5:
                key = f"Billing shows GSU fees for {billed_value:.1f} GSUs but Cloud Monitoring shows {monitored_total:g}"
                issues.setdefault(key, []).append(day)
                status.append("Billing differs from Monitoring")
            if monitored_known and monitored_total > 0.5 and np.isnan(billed_value) and stamp not in fee_days:
                key = (
                    "Cloud Monitoring shows GSUs but no GSU fee was found in billing; if Google renamed the fee SKU, add its SKU ID to the gsu rule in rules.yaml. "
                    "The cost is still in the report under its service"
                )
                issues.setdefault(key, []).append(day)
                status.append("No GSU fee in billing")
        rows.append(
            {
                "Date": day,
                "GSUs billed (from the fee usage)": None if np.isnan(billed_value) else billed_value,
                "GSUs in Cloud Monitoring": monitored_total if monitored_known else None,
                "By model": ", ".join(parts),
                "GSUs in gsu_orders.yaml": ordered_total if config.gsu_orders_loaded else None,
                "Check": "; ".join(status) or "Consistent",
            }
        )
        day += timedelta(days=1)
    for message, dates in issues.items():
        listed = ", ".join(f"{d:%d %b}" for d in dates[:5])
        more = f" and {len(dates) - 5} more" if len(dates) > 5 else ""
        flags.append(f"{message} on {len(dates)} day(s) ({listed}{more}).")
    for pair, section in sections.items():
        if config.gsu_orders_loaded and not orders_for(config, pair[0], pair[1]) and float(section.minutes["gsu_limit"].sum()) > 0:
            flags.append(f"Cloud Monitoring shows GSUs of {pair[0]} in {pair[1]}, but gsu_orders.yaml has no order for it. Add the order so the term and end date are known.")
    if not config.gsu_orders_loaded:
        flags.append("gsu_orders.yaml was not found in the config folder, so GSU terms, end dates and order cross-checks are not shown. Costs and verdicts are unaffected.")
    return orders_table, pd.DataFrame(rows), flags


def _pair_fees(included: pd.DataFrame, pair_minutes: dict[tuple[str, str], pd.DataFrame], config: AppConfig) -> tuple[dict[tuple[str, str], pd.DataFrame], list[str]]:
    assigned, unassigned = fee_by_model(included, config)
    flags: list[str] = []
    parts: dict[tuple[str, str], list[pd.DataFrame]] = {pair: [] for pair in pair_minutes}
    leftover = [unassigned] if len(unassigned) else []
    for key, fees in assigned.items():
        group = {pair: frame for pair, frame in pair_minutes.items() if pair_billing_key(pair[0], config) == key}
        if not group:
            leftover.append(fees)
            continue
        if len(group) == 1:
            parts[next(iter(group))].append(fees)
            continue
        split, _ = split_fee(fees, group, config)
        for pair, frame in split.items():
            parts[pair].append(frame)
    if leftover:
        split, flags = split_fee(pd.concat(leftover, ignore_index=True), pair_minutes, config)
        for pair, frame in split.items():
            parts[pair].append(frame)
    result = {}
    for pair, frames in parts.items():
        frames = [f for f in frames if len(f)]
        if frames:
            combined = pd.concat(frames, ignore_index=True)
            combined["usage_date"] = pd.to_datetime(combined["usage_date"])
            result[pair] = combined.groupby("usage_date", as_index=False)["amount"].sum()
        else:
            result[pair] = pd.DataFrame(columns=["usage_date", "amount"])
    return result, flags


def _failed_section(model: str, location: str, minutes: pd.DataFrame, cost_daily: pd.DataFrame, weights: dict, source: str, exc: Exception) -> PairSection:
    status = pd.DataFrame({"Status": [f"Not produced: {describe_error(exc)}. The other models and the rest of the report are unaffected."]})
    return PairSection(
        model=model,
        location=location,
        blocks=[Block(status, title=f"{model}, {location}: GSU analysis not available")],
        flags=[],
        summary=[],
        actuals=pd.DataFrame(),
        scenarios=pd.DataFrame(),
        teams=pd.DataFrame(),
        hourly=pd.DataFrame(),
        daily=pd.DataFrame(),
        minutes=minutes,
        price=0.0,
        cost_daily=cost_daily,
        weights=weights,
        weight_source=source,
        term="",
        commitment_end=None,
    )


def analyse(
    inputs: GsuInputs | None,
    included: pd.DataFrame,
    plan: ReportPlan,
    config: AppConfig,
    history: pd.DataFrame | None = None,
    fee_split: pd.DataFrame | None = None,
) -> GsuResult:
    gsu = config.gsu
    if not gsu.enabled:
        return _empty_result("disabled in report.yaml (gsu.enabled).")
    if inputs is None or inputs.monitoring is None:
        reason = inputs.monitoring_error if inputs and inputs.monitoring_error else "no Cloud Monitoring data was collected."
        return _empty_result(f"Cloud Monitoring data unavailable ({reason})")

    monitoring = inputs.monitoring
    start = min(p.start for p in plan.periods)
    window_start, window_end = hour_window(config.timezone, start, plan.report_day)
    fees = gsu_fee_daily(included)
    flags: list[str] = []

    pairs = list(monitoring.pairs) if monitoring.pairs else detect_pairs(monitoring.limits, config, start, plan.report_day)
    fallback = bool(monitoring.fallback) or not pairs
    if not pairs:
        pairs = [(gsu.model_id, gsu.location)]
    if fallback:
        fee_total = float(fees["amount"].sum()) if len(fees) else 0.0
        if abs(fee_total) < 1e-6 and gsu.auto_detect:
            result = _empty_result("No GSUs were active in this period (no GSU limit in Cloud Monitoring, no active order and no GSU fee in billing).", flag=False)
            result.flags = ["No GSUs were active in this period, so there is no GSU analysis."]
            return result
        if gsu.auto_detect:
            flags.append(
                f"No GSU model was detected in Cloud Monitoring; the analysis assumes {gsu.model_id} in {gsu.location} with {gsu.fallback_gsus:g} GSUs (gsu.model_id and gsu.fallback_gsus)."
            )

    billing_all = prepare_billing(inputs.hourly_billing, config)
    if inputs.billing_error:
        flags.append(f"Hourly billing query for GSU analysis failed: {inputs.billing_error}")

    tokens_all = monitoring.tokens if monitoring.tokens is not None else pd.DataFrame(columns=TOKEN_COLUMNS)
    characters_all = monitoring.characters
    multi = len(pairs) > 1

    pair_minutes: dict[tuple[str, str], pd.DataFrame] = {}
    coverage_hours: set = set()
    for model, location in pairs:
        frame, _ = prepare_minutes(monitoring, config, window_start, window_end, model, location, use_fallback=fallback)
        pair_minutes[(model, location)] = frame
    expected_hours = max(1, int((window_end - window_start).total_seconds() // 3600))
    for frame_source in (monitoring.minutes, monitoring.limits):
        if frame_source is not None and len(frame_source):
            column = "minute" if "minute" in frame_source.columns else "hour"
            coverage_hours.update(pd.to_datetime(frame_source[column], utc=True).dt.floor("h").unique())
    window_hours = pd.date_range(pd.Timestamp(window_start), pd.Timestamp(window_end), freq="h", inclusive="left")
    coverage = len(set(window_hours).intersection(coverage_hours)) / expected_hours
    if coverage < 0.95:
        flags.append(f"Cloud Monitoring covered only {coverage:.0%} of the hours in the GSU analysis window; GSU figures are partial.")

    fee_by_pair, fee_flags = _pair_fees(included, pair_minutes, config)
    if gsu.gsu_cost_per_gsu_day:
        fee_flags = []
    flags.extend(fee_flags)
    term_prices = _term_prices(config, fees)

    sections: dict[tuple[str, str], PairSection] = {}
    for model, location in pairs:
        pair = (model, location)
        minutes = pair_minutes[pair]
        tokens = _prepare_tokens(_select(tokens_all, model, location, config), config)
        characters = _select(characters_all, model, location, config) if characters_all is not None else None
        pair_problems: list[str] = []
        weights, source, notes = _guarded(
            "token weights",
            pair_problems,
            lambda: calibrate_weights(tokens, characters, minutes, config),
            (dict(gsu.token_weights), WEIGHTS_CONFIGURED, []),
        )
        notes = list(notes) + [f"Not produced: {problem}" for problem in pair_problems]
        billing = billing_for_pair(billing_all, model, location, weights, config)
        try:
            sections[pair] = _section(
                model,
                location,
                minutes,
                billing,
                tokens,
                fee_by_pair[pair],
                plan,
                config,
                weights,
                source,
                notes,
                fees,
                term_prices,
                multi,
            )
        except Exception as exc:
            log.warning("GSU analysis for %s in %s failed: %s", model, location, describe_error(exc), exc_info=True)
            sections[pair] = _failed_section(model, location, minutes, fee_by_pair[pair], weights, source, exc)
            flags.append(f"The GSU analysis for {model} in {location} could not be produced ({describe_error(exc)}); the other models are shown.")

    store_frames = []
    later_problems: list[str] = []
    for pair, section in sections.items():
        tokens = _prepare_tokens(_select(tokens_all, pair[0], pair[1], config), config)
        billing = billing_for_pair(billing_all, pair[0], pair[1], section.weights, config)
        store_frames.append(
            _guarded(f"daily GSU history for {pair[0]}", later_problems, lambda: _store_daily(section, section.minutes, tokens, billing, config), pd.DataFrame(columns=DAILY_STORE_COLUMNS))
        )
    daily_store = pd.concat([f for f in store_frames if len(f)], ignore_index=True) if any(len(f) for f in store_frames) else pd.DataFrame(columns=DAILY_STORE_COLUMNS)

    combined = daily_store.copy()
    if history is not None and len(history):
        past = history.copy()
        past["usage_date"] = pd.to_datetime(past["usage_date"])
        first_current = pd.to_datetime(combined["usage_date"]).min() if len(combined) else None
        if first_current is not None:
            past = past[past["usage_date"] < first_current]
        combined = pd.concat([past[[c for c in DAILY_STORE_COLUMNS if c in past.columns]], combined], ignore_index=True)
    changes, change_blocks = _guarded("changes in GSU count or model", later_problems, lambda: change_analysis(combined, sections, config), ([], []))

    orders_table, check_table, order_flags = _guarded(
        "orders and daily cross-check", later_problems, lambda: orders_check(config, plan, fees, sections), (pd.DataFrame(), pd.DataFrame(), [])
    )
    flags.extend(order_flags)
    for problem in later_problems:
        flags.append(f"Part of the GSU analysis could not be produced: {problem}. The other parts are shown.")

    for section in sections.values():
        flags.extend(section.flags)

    main = plan.main_period
    overview_rows = []
    for section in sections.values():
        row = section.actuals.iloc[-1] if len(section.actuals) else None
        overview_rows.append(
            {
                "Model": section.model,
                "Region": section.location,
                "Average GSUs": float(row["Average GSUs"]) if row is not None else 0.0,
                "Utilisation": row["Utilisation"] if row is not None else None,
                "Break-even utilisation": row["Break-even utilisation"] if row is not None else None,
                "GSU cost": float(row["GSU cost"]) if row is not None else 0.0,
                "Pay-as-you-go value of GSU traffic": row["Pay-as-you-go value of GSU traffic"] if row is not None else None,
                "GSU saving (negative = overspend)": row["GSU saving (negative = overspend)"] if row is not None else None,
                "Term": section.term,
                "Commitment ends": section.commitment_end,
                "Days to end": (section.commitment_end - plan.report_day).days if section.commitment_end else None,
                "Token weights source": section.weight_source,
            }
        )
    overview = pd.DataFrame(overview_rows)
    if multi and len(overview):
        total = {
            "Model": "Total",
            "Region": "",
            "Average GSUs": float(overview["Average GSUs"].sum()),
            "GSU cost": float(overview["GSU cost"].sum()),
            "Pay-as-you-go value of GSU traffic": float(pd.to_numeric(overview["Pay-as-you-go value of GSU traffic"], errors="coerce").sum()),
            "GSU saving (negative = overspend)": float(pd.to_numeric(overview["GSU saving (negative = overspend)"], errors="coerce").sum()),
        }
        overview = pd.concat([overview, pd.DataFrame([total])], ignore_index=True)

    blocks: list[Block] = [
        Block(
            overview,
            title=f"GSUs by model and region, {main.label}",
            note="Models and regions are detected from Cloud Monitoring (dedicated_gsu_limit) and gsu_orders.yaml. GSU cost is each model's share of the billed fee, as on the Management View.",
            money=["GSU cost", "Pay-as-you-go value of GSU traffic", "GSU saving (negative = overspend)"],
            numbers=["Average GSUs"],
            percents=["Utilisation", "Break-even utilisation"],
            integers=["Days to end"],
            dates=["Commitment ends"],
        )
    ]
    for section in sections.values():
        blocks.extend(section.blocks)

    fee_terms = pd.DataFrame()
    if len(fees):
        by_month = fees.copy()
        by_month["usage_date"] = pd.to_datetime(by_month["usage_date"])
        by_month["month_start"] = by_month["usage_date"].dt.to_period("M").dt.to_timestamp()
        fee_terms = by_month.groupby(["month_start", "term"], as_index=False).agg(
            amount=("amount", "sum"), gsu_days=("gsu_days", lambda s: s.sum(min_count=1)), days=("usage_date", "nunique")
        )
        fee_terms["Fee per GSU per day"] = np.where(fee_terms["gsu_days"] > 0, fee_terms["amount"] / fee_terms["gsu_days"].where(fee_terms["gsu_days"] > 0, 1), np.nan)
        fee_terms["Month"] = fee_terms["month_start"].dt.strftime("%b %Y")
        fee_terms["term"] = fee_terms["term"].replace("", "Term not in SKU name")
        fee_terms = fee_terms.sort_values(["month_start", "term"]).rename(
            columns={"term": "Term (from the SKU name)", "amount": "GSU fee", "gsu_days": "GSU-days billed", "days": "Days billed"}
        )[["Month", "Term (from the SKU name)", "Days billed", "GSU-days billed", "GSU fee", "Fee per GSU per day"]]
    split_table = pd.DataFrame()
    if fee_split is not None and len(fee_split):
        split_main = fee_split.copy()
        split_main["usage_date"] = pd.to_datetime(split_main["usage_date"])
        split_main = split_main[(split_main["usage_date"] >= pd.Timestamp(main.start)) & (split_main["usage_date"] <= pd.Timestamp(main.end))]
        if len(split_main):
            split_table = (
                split_main.groupby(["usage_date", "line", "source"], as_index=False)
                .agg(share=("share", "sum"), amount=("amount", "sum"))
                .sort_values(["usage_date", "line"])
                .rename(columns={"usage_date": "Date", "line": "Line in the Management View", "source": "GSU-hours from", "share": "Share of the day's fee", "amount": "GSU fee"})
            )
            split_table["Date"] = split_table["Date"].dt.date
    order_blocks = [
        Block(
            orders_table if len(orders_table) else pd.DataFrame({"Status": ["gsu_orders.yaml not found or empty."]}),
            title="GSU orders (gsu_orders.yaml)",
            note="Maintained by hand from the Provisioned Throughput orders page. Neither billing nor Cloud Monitoring records the term or end date.",
            numbers=["GSUs"],
            integers=["Days left"],
            money=["Price per GSU per day (from the file)"],
            dates=["Start", "End"],
        ),
        Block(
            fee_terms,
            title="GSU fee by month and term",
            note="The GSU price is set per month, so the fee per GSU per day is lower in a 31-day month than in a 30-day month.",
            money=["GSU fee", "Fee per GSU per day"],
            numbers=["GSU-days billed"],
            integers=["Days billed"],
        ),
        Block(
            split_table,
            title=f"GSU fee by model and day, {main.label}",
            note=(
                "Billing has one GSU fee line for all models. Each day's fee is split by the GSU-hours of each model, from Cloud Monitoring first, then the "
                "GSU history in BigQuery, then gsu_orders.yaml. The split lines always add up to the billed fee."
            ),
            money=["GSU fee"],
            percents=["Share of the day's fee"],
            dates=["Date"],
        ),
        Block(
            check_table,
            title=f"Daily cross-check: billing, Cloud Monitoring and orders, {main.label}",
            note="Order start and end days are partial days and are not checked. Differences under half a GSU are ignored.",
            numbers=["GSUs billed (from the fee usage)", "GSUs in Cloud Monitoring", "GSUs in gsu_orders.yaml"],
            dates=["Date"],
        ),
    ]
    if change_blocks:
        order_blocks.extend(_format_change_tables(change_blocks))
    else:
        order_blocks.append(
            Block(
                pd.DataFrame({"Status": ["No change in GSU count or model in the data available to this run (this window plus the GSU history in BigQuery)."]}),
                title="Changes in GSU count or model",
            )
        )

    hourly_store = pd.DataFrame([record for s in sections.values() for record in s.hourly.to_dict("records")])
    actuals = pd.DataFrame([record for s in sections.values() for record in s.actuals.to_dict("records")])
    teams = pd.DataFrame([record for s in sections.values() for record in s.teams.to_dict("records")])
    if len(teams) and "Estimated shared cost" in teams.columns:
        teams = teams.sort_values(["Estimated shared cost", "Pay-as-you-go cost (GSU region)"], ascending=False).reset_index(drop=True)
    summary = [item for s in sections.values() for item in s.summary]
    first = next(iter(sections.values()))

    economics = Sheet("GSU Economics", blocks)
    orders_sheet = Sheet("GSU Orders and Changes", order_blocks)
    return GsuResult(
        sheet=economics,
        flags=flags,
        summary=summary,
        actuals=actuals,
        scenarios=first.scenarios,
        teams=teams,
        hourly=hourly_store,
        available=True,
        sheets=[economics, orders_sheet],
        daily=daily_store,
        models=[f"{m} ({l})" for m, l in sections],
        changes=changes,
        weights={f"{m} ({l})": s.weights for (m, l), s in sections.items()},
    )
