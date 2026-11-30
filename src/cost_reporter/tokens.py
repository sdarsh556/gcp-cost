from __future__ import annotations

from datetime import timedelta

import numpy as np
import pandas as pd

from .config import AppConfig
from .genai import CATEGORIES, CATEGORY_LABELS, parse_tier
from .model import Block, Sheet
from .periods import MONTHLY, Period, ReportPlan

NOT_SET = "(not set)"
TOTAL = "Total tokens"


def _in(frame: pd.DataFrame, period: Period) -> pd.DataFrame:
    return frame[(frame["usage_date"] >= pd.Timestamp(period.start)) & (frame["usage_date"] <= pd.Timestamp(period.end))]


def _div(a, b):
    return a / b if b else None


def token_rows(included: pd.DataFrame) -> pd.DataFrame:
    frame = included[included["is_token"]].copy()
    frame["tier"] = frame["sku"].map(parse_tier)
    return frame


def league(tokens: pd.DataFrame, by: list[str], period: Period, comparison: Period | None = None, total_row: bool = True) -> pd.DataFrame:
    current = _in(tokens, period)
    if current.empty:
        return pd.DataFrame()
    base = current.copy()
    for column in by:
        base[column] = base[column].fillna(NOT_SET).replace("", NOT_SET)
    tok = base.pivot_table(index=by, columns="token_category", values="tokens", aggfunc="sum", fill_value=0.0)
    cost = base.pivot_table(index=by, columns="token_category", values="amount", aggfunc="sum", fill_value=0.0)
    for category in CATEGORIES:
        if category not in tok.columns:
            tok[category] = 0.0
        if category not in cost.columns:
            cost[category] = 0.0
    out = pd.DataFrame(index=tok.index)
    for category in CATEGORIES:
        out[CATEGORY_LABELS[category]] = tok[category]
    out[TOTAL] = tok[list(CATEGORIES)].sum(axis=1)
    out["Token cost"] = cost[list(CATEGORIES)].sum(axis=1)
    grand_tokens = float(out[TOTAL].sum())
    grand_cost = float(out["Token cost"].sum())
    out["Share of tokens"] = out[TOTAL] / grand_tokens if grand_tokens else None
    out["Share of token cost"] = out["Token cost"] / grand_cost if grand_cost else None
    input_tokens = tok["input"] + tok["cached_input"]
    output_tokens = tok["output"] + tok["thinking"]
    out["Cost per 1M input tokens"] = np.where(input_tokens > 0, (cost["input"] + cost["cached_input"]) / input_tokens.where(input_tokens > 0, 1) * 1e6, np.nan)
    out["Cost per 1M output tokens"] = np.where(output_tokens > 0, (cost["output"] + cost["thinking"]) / output_tokens.where(output_tokens > 0, 1) * 1e6, np.nan)
    out["Cost per 1M tokens"] = np.where(out[TOTAL] > 0, out["Token cost"] / out[TOTAL].where(out[TOTAL] > 0, 1) * 1e6, np.nan)
    out["Output to input ratio"] = np.where(input_tokens > 0, output_tokens / input_tokens.where(input_tokens > 0, 1), np.nan)
    out["Cache ratio"] = np.where(input_tokens > 0, tok["cached_input"] / input_tokens.where(input_tokens > 0, 1), np.nan)
    if comparison is not None:
        previous = _in(tokens, comparison).copy()
        for column in by:
            previous[column] = previous[column].fillna(NOT_SET).replace("", NOT_SET)
        prev = previous.groupby(by)["tokens"].sum() if len(previous) else pd.Series(dtype=float)
        out[f"Total tokens {comparison.label}"] = prev.reindex(out.index).fillna(0.0)
        out["Change in tokens"] = out[TOTAL] - out[f"Total tokens {comparison.label}"]
        out["Change %"] = np.where(out[f"Total tokens {comparison.label}"] > 0, out["Change in tokens"] / out[f"Total tokens {comparison.label}"].where(out[f"Total tokens {comparison.label}"] > 0, 1), np.nan)
    out = out[out[TOTAL] > 0].sort_values(TOTAL, ascending=False)
    out = out.reset_index()
    if total_row and len(out):
        total = {c: "" for c in out.columns}
        total[by[0]] = "Total"
        for column in [CATEGORY_LABELS[c] for c in CATEGORIES] + [TOTAL, "Token cost"]:
            total[column] = float(out[column].sum())
        total["Share of tokens"] = 1.0
        total["Share of token cost"] = 1.0
        all_in = float(out["Input tokens"].sum() + out["Cached input tokens"].sum())
        all_out = float(out["Output tokens"].sum() + out["Thinking tokens"].sum())
        total["Cost per 1M tokens"] = _div(total["Token cost"], total[TOTAL]) * 1e6 if total[TOTAL] else None
        total["Cost per 1M input tokens"] = None
        total["Cost per 1M output tokens"] = None
        total["Output to input ratio"] = _div(all_out, all_in)
        total["Cache ratio"] = _div(float(out["Cached input tokens"].sum()), all_in)
        if comparison is not None:
            prev_total = float(out[f"Total tokens {comparison.label}"].sum())
            total[f"Total tokens {comparison.label}"] = prev_total
            total["Change in tokens"] = total[TOTAL] - prev_total
            total["Change %"] = _div(total["Change in tokens"], prev_total)
        out = out.astype(object)
        out.loc[len(out)] = [total.get(column) for column in out.columns]
    return out


