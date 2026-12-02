from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from .attribute import BUCKET_CENTRAL
from .config import AppConfig
from .genai import classify_token_type, is_cache_storage, token_category
from .model import Block, Sheet
from .normalize import LabelNormalizer
from .periods import Period, ReportPlan
from .text import format_inr

FULL_UTILISATION = 0.98
NOT_SET = "(not set)"
NO_PORTFOLIO = "No Portfolio"

CLASS_OUTSIDE = "Outside GSU region"
CLASS_LOW = "Low volume"
CLASS_SHARED_ONLY = "Shared only: bypasses the GSUs"
CLASS_MIXED = "Shared and spillover"
CLASS_SPILLOVER = "Consistent with spillover: uses the GSUs"
CLASS_UNDETERMINED = "Shared confirmed, split unknown"


@dataclass
class GsuMonitoring:
    minutes: pd.DataFrame
    limits: pd.DataFrame
    tokens: pd.DataFrame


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


def prepare_minutes(monitoring: GsuMonitoring, config: AppConfig, start: datetime, end: datetime) -> tuple[pd.DataFrame, float]:
    gsu = config.gsu
    index = pd.date_range(pd.Timestamp(start), pd.Timestamp(end), freq="min", inclusive="left")
    minutes = monitoring.minutes.copy() if monitoring.minutes is not None else pd.DataFrame(columns=["minute", "dedicated", "spillover", "shared"])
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

    limits = monitoring.limits.copy() if monitoring.limits is not None else pd.DataFrame(columns=["hour", "token_limit", "gsu_limit"])
    hours_expected = max(1, int((end - start).total_seconds() // 3600))
    if len(limits):
        limits["hour"] = pd.to_datetime(limits["hour"], utc=True).dt.floor("h")
        limits = limits.groupby("hour")[["token_limit", "gsu_limit"]].max()
        coverage = min(1.0, len(limits.index.intersection(frame["hour"].unique())) / hours_expected)
        frame = frame.merge(limits, left_on="hour", right_index=True, how="left")
        frame[["token_limit", "gsu_limit"]] = frame[["token_limit", "gsu_limit"]].ffill().bfill()
    else:
        coverage = 0.0
        frame["token_limit"] = np.nan
        frame["gsu_limit"] = np.nan
    frame["gsu_limit"] = frame["gsu_limit"].fillna(gsu.fallback_gsus)
    frame["token_limit"] = frame["token_limit"].fillna(frame["gsu_limit"] * gsu.fallback_tokens_per_second_per_gsu)
    frame["capacity"] = frame["token_limit"] * 60.0
    per_gsu = np.where(frame["gsu_limit"] > 0, frame["token_limit"] / frame["gsu_limit"].where(frame["gsu_limit"] > 0, 1), gsu.fallback_tokens_per_second_per_gsu)
    frame["per_gsu_capacity"] = per_gsu * 60.0
    frame["idle"] = (frame["capacity"] - frame["dedicated"]).clip(lower=0.0)
    frame["avoidable_shared"] = np.minimum(frame["shared"], frame["idle"])
    frame["usage_date"] = _local_date(frame["hour"], config.timezone)
    frame["local_hour"] = frame["minute"].dt.tz_convert(config.schedule_timezone).dt.hour
    return frame, coverage


def prepare_billing(raw: pd.DataFrame, config: AppConfig) -> pd.DataFrame:
    columns = ["usage_hour", "region", "sku_id", "sku", "usage_unit", "pricing_unit", "labels_json", "usage_amount", "cost", "cost_eff_default", "cost_at_list"]
    if raw is None or raw.empty:
        return pd.DataFrame(columns=columns + ["usage_date", "tokens", "units_raw", "token_category", "in_region", "portfolio", "team", "amount"])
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
    exclude = config.gsu.billing_sku_exclude_regex
    if exclude:
        df = df[~df["sku"].str.contains(re.compile(exclude), na=False)]
    units = set(config.token_units)
    token_type = df["sku"].map(lambda s: classify_token_type(s) or "")
    unit_ok = df["usage_unit"].str.lower().isin(units) | df["pricing_unit"].str.lower().isin(units)
    storage = df["sku"].map(is_cache_storage)
    df = df[(token_type != "") & unit_ok & ~storage].copy()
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


def gsu_cost_series(included: pd.DataFrame) -> pd.DataFrame:
    rows = included[(included["bucket"] == BUCKET_CENTRAL) & (included["rule_id"] == "gsu")]
    return rows.groupby("usage_date", as_index=False)["amount"].sum()


def _gsu_cost(cost_daily: pd.DataFrame, period: Period, minutes: pd.DataFrame, config: AppConfig) -> float:
    override = config.gsu.gsu_cost_per_gsu_day
    subset = _in(minutes, period)
    if override:
        return float(override) * float(subset["gsu_limit"].sum()) / 1440.0
    if cost_daily is None or cost_daily.empty:
        return 0.0
    return float(_in(cost_daily, period)["amount"].sum())


def _ratio(numerator: float, denominator: float) -> float | None:
    return numerator / denominator if abs(denominator) > 1e-12 else None


def _actuals_row(period: Period, minutes: pd.DataFrame, billing: pd.DataFrame, gsu_cost: float) -> dict:
    m = _in(minutes, period)
    capacity = float(m["capacity"].sum())
    dedicated = float(m["dedicated"].sum())
    spillover = float(m["spillover"].sum())
    shared = float(m["shared"].sum())
    payg_units = spillover + shared
    region = _in(billing, period)
    region = region[region["in_region"]] if len(region) else region
    payg_cost = float(region["amount"].sum()) if len(region) else 0.0
    price = _ratio(payg_cost, payg_units)
    value = dedicated * price if price is not None else None
    minutes_count = len(m)
    full = int((m["dedicated"] >= FULL_UTILISATION * m["capacity"]).sum()) if minutes_count else 0
    break_even = _ratio(gsu_cost, capacity)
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
        "GSU saving (negative = overspend)": (value - gsu_cost) if value is not None else None,
        "Spillover cost (estimate)": spillover * price if price is not None else None,
        "Shared cost (estimate)": shared * price if price is not None else None,
        "Shared sent while GSUs had spare capacity (units)": float(m["avoidable_shared"].sum()),
        "Avoidable shared cost (estimate)": float(m["avoidable_shared"].sum()) * price if price is not None else None,
        "Blended cost per 1M units": _ratio(gsu_cost + payg_cost, dedicated + payg_units) * 1_000_000 if (dedicated + payg_units) else None,
    }


def _scenarios(m: pd.DataFrame, price: float, gsu_cost: float, max_gsus: int) -> tuple[pd.DataFrame, pd.DataFrame, dict]:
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
        rows.append(
            {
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
        )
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
    full = work.assign(full=work["dedicated"] >= FULL_UTILISATION * work["capacity"]).groupby("local_hour")["full"].mean()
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


def _daily(minutes: pd.DataFrame, billing: pd.DataFrame, cost_daily: pd.DataFrame, period: Period, config: AppConfig) -> pd.DataFrame:
    m = _in(minutes, period)
    if m.empty:
        return pd.DataFrame()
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
                "Served by GSU (units)": row["Served by GSU (units)"],
                "Spillover (units)": row["Spillover (units)"],
                "Shared (units)": row["Shared (units)"],
                "GSU cost": row["GSU cost"],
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


def _token_traffic(monitoring: GsuMonitoring, period: Period, config: AppConfig) -> pd.DataFrame:
    tokens = monitoring.tokens
    if tokens is None or tokens.empty:
        return pd.DataFrame()
    frame = tokens.copy()
    frame["hour"] = pd.to_datetime(frame["hour"], utc=True)
    frame["usage_date"] = _local_date(frame["hour"], config.timezone)
    frame = _in(frame, period)
    if frame.empty:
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


def _empty_result(reason: str) -> GsuResult:
    sheet = Sheet("GSU Economics", [Block(pd.DataFrame({"Status": [reason]}), title="GSU economics not available")])
    return GsuResult(sheet=sheet, flags=[f"GSU economics not produced: {reason}"], available=False)


def analyse(inputs: GsuInputs | None, included: pd.DataFrame, plan: ReportPlan, config: AppConfig) -> GsuResult:
    gsu = config.gsu
    if not gsu.enabled:
        return _empty_result("disabled in report.yaml (gsu.enabled).")
    if inputs is None or inputs.monitoring is None:
        reason = inputs.monitoring_error if inputs and inputs.monitoring_error else "no Cloud Monitoring data was collected."
        return _empty_result(f"Cloud Monitoring data unavailable ({reason})")

    start = min(p.start for p in plan.periods)
    window_start, window_end = hour_window(config.timezone, start, plan.report_day)
    minutes, coverage = prepare_minutes(inputs.monitoring, config, window_start, window_end)
    billing = prepare_billing(inputs.hourly_billing, config)
    cost_daily = gsu_cost_series(included)

    flags: list[str] = []
    if inputs.billing_error:
        flags.append(f"Hourly billing query for GSU analysis failed: {inputs.billing_error}")
    if coverage < 0.95:
        flags.append(f"Cloud Monitoring covered only {coverage:.0%} of the hours in the GSU analysis window; GSU figures are partial.")

    actual_rows = [_actuals_row(p, minutes, billing, _gsu_cost(cost_daily, p, minutes, config)) for p in plan.periods]
    actuals = pd.DataFrame(actual_rows)

    main = plan.main_period
    main_row = actual_rows[-1]
    price = (main_row["Pay-as-you-go price per 1M units"] or 0.0) / 1_000_000
    m_main = _in(minutes, main)
    gsu_cost_main = main_row["GSU cost"]
    scenarios, marginal, meta = (pd.DataFrame(), pd.DataFrame(), {})
    if price > 0 and len(m_main):
        scenarios, marginal, meta = _scenarios(m_main, price, gsu_cost_main, gsu.scenario_max_gsus)
    else:
        flags.append("No pay-as-you-go price could be derived for the GSU model in this period, so GSU scenarios were skipped.")

    profile = _hour_profile(m_main)
    daily = _daily(minutes, billing, cost_daily, main, config)
    teams, outside, info = attribute_shared(minutes, billing, main, config)
    traffic = _token_traffic(inputs.monitoring, main, config)

    calibration_rows = [
        ("Throughput units", "Burndown-adjusted tokens, as Google measures usage against the GSU limit (consumed_token_throughput)."),
        ("Token weights used for billed tokens", ", ".join(f"{k} {v:g}" for k, v in gsu.token_weights.items())),
        (
            "Calibration factor (Monitoring pay-as-you-go units / weighted billed tokens)",
            f"{info['calibration']:.3f}" if info.get("calibration") else "Not available",
        ),
        ("Monitoring coverage of the window", f"{coverage:.0%}"),
        ("Hours analysed / hours with spare GSU capacity (no spillover)", f"{info['hours']} / {info['headroom_hours']}"),
    ]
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
    if gsu.commitment_end:
        calibration_rows.append(("Current commitment ends", f"{gsu.commitment_end:%d %b %Y}"))
    calibration_rows += [
        ("Granularity", "Scenarios use per-minute demand. GSU capacity applies per second, so real spillover is slightly higher than simulated; the calibration row above shows the gap."),
        ("Shared traffic", "Requests sent as shared never use the GSUs, even when they are idle. Spillover only happens when the GSUs are full."),
        ("Team attribution", "Monitoring has no team labels. Confirmed shared traffic is a lower bound from hours where a team's pay-as-you-go traffic exceeded total spillover. The estimate applies each team's share of shared traffic in idle-capacity hours to busy hours. Exact per-request attribution needs Vertex AI request-response logging."),
        ("Reliability", "Pay-as-you-go traffic has no reserved capacity and can be throttled at peak. Fewer GSUs lowers cost but raises that risk."),
    ]
    if info.get("calibration") and not 0.75 <= info["calibration"] <= 1.33:
        flags.append(
            f"GSU calibration factor is {info['calibration']:.2f}; billed tokens and Monitoring units disagree by more than 25%. Check gsu.token_weights in report.yaml."
        )

    summary: list[tuple[str, str]] = []
    util = main_row["Utilisation"]
    break_even = main_row["Break-even utilisation"]
    saving = main_row["GSU saving (negative = overspend)"]
    summary.append(("GSUs (average)", f"{main_row['Average GSUs']:.1f}"))
    summary.append(("Utilisation", f"{util:.1%}" if util is not None else "n/a"))
    summary.append(("Break-even utilisation", f"{break_even:.1%}" if break_even is not None else "n/a"))
    summary.append(("GSU cost", format_inr(main_row["GSU cost"])))
    if main_row["Pay-as-you-go value of GSU traffic"] is not None:
        summary.append(("Same traffic at pay-as-you-go prices", format_inr(main_row["Pay-as-you-go value of GSU traffic"])))
    if saving is not None:
        summary.append(("GSU saving" if saving >= 0 else "GSU overspend", format_inr(abs(saving))))
    if main_row["Spillover cost (estimate)"] is not None:
        summary.append(("Spillover cost (estimate)", format_inr(main_row["Spillover cost (estimate)"])))
    if main_row["Shared cost (estimate)"] is not None:
        summary.append(("Shared traffic cost (estimate)", format_inr(main_row["Shared cost (estimate)"])))
    if main_row["Avoidable shared cost (estimate)"] is not None:
        summary.append(("Shared sent while GSUs had spare capacity", format_inr(main_row["Avoidable shared cost (estimate)"])))
    if meta:
        summary.append(("Cost-optimal GSU count", f"{meta['best']} (saves {format_inr(meta['saving_best'])} vs {meta['current']} in this period)"))
        summary.append(("Cost-optimal if shared traffic used the GSUs", f"{meta['best_all']} (saves {format_inr(meta['saving_best_all'])})"))
    if gsu.commitment_end:
        summary.append(("Commitment ends", f"{gsu.commitment_end:%d %b %Y}"))

    if saving is not None and saving < 0:
        flags.append(
            f"GSUs cost {format_inr(-saving)} more than the same traffic at pay-as-you-go prices in {main.label} "
            f"(utilisation {util:.0%}, break-even {break_even:.0%})."
        )
    if main_row["Avoidable shared cost (estimate)"]:
        flags.append(
            f"{format_inr(main_row['Avoidable shared cost (estimate)'])} of shared traffic in {main.label} was sent while the GSUs had spare capacity."
        )
    if meta and meta["best"] != meta["current"]:
        flags.append(f"Cost-optimal GSU count for {main.label} is {meta['best']} (currently {meta['current']}), saving {format_inr(meta['saving_best'])}.")
    if len(teams):
        shared_only = teams[teams["Classification"] == CLASS_SHARED_ONLY]
        if len(shared_only):
            names = ", ".join(f"{p} / {t}" for p, t in zip(shared_only["Portfolio"].head(8), shared_only["Team"].head(8)))
            flags.append(f"Teams sending only shared traffic (bypassing the GSUs): {names}.")
        outside_teams = teams[teams["Classification"] == CLASS_OUTSIDE]
        if len(outside_teams):
            names = ", ".join(f"{p} / {t}" for p, t in zip(outside_teams["Portfolio"].head(8), outside_teams["Team"].head(8)))
            flags.append(f"Teams calling {gsu.model_id} outside {gsu.location}, where the GSUs cannot serve them: {names}.")

    unit_cols = [c for c in actuals.columns if "(units)" in c]
    money_cols = [
        "GSU cost",
        "Pay-as-you-go cost (billed)",
        "Pay-as-you-go price per 1M units",
        "GSU cost per 1M units of capacity",
        "Pay-as-you-go value of GSU traffic",
        "GSU saving (negative = overspend)",
        "Spillover cost (estimate)",
        "Shared cost (estimate)",
        "Avoidable shared cost (estimate)",
        "Blended cost per 1M units",
    ]
    pct_cols = ["Utilisation", "Share of minutes at full capacity", "Break-even utilisation"]
    blocks = [
        Block(
            pd.DataFrame(summary, columns=["Item", main.label]),
            title=f"GSU verdict, {main.label} ({gsu.model_id}, {gsu.location})",
            note="Positive saving means the GSUs cost less than the same traffic would at pay-as-you-go prices.",
        ),
        Block(actuals, title="Actuals by period", money=money_cols, numbers=unit_cols + ["Average GSUs"], integers=["Minutes at full capacity"], percents=pct_cols),
    ]
    if len(scenarios):
        blocks.append(
            Block(
                scenarios,
                title=f"Scenarios: total cost for 0 to {int(scenarios['GSUs'].max())} GSUs, {main.label}",
                note="Each row replays the period minute by minute with that many GSUs. Shared traffic stays pay-as-you-go unless stated.",
                money=["GSU cost", "Pay-as-you-go cost (spillover + shared)", "Total cost", "If shared traffic used the GSUs: total cost", "Difference from current"],
                numbers=["Served by GSU (units)", "Spillover (units)"],
                percents=["Utilisation"],
                integers=["GSUs"],
            )
        )
        blocks.append(
            Block(
                marginal,
                title="Value of each GSU",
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
            title=f"Hour-of-day profile (IST), average per day, {main.label}",
            numbers=[c for c in profile.columns if "(units)" in c],
            percents=["Average utilisation", "Peak minute utilisation", "Share of minutes at full capacity"],
        )
    )
    blocks.append(
        Block(
            daily,
            title="Daily GSU economics",
            money=[c for c in daily.columns if "cost" in c.lower() or "value" in c.lower() or "saving" in c.lower()],
            numbers=[c for c in daily.columns if "(units)" in c] + ["GSUs"],
            percents=["Utilisation"],
            dates=["Date"],
        )
    )
    team_money = [c for c in teams.columns if "cost" in c.lower()]
    team_tokens = [c for c in teams.columns if "tokens" in c.lower()]
    blocks.append(
        Block(
            teams,
            title=f"Shared traffic by portfolio and team, {main.label}",
            note=(
                f"Only {gsu.model_id} pay-as-you-go traffic in {config.gsu.project}. Confirmed shared is certain; estimated shared uses the team's share of "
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
                title="Shared traffic by portfolio",
                money=[c for c in portfolios.columns if "cost" in c.lower()],
                numbers=[c for c in portfolios.columns if "tokens" in c.lower()],
            )
        )
    blocks.append(Block(outside, title=f"{gsu.model_id} traffic outside {gsu.location} (never served by the GSUs)", money=["Cost"], numbers=["Tokens"]))
    blocks.append(
        Block(
            traffic,
            title=f"Tokens by traffic type from Cloud Monitoring, {main.label}",
            note="Served by GSU tokens never appear in the billing export. Monitoring cannot attribute them to portfolios.",
            numbers=[c for c in traffic.columns if c != "Token type"],
        )
    )
    blocks.append(Block(pd.DataFrame(calibration_rows, columns=["Item", "Detail"]), title="Method, calibration and notes"))

    hourly_store = pd.DataFrame()
    if len(m_main):
        hourly_store = (
            _in(minutes, Period("store", "store", plan.report_day, plan.report_day) if plan.report_type != "monthly" else main)
            .groupby("hour", as_index=False)
            .agg(
                gsu_limit=("gsu_limit", "max"),
                capacity=("capacity", "sum"),
                dedicated=("dedicated", "sum"),
                spillover=("spillover", "sum"),
                shared=("shared", "sum"),
            )
        )

    return GsuResult(
        sheet=Sheet("GSU Economics", blocks),
        flags=flags,
        summary=summary,
        actuals=actuals,
        scenarios=scenarios,
        teams=teams,
        hourly=hourly_store,
        available=True,
    )