def _formats(frame: pd.DataFrame) -> dict:
    money = [c for c in frame.columns if c in ("Token cost",) or c.startswith("Cost per 1M")]
    percents = [c for c in frame.columns if c.startswith("Share of") or c in ("Change %", "Cache ratio")]
    numbers = [c for c in frame.columns if "tokens" in c.lower() and c not in money and c not in percents] + ["Output to input ratio"]
    return {"money": money, "percents": percents, "numbers": [c for c in numbers if c in frame.columns]}


def _main_comparison(plan: ReportPlan) -> Period | None:
    comparisons = plan.comparisons_for(plan.main_period.key)
    return comparisons[0].period if comparisons else None


def period_totals(tokens: pd.DataFrame, plan: ReportPlan) -> pd.DataFrame:
    frames = []
    for period in plan.periods:
        series = _in(tokens, period).groupby("owner_label")["tokens"].sum().rename(f"Tokens {period.label}")
        frames.append(series)
        for comparison in plan.comparisons_for(period.key):
            previous = _in(tokens, comparison.period).groupby("owner_label")["tokens"].sum()
            change = (series - previous.reindex(series.index).fillna(0.0)) / previous.reindex(series.index).replace(0, np.nan)
            frames.append(previous.rename(f"Tokens {comparison.period.label}"))
            frames.append(change.rename(f"Change {period.label} vs {comparison.period.label}"))
    if not frames:
        return pd.DataFrame()
    table = pd.concat(frames, axis=1)
    table = table.loc[:, ~table.columns.duplicated()]
    numeric = [c for c in table.columns if c.startswith("Tokens ")]
    table[numeric] = table[numeric].fillna(0.0)
    table = table[(table[numeric] > 0).any(axis=1)].sort_values(f"Tokens {plan.main_period.label}", ascending=False)
    return table.reset_index().rename(columns={"index": "Owner", "owner_label": "Owner"})


def build_sheet(included: pd.DataFrame, plan: ReportPlan, config: AppConfig) -> tuple[Sheet, pd.DataFrame, list[str]]:
    tokens = token_rows(included)
    main = plan.main_period
    comparison = _main_comparison(plan)
    flags: list[str] = []
    blocks: list[Block] = []

    unrecognised = included[included["token_unrecognised"]]
    if len(unrecognised):
        table = (
            unrecognised.groupby(["service", "sku", "usage_unit", "pricing_unit"], as_index=False)
            .agg(usage=("usage_amount", "sum"), cost=("amount", "sum"))
            .rename(columns={"service": "Service", "sku": "SKU", "usage_unit": "Usage unit", "pricing_unit": "Pricing unit", "usage": "Usage", "cost": "Cost"})
        )
        flags.append(f"{len(table)} GenAI input or output SKU(s) have a unit that is not counted as tokens; see the Token Analysis sheet.")
    else:
        table = None

    if tokens.empty:
        blocks.append(Block(pd.DataFrame(), title="Token analysis"))
        if table is not None:
            blocks.append(Block(table, title="Input or output SKUs not counted as tokens", money=["Cost"], numbers=["Usage"]))
        return Sheet("Token Analysis", blocks), pd.DataFrame(), flags

    main_tokens = tokens[tokens["project_id"] == config.main_project]
    first = league(main_tokens, ["owner_label"], main, comparison).rename(columns={"owner_label": "Owner"})
    fmt = _formats(first)
    blocks.append(
        Block(
            first,
            title=f"Main project ({config.main_project}) by owner, {main.label}",
            note="Billed tokens, which are pay-as-you-go only. Tokens served by the GSUs are not in billing; see the GSU Economics sheet.",
            **fmt,
        )
    )

    everyone = league(tokens, ["owner_label"], main, comparison)
    if len(everyone):
        projects = tokens.groupby("owner_label")["project_id"].agg(lambda v: ", ".join(sorted(set(v))))
        everyone.insert(1, "Projects", everyone["owner_label"].map(projects).fillna(""))
        everyone = everyone.rename(columns={"owner_label": "Owner"})
    blocks.append(Block(everyone, title=f"All projects by owner, {main.label}", **_formats(everyone)))

    totals = period_totals(tokens, plan)
    if len(totals):
        blocks.append(
            Block(
                totals,
                title="Total tokens by owner for every period and comparison",
                numbers=[c for c in totals.columns if c.startswith("Tokens ")],
                percents=[c for c in totals.columns if c.startswith("Change ")],
            )
        )

    drill = main_tokens.copy()
    if len(drill):
        drill["Portfolio"] = drill["portfolio_label"]
        drill["Team"] = drill["lp_team"].fillna(NOT_SET)
        drill["Env"] = drill["lp_env"].fillna(NOT_SET)
        drill["Application"] = drill["lp_application"].fillna(NOT_SET)
        table_drill = league(drill, ["Portfolio", "Team", "Env", "Application"], main, comparison, total_row=False)
        blocks.append(Block(table_drill, title=f"Main project by portfolio, team, env and application, {main.label}", **_formats(table_drill)))

    trend_period = plan.month_period
    trend = _in(tokens, trend_period)
    if len(trend):
        pivot = trend.pivot_table(index="usage_date", columns="owner_label", values="tokens", aggfunc="sum", fill_value=0.0)
        pivot = pivot.reindex(pd.date_range(trend_period.start, trend_period.end, freq="D"), fill_value=0.0)
        pivot = pivot[pivot.sum(axis=0).sort_values(ascending=False).index]
        pivot["Total"] = pivot.sum(axis=1)
        table_trend = pivot.reset_index().rename(columns={"index": "Date", "usage_date": "Date"})
        table_trend.columns = [str(c) for c in table_trend.columns]
        table_trend["Date"] = pd.to_datetime(table_trend["Date"]).dt.date
        blocks.append(
            Block(
                table_trend,
                title=f"Daily tokens by owner, {trend_period.label}",
                numbers=[c for c in table_trend.columns if c != "Date"],
                dates=["Date"],
                chart={"type": "column", "category": "Date", "values": "Total", "title": "Daily tokens, total"},
            )
        )

    current = _in(tokens, main)
    if len(current):
        mix = current.groupby(["owner_label", "model", "tier"], as_index=False).agg(tokens=("tokens", "sum"), cost=("amount", "sum"))
        owner_totals = mix.groupby("owner_label")["tokens"].transform("sum")
        mix["Share of owner's tokens"] = np.where(owner_totals > 0, mix["tokens"] / owner_totals.where(owner_totals > 0, 1), np.nan)
        mix["Cost per 1M tokens"] = np.where(mix["tokens"] > 0, mix["cost"] / mix["tokens"].where(mix["tokens"] > 0, 1) * 1e6, np.nan)
        mix = mix.rename(columns={"owner_label": "Owner", "model": "Model", "tier": "Tier", "tokens": "Tokens", "cost": "Cost"})
        mix = mix.sort_values(["Owner", "Tokens"], ascending=[True, False])
        blocks.append(
            Block(mix, title=f"Model and tier mix by owner, {main.label}", money=["Cost", "Cost per 1M tokens"], numbers=["Tokens"], percents=["Share of owner's tokens"])
        )

        economics = current.groupby(["owner_label", "model", "token_category"], as_index=False).agg(tokens=("tokens", "sum"), cost=("amount", "sum"))
        reference = current.groupby(["model", "token_category"]).agg(t=("tokens", "sum"), c=("amount", "sum"))
        reference["average"] = np.where(reference["t"] > 0, reference["c"] / reference["t"].where(reference["t"] > 0, 1) * 1e6, np.nan)
        economics = economics.merge(reference["average"], left_on=["model", "token_category"], right_index=True, how="left")
        economics["Cost per 1M tokens"] = np.where(economics["tokens"] > 0, economics["cost"] / economics["tokens"].where(economics["tokens"] > 0, 1) * 1e6, np.nan)
        economics["Against account average"] = economics["Cost per 1M tokens"] / economics["average"]
        economics["Flag"] = np.where(economics["Against account average"] >= 1.25, "Pays at least 25% more than average", "")
        economics = economics[economics["tokens"] > 0].rename(
            columns={
                "owner_label": "Owner",
                "model": "Model",
                "token_category": "Token category",
                "tokens": "Tokens",
                "cost": "Cost",
                "average": "Account average per 1M tokens",
            }
        )
        economics["Token category"] = economics["Token category"].map(lambda c: CATEGORY_LABELS.get(c, c))
        economics = economics.sort_values(["Model", "Token category", "Cost per 1M tokens"], ascending=[True, True, False])
        blocks.append(
            Block(
                economics,
                title=f"Unit economics against the account average, {main.label}",
                note="Higher cost per token usually means no context caching, no batch use, or a pricier tier.",
                money=["Cost", "Cost per 1M tokens", "Account average per 1M tokens"],
                numbers=["Tokens", "Against account average"],
            )
        )
        flagged = economics[economics["Flag"] != ""]
        if len(flagged):
            names = ", ".join(sorted(set(flagged["Owner"]))[:8])
            flags.append(f"Owners paying at least 25% above the account average per token for the same model: {names}.")

    for item in plan.comparisons:
        target = plan.period(item.target_key)
        cur = _in(tokens, target).groupby("owner_label")["tokens"].sum()
        prev = _in(tokens, item.period).groupby("owner_label")["tokens"].sum()
        frame = pd.concat([cur.rename(target.label), prev.rename(item.period.label)], axis=1).fillna(0.0)
        if frame.empty:
            continue
        frame["Change"] = frame[target.label] - frame[item.period.label]
        frame["Change %"] = np.where(frame[item.period.label] > 0, frame["Change"] / frame[item.period.label].where(frame[item.period.label] > 0, 1), np.nan)
        frame = frame[frame["Change"].abs() > 0]
        frame = frame.reindex(frame["Change"].abs().sort_values(ascending=False).index).head(config.thresholds.top_n)
        frame = frame.reset_index().rename(columns={"index": "Owner", "owner_label": "Owner"})
        blocks.append(
            Block(
                frame,
                title=f"Token movers: {target.label} vs {item.period.label} ({item.description})",
                numbers=[target.label, item.period.label, "Change"],
                percents=["Change %"],
            )
        )

    if plan.report_type != MONTHLY:
        day = plan.report_day
        today = Period("today", f"{day:%d %b %Y}", day, day)
        baseline = Period("baseline", "previous 7 days", day - timedelta(days=7), day - timedelta(days=1))
        cur = _in(tokens, today).groupby("owner_label")["tokens"].sum()
        base = _in(tokens, baseline).groupby("owner_label")["tokens"].sum() / 7.0
        frame = pd.concat([cur.rename("Report day"), base.rename("Average of previous 7 days")], axis=1).fillna(0.0)
        frame["Difference"] = frame["Report day"] - frame["Average of previous 7 days"]
        spikes = frame[
            (frame["Difference"] >= config.thresholds.token_spike_min_tokens)
            & (frame["Report day"] >= config.thresholds.anomaly_ratio * frame["Average of previous 7 days"])
        ]
        spikes = spikes.sort_values("Difference", ascending=False).reset_index().rename(columns={"index": "Owner", "owner_label": "Owner"})
        blocks.append(
            Block(
                spikes,
                title=f"Token spikes on {day:%d %b %Y}",
                note=f"Owners at least {config.thresholds.anomaly_ratio:g} times their 7-day average and at least {config.thresholds.token_spike_min_tokens:,.0f} tokens above it.",
                numbers=["Report day", "Average of previous 7 days", "Difference"],
            )
        )
        if len(spikes):
            flags.append("Token spikes on the report day: " + ", ".join(spikes["Owner"].astype(str).head(8)) + ".")

    storage = included[included["is_cache_storage"]]
    if len(storage):
        cache = period_storage(storage, plan)
        blocks.append(Block(cache, title="Context caching storage cost by owner", money=[c for c in cache.columns if c != "Owner"]))

    if table is not None:
        blocks.append(Block(table, title="Input or output SKUs not counted as tokens", note="Add the unit to genai.token_units in report.yaml if these are token SKUs.", money=["Cost"], numbers=["Usage"]))

    email = email_table(tokens, plan)
    return Sheet("Token Analysis", blocks), email, flags


def period_storage(storage: pd.DataFrame, plan: ReportPlan) -> pd.DataFrame:
    frames = [_in(storage, p).groupby("owner_label")["amount"].sum().rename(p.label) for p in plan.periods]
    table = pd.concat(frames, axis=1).fillna(0.0)
    table = table[(table.abs() > 0.005).any(axis=1)].sort_values(plan.main_period.label, ascending=False)
    return table.reset_index().rename(columns={"index": "Owner", "owner_label": "Owner"})


def email_table(tokens: pd.DataFrame, plan: ReportPlan) -> pd.DataFrame:
    main = plan.main_period
    comparison = _main_comparison(plan)
    data = {}
    for period in plan.periods:
        data[f"Tokens (M) {period.label}"] = _in(tokens, period).groupby("owner_label")["tokens"].sum() / 1e6
    table = pd.DataFrame(data).fillna(0.0)
    if table.empty:
        return table
    if comparison is not None:
        previous = _in(tokens, comparison).groupby("owner_label")["tokens"].sum() / 1e6
        prev = previous.reindex(table.index).fillna(0.0)
        current = table[f"Tokens (M) {main.label}"]
        table[f"Change vs {comparison.label}"] = np.where(prev > 0, (current - prev) / prev.where(prev > 0, 1), np.nan)
    current_rows = _in(tokens, main)
    cost = current_rows.groupby("owner_label")["amount"].sum()
    count = current_rows.groupby("owner_label")["tokens"].sum()
    table["Cost per 1M tokens"] = (cost / count.replace(0, np.nan) * 1e6).reindex(table.index)
    table = table[(table[[c for c in table.columns if c.startswith("Tokens (M)")]] > 0).any(axis=1)]
    table = table.sort_values(f"Tokens (M) {main.label}", ascending=False)
    return table.reset_index().rename(columns={"index": "Owner", "owner_label": "Owner"})
