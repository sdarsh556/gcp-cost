from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pandas as pd

from .attribute import (
    BUCKET_CENTRAL,
    BUCKET_EXCLUDED,
    BUCKET_ORDER,
    BUCKET_PORTFOLIO,
    BUCKET_UNLABELLED,
    BUCKET_UNMAPPED,
    NO_PORTFOLIO,
    UNLABELLED_NAME,
    UNMAPPED_NAME,
    decide,
)
from . import anomalies, changes, export_fields, gsu, gsu_split, new_labels, tokens
from .config import AppConfig
from .genai import classify_token_type, is_cache_storage, parse_model, token_category
from .history import HistoryData
from .model import Block, Sheet
from .normalize import INDEPENDENT, suggest_key_alias, suggest_portfolio_aliases
from .periods import MONTHLY, WEEKLY, Period, ReportPlan, month_end
from .text import format_inr

log = logging.getLogger(__name__)

ZERO = 0.005
NOT_SET = "(not set)"

REPORT_TYPE_NAMES = {"daily": "Daily", "weekly": "Weekly", "monthly": "Monthly"}


@dataclass
class MVRow:
    section: str
    group: str
    line: str
    kind: str
    values: dict[str, float]


@dataclass
class Extras:
    unlabelled_resources: pd.DataFrame | None = None
    unlabelled_error: str | None = None
    pacific_daily: pd.DataFrame | None = None
    pacific_error: str | None = None
    completeness: dict | None = None
    config_warnings: list[str] = field(default_factory=list)
    gsu: "gsu.GsuInputs | None" = None
    export_fields: pd.DataFrame | None = None
    export_fields_error: str | None = None


@dataclass
class Report:
    plan: ReportPlan
    config: AppConfig
    management: list[MVRow]
    summary: Sheet
    sheets: list[Sheet]
    flags: list[str]
    headline: pd.DataFrame
    completeness: dict
    provisional: bool
    generated_at: datetime
    daily_totals: pd.DataFrame
    grand_totals: dict[str, float]
    subject: str
    file_stem: str
    extra: dict = field(default_factory=dict)


def _mask(df: pd.DataFrame, period: Period) -> pd.Series:
    return (df["usage_date"] >= pd.Timestamp(period.start)) & (df["usage_date"] <= pd.Timestamp(period.end))


def _sum(df: pd.DataFrame, period: Period, column: str = "amount") -> float:
    if df.empty:
        return 0.0
    return float(df.loc[_mask(df, period), column].sum())


def _nonzero(values: dict[str, float]) -> bool:
    return any(abs(v) >= ZERO for v in values.values())


def period_table(
    df: pd.DataFrame,
    by: list[str] | str,
    periods: list[Period],
    column: str = "amount",
    prefix: str = "",
    sort_by: str | None = None,
    drop_zero: bool = True,
) -> pd.DataFrame:
    by = [by] if isinstance(by, str) else list(by)
    labels = [f"{prefix}{p.label}" for p in periods]
    if df.empty:
        return pd.DataFrame(columns=by + labels)
    base = df[by + [column, "usage_date"]].copy()
    for col in by:
        if base[col].dtype == object or str(base[col].dtype).startswith("string"):
            base[col] = base[col].fillna(NOT_SET).replace("", NOT_SET)
    result = None
    for period, label in zip(periods, labels):
        grouped = (
            base.loc[_mask(base, period), by + [column]]
            .groupby(by, dropna=False, as_index=False)[column]
            .sum()
            .rename(columns={column: label})
        )
        result = grouped if result is None else result.merge(grouped, on=by, how="outer")
    result[labels] = result[labels].fillna(0.0).astype(float)
    if drop_zero and len(result):
        result = result[(result[labels].abs() >= ZERO).any(axis=1)]
    sort_column = sort_by or labels[-1]
    return result.sort_values(sort_column, ascending=False, kind="mergesort").reset_index(drop=True)


def _add_total_row(df: pd.DataFrame, label_column: str, value_columns: list[str], label: str = "Total") -> pd.DataFrame:
    if df.empty:
        return df
    total = {c: "" for c in df.columns}
    total[label_column] = label
    for column in value_columns:
        total[column] = float(df[column].sum())
    return pd.concat([df, pd.DataFrame([total])], ignore_index=True)


def enrich(facts: pd.DataFrame, config: AppConfig) -> pd.DataFrame:
    df = facts.copy()
    df["portfolio_label"] = df["lp_portfolio"].map(lambda v: config.owner_display(v) if isinstance(v, str) and v else NO_PORTFOLIO)
    skus = pd.Series(df["sku"].unique())
    model_map = {s: (parse_model(s) or "Other") for s in skus}
    token_map = {s: (classify_token_type(s) or "") for s in skus}
    df["model"] = df["sku"].map(model_map)
    df["token_type"] = df["sku"].map(token_map)
    df["token_category"] = df["token_type"].map(token_category)
    if "pricing_unit" not in df.columns:
        df["pricing_unit"] = ""
    is_genai = df["service"].str.lower().isin(config.genai_services)
    storage = df["sku"].map(is_cache_storage).astype(bool)
    units = set(config.token_units)
    unit_ok = df["usage_unit"].str.lower().isin(units) | df["pricing_unit"].fillna("").str.lower().isin(units)
    looks_like_tokens = is_genai & (df["token_type"] != "") & ~storage
    is_token = looks_like_tokens & unit_ok
    df["is_genai"] = is_genai
    df["is_token"] = is_token
    df["is_cache_storage"] = is_genai & storage
    df["token_unrecognised"] = looks_like_tokens & ~unit_ok & ~df["usage_unit"].str.lower().isin(["seconds", "byte-seconds"])
    df["tokens"] = df["usage_amount"].where(is_token, 0.0)
    return df


def build_management(included: pd.DataFrame, plan: ReportPlan, config: AppConfig) -> list[MVRow]:
    periods = list(plan.periods)
    previous = changes.change_pair(plan)[1]
    if all(p.label != previous.label for p in periods):
        periods.append(previous)
    main = plan.main_period.label

    def values(frame: pd.DataFrame) -> dict[str, float]:
        return {p.label: _sum(frame, p) for p in periods}

    rows: list[MVRow] = []
    central = included[included["bucket"] == BUCKET_CENTRAL]
    order = {rule.id: index for index, rule in enumerate(config.central_rules)}
    central_lines = []
    for (rule_id, line), frame in central.groupby(["rule_id", "line_item"], sort=False):
        vals = values(frame)
        if _nonzero(vals):
            services = ", ".join(sorted(frame["service"].unique()))
            central_lines.append((order.get(rule_id, 999), -vals[main], line, services, vals))
    for _, _, line, services, vals in sorted(central_lines, key=lambda item: (item[0], item[1], item[2])):
        rows.append(MVRow("central", line, services, "line", vals))

    portfolios = included[included["bucket"] == BUCKET_PORTFOLIO]
    groups = []
    for owner, frame in portfolios.groupby("owner", sort=False):
        total = values(frame)
        lines = []
        for line, line_frame in frame.groupby("line_item", sort=False):
            vals = values(line_frame)
            if _nonzero(vals):
                lines.append((-vals[main], line, vals))
        lines.sort(key=lambda item: (item[0], item[1]))
        if lines or _nonzero(total):
            groups.append((-total[main], owner, lines, total))
    for _, owner, lines, total in sorted(groups, key=lambda item: (item[0], item[1])):
        for _, line, vals in lines:
            rows.append(MVRow("portfolio", owner, line, "line", vals))
        rows.append(MVRow("portfolio", owner, "Total", "total", total))

    for bucket, section, name in ((BUCKET_UNLABELLED, "unlabelled", UNLABELLED_NAME), (BUCKET_UNMAPPED, "unmapped", UNMAPPED_NAME)):
        frame = included[included["bucket"] == bucket]
        lines = []
        for line, line_frame in frame.groupby("line_item", sort=False):
            vals = values(line_frame)
            if _nonzero(vals):
                lines.append((-vals[main], line, vals))
        lines.sort(key=lambda item: (item[0], item[1]))
        for _, line, vals in lines:
            rows.append(MVRow(section, name, line, "line", vals))
        if len(lines) > 1:
            rows.append(MVRow(section, name, "Total", "total", values(frame)))

    rows.append(MVRow("grand", "Grand Total", "", "grand", values(included)))
    return rows


def management_frame(rows: list[MVRow], plan: ReportPlan, summary: bool = False) -> pd.DataFrame:
    return changes.management_frame(rows, plan, summary)


def _headline(included: pd.DataFrame, plan: ReportPlan) -> pd.DataFrame:
    records = []
    for period in plan.periods:
        amount = _sum(included, period)
        comparisons = plan.comparisons_for(period.key)
        if not comparisons:
            records.append({"Period": period.label, "Amount": amount, "Compared with": "", "Comparison amount": None, "Change": None, "Change %": None})
        for comparison in comparisons:
            previous = _sum(included, comparison.period)
            change = amount - previous
            records.append(
                {
                    "Period": period.label,
                    "Amount": amount,
                    "Compared with": f"{comparison.period.label} ({comparison.description})",
                    "Comparison amount": previous,
                    "Change": change,
                    "Change %": (change / previous) if abs(previous) >= ZERO else None,
                }
            )
    return pd.DataFrame(records)


def _completeness_text(completeness: dict, config: AppConfig) -> tuple[str, str]:
    if not completeness:
        return "Not checked", ""
    cutoff = completeness.get("max_export_time")
    cutoff_text = ""
    if cutoff is not None and not pd.isna(cutoff):
        stamp = pd.Timestamp(cutoff)
        if stamp.tzinfo is None:
            stamp = stamp.tz_localize("UTC")
        cutoff_text = stamp.tz_convert(config.schedule_timezone).strftime("%d %b %Y %H:%M") + f" ({config.schedule_timezone})"
    return completeness.get("status", "Not checked"), cutoff_text


def build_summary(
    included: pd.DataFrame,
    plan: ReportPlan,
    config: AppConfig,
    headline: pd.DataFrame,
    completeness: dict,
    flags: list[str],
    generated_at: datetime,
) -> Sheet:
    status, cutoff_text = _completeness_text(completeness, config)
    details = [
        ("Report type", REPORT_TYPE_NAMES.get(plan.report_type, plan.report_type)),
        ("Run date", f"{plan.run_date:%d %b %Y}"),
        ("Report day (T-2)", f"{plan.report_day:%d %b %Y}"),
        ("Periods", plan.describe()),
        ("Day boundary", f"{config.time_basis}: {config.timezone}, 00:00 to 23:59"),
        ("Cost measure", f"{config.cost_measure}: usage cost before credits; tax, adjustments and rounding rows excluded"),
        ("Data cut-off (latest export time)", cutoff_text or "Unknown"),
        ("Completeness", f"{status}. {completeness.get('detail', '')}".strip() if completeness else status),
        ("Billing export table", config.billing_table),
        ("Label-driven project", config.main_project),
        ("Configuration version", config.fingerprint),
        ("Generated at", generated_at.astimezone(ZoneInfo(config.schedule_timezone)).strftime("%d %b %Y %H:%M") + f" ({config.schedule_timezone})"),
    ]
    blocks = [Block(pd.DataFrame(details, columns=["Item", "Value"]), title="Report details")]
    blocks.append(Block(headline, title="Headline", money=["Amount", "Comparison amount", "Change"], percents=["Change %"]))

    main = plan.main_period
    total = _sum(included, main)
    composition = []
    for bucket, name in ((BUCKET_CENTRAL, "Central lines"), (BUCKET_PORTFOLIO, "Portfolios"), (BUCKET_UNLABELLED, "Unlabelled"), (BUCKET_UNMAPPED, "Unmapped projects")):
        amount = _sum(included[included["bucket"] == bucket], main)
        composition.append({"Category": name, main.label: amount, "Share": (amount / total) if abs(total) >= ZERO else None})
    composition.append({"Category": "Grand Total", main.label: total, "Share": 1.0 if abs(total) >= ZERO else None})
    blocks.append(Block(pd.DataFrame(composition), title=f"Composition, {main.label}", money=[main.label], percents=["Share"]))

    if plan.report_type != MONTHLY:
        last7_start = plan.report_day - timedelta(days=6)
        last7 = Period("last7", "last 7 days", last7_start, plan.report_day)
        average = _sum(included, last7) / 7.0
        remaining = (month_end(plan.report_day) - plan.report_day).days
        mtd = _sum(included, plan.main_period)
        projection = pd.DataFrame(
            [
                {"Item": "Month-to-date", "Amount": mtd},
                {"Item": "Average per day, last 7 days", "Amount": average},
                {"Item": f"Projected cost of the remaining {remaining} day(s) of {plan.report_day:%B}", "Amount": average * remaining},
                {"Item": f"Projected {plan.report_day:%B %Y} total", "Amount": mtd + average * remaining},
            ]
        )
        blocks.append(
            Block(
                projection,
                title="Month-end projection",
                note="Assumes the last 7 days' average continues. Charges that post once a month can distort it.",
                money=["Amount"],
            )
        )

    flag_frame = pd.DataFrame({"Point to review": flags or ["No data-quality issues detected."]})
    blocks.append(Block(flag_frame, title="Points to review"))
    return Sheet("Summary", blocks)


def _portfolio_service(included: pd.DataFrame, plan: ReportPlan) -> Sheet:
    periods = list(plan.periods)
    frame = included.copy()
    frame["Category"] = frame["bucket"]
    frame["Owner"] = frame["owner_label"]
    frame["Project"] = frame["project_id"].replace("", "(account level)")
    frame["Service"] = frame["service"]
    frame["Line Item"] = frame["line_item"]
    table = period_table(frame, ["Category", "Owner", "Line Item", "Project", "Service"], periods)
    table["_order"] = table["Category"].map({b: i for i, b in enumerate(BUCKET_ORDER)})
    owner_totals = table.groupby("Owner")[periods[-1].label].transform("sum")
    table = table.assign(_owner_total=owner_totals).sort_values(
        ["_order", "_owner_total", "Owner", periods[-1].label], ascending=[True, False, True, False], kind="mergesort"
    )
    table = table.drop(columns=["_order", "_owner_total"])
    labels = [p.label for p in periods]
    return Sheet(
        "Portfolio x Service",
        [
            Block(
                table,
                title="Cost by owner, line item, project and service",
                note="Owner-attached projects are shown service-wise here; in the Management View they appear as one line per project.",
                money=labels,
            )
        ],
    )


def cost_drivers(included: pd.DataFrame, plan: ReportPlan) -> pd.DataFrame:
    main = plan.main_period
    comparisons = plan.comparisons_for(main.key)
    previous = comparisons[0].period if comparisons else None
    periods = [main] + ([previous] if previous is not None else [])
    frame = included.copy()
    frame["Owner"] = frame["owner_label"]
    frame["Service"] = frame["service"]
    table = period_table(frame, ["Owner", "Service"], periods, sort_by=main.label)
    if table.empty:
        return table
    table = table.sort_values(main.label, ascending=False, kind="mergesort").reset_index(drop=True)
    total = float(table[main.label].sum())
    table.insert(0, "Rank", range(1, len(table) + 1))
    table["Share of total"] = table[main.label] / total if abs(total) >= ZERO else None
    table["Cumulative share"] = table[main.label].cumsum() / total if abs(total) >= ZERO else None
    if previous is not None:
        table["Change"] = table[main.label] - table[previous.label]
        table["Change %"] = [
            (change / prev) if abs(prev) >= ZERO else None for change, prev in zip(table["Change"], table[previous.label])
        ]
    return table


def _portfolio_sku(included: pd.DataFrame, plan: ReportPlan, config: AppConfig) -> Sheet:
    periods = list(plan.periods)
    main = plan.main_period
    drivers = cost_drivers(included, plan)
    driver_money = [c for c in drivers.columns if c not in ("Rank", "Owner", "Service", "Share of total", "Cumulative share", "Change %")]
    blocks = [
        Block(
            drivers,
            title=f"Top cost drivers by owner and service, {main.label}",
            note="Every owner and service line across all projects, ranked from the largest cost down. Cumulative share shows how much of the total the lines above make up.",
            money=driver_money,
            integers=["Rank"],
            percents=["Share of total", "Cumulative share", "Change %"],
        )
    ]
    project = included[included["project_id"] == config.main_project].copy()
    if project.empty:
        blocks.append(Block(pd.DataFrame(), title=f"{config.main_project} by owner, service and SKU"))
        return Sheet("Portfolio x SKU", blocks)
    project["Owner"] = project["owner_label"]
    project["Service"] = project["service"]
    project["SKU"] = project["sku"]
    table = period_table(project, ["Owner", "Service", "SKU"], periods)
    owner_totals = table.groupby("Owner")[main.label].transform("sum")
    table["Share of owner's cost"] = [(value / owner) if abs(owner) >= ZERO else None for value, owner in zip(table[main.label], owner_totals)]
    comparisons = plan.comparisons_for(main.key)
    if comparisons:
        previous = comparisons[0].period
        prior = period_table(project, ["Owner", "Service", "SKU"], [previous], drop_zero=False)
        table = table.merge(prior, on=["Owner", "Service", "SKU"], how="left")
        table[previous.label] = table[previous.label].fillna(0.0)
        table["Change"] = table[main.label] - table[previous.label]
        table["Change %"] = [(change / prev) if abs(prev) >= ZERO else None for change, prev in zip(table["Change"], table[previous.label])]
    table = table.assign(_owner_total=owner_totals).sort_values(["_owner_total", "Owner", main.label], ascending=[False, True, False], kind="mergesort")
    table = table.drop(columns=["_owner_total"])
    money = [c for c in table.columns if c not in ("Owner", "Service", "SKU", "Share of owner's cost", "Change %")]
    blocks.append(
        Block(
            table,
            title=f"{config.main_project} by owner, service and SKU",
            note="After attribution: labelled cost, reassigned unlabelled cost and the central lines, each down to the SKU.",
            money=money,
            percents=["Share of owner's cost", "Change %"],
        )
    )
    return Sheet("Portfolio x SKU", blocks)


def _hierarchy_frame(main: pd.DataFrame) -> pd.DataFrame:
    frame = main.copy()
    frame["Portfolio"] = frame["portfolio_label"]
    frame["Application"] = frame["lp_application"].fillna(NOT_SET)
    frame["Team"] = frame["lp_team"].fillna(NOT_SET)
    frame["Env"] = frame["lp_env"].fillna(NOT_SET)
    frame["App Owner"] = frame["lp_app_owner"].fillna(NOT_SET)
    return frame


def _hierarchy(main: pd.DataFrame, plan: ReportPlan, config: AppConfig) -> Sheet:
    periods = list(plan.periods)
    frame = _hierarchy_frame(main)
    table = period_table(frame, ["Portfolio", "Application", "Team", "Env", "App Owner"], periods)
    table = table.sort_values(["Portfolio", periods[-1].label], ascending=[True, False], kind="mergesort")
    summary = period_table(frame, ["Portfolio"], periods)
    return Sheet(
        "Portfolio Hierarchy",
        [
            Block(summary, title="Portfolio totals (by label as passed)", money=[p.label for p in periods]),
            Block(
                table,
                title="Portfolio, application, team, env and app owner",
                note=f"Only {config.main_project}. Grouped by the labels as passed, after normalization; reassignment rules are not applied here. Rows without a portfolio label appear under '{NO_PORTFOLIO}'.",
                money=[p.label for p in periods],
            ),
        ],
    )


def _env_view(main: pd.DataFrame, plan: ReportPlan) -> Sheet:
    frame = _hierarchy_frame(main)
    blocks = []
    for period in plan.periods:
        subset = frame.loc[_mask(frame, period)]
        if subset.empty:
            blocks.append(Block(pd.DataFrame(), title=period.label))
            continue
        pivot = subset.pivot_table(index="Portfolio", columns="Env", values="amount", aggfunc="sum", fill_value=0.0)
        pivot = pivot.loc[:, sorted(pivot.columns, key=lambda c: (c == NOT_SET, c))]
        pivot["Total"] = pivot.sum(axis=1)
        pivot = pivot.sort_values("Total", ascending=False)
        pivot = pivot[(pivot.abs() >= ZERO).any(axis=1)]
        totals = pivot.sum(axis=0)
        pivot.loc["Total"] = totals
        table = pivot.reset_index()
        table.columns = [str(c) for c in table.columns]
        blocks.append(Block(table, title=f"Portfolio by env, {period.label}", money=[c for c in table.columns if c != "Portfolio"]))
    return Sheet("Env View", blocks)


def _team_view(main: pd.DataFrame, plan: ReportPlan) -> tuple[Sheet, pd.DataFrame]:
    periods = list(plan.periods)
    frame = _hierarchy_frame(main)
    table = period_table(frame, ["Portfolio", "Team"], periods)
    labelled = frame[frame["lp_portfolio"].notna()]
    variants = (
        labelled.groupby(["portfolio_label", "Team"])["lp_portfolio_raw"]
        .agg(lambda values: ", ".join(sorted({str(v) for v in values if v})))
        .rename("Portfolio values as passed")
        .reset_index()
        .rename(columns={"portfolio_label": "Portfolio"})
    )
    table = table.merge(variants, on=["Portfolio", "Team"], how="left")
    table["Portfolio values as passed"] = table["Portfolio values as passed"].fillna("")
    table = table.sort_values(["Portfolio", periods[-1].label], ascending=[True, False], kind="mergesort")
    columns = ["Portfolio", "Team", "Portfolio values as passed"] + [p.label for p in periods]
    table = table[columns]
    multi = (
        labelled[labelled["lp_team"].notna()]
        .groupby("lp_team")["portfolio_label"]
        .agg(lambda values: sorted(set(values)))
        .reset_index()
    )
    multi = multi[multi["portfolio_label"].map(len) > 1]
    multi = pd.DataFrame({"Team": multi["lp_team"], "Portfolios": multi["portfolio_label"].map(", ".join)})
    sheet = Sheet(
        "Team View",
        [
            Block(
                table,
                title="Portfolio by team",
                note="Portfolio spellings that were merged are listed per team.",
                money=[p.label for p in periods],
            )
        ],
    )
    return sheet, multi


def _projects(included: pd.DataFrame, plan: ReportPlan, config: AppConfig) -> Sheet:
    periods = list(plan.periods)
    frame = included.copy()
    frame["Project"] = frame["project_id"].replace("", "(account level)")
    totals = period_table(frame, ["Project", "project_id"], periods)
    names = included.groupby("project_id")["project_name"].agg(lambda v: next((x for x in v if x), "")).to_dict()
    totals.insert(1, "Project name", totals["project_id"].map(lambda p: names.get(p, "")))
    totals.insert(2, "Handling", totals["project_id"].map(config.project_mode))
    totals.insert(
        3,
        "Owner",
        totals["project_id"].map(
            lambda p: config.owner_display(config.project_owners[p]) if p in config.project_owners else ("Labels" if p == config.main_project else "")
        ),
    )
    totals.insert(4, "Display name", totals["project_id"].map(lambda p: config.project_display.get(p, "")))
    totals = totals.drop(columns=["project_id"])
    detail = period_table(frame, ["Project", "service"], periods).rename(columns={"service": "Service"})
    labels = [p.label for p in periods]
    return Sheet(
        "Projects",
        [
            Block(totals, title="Project totals", money=labels),
            Block(detail, title="Project by service", money=labels),
        ],
    )


def _explode_json(frame: pd.DataFrame, column: str, key_name: str = "Key", value_name: str = "Value") -> pd.DataFrame:
    unique = frame[column].dropna().unique()
    records = []
    for payload in unique:
        try:
            items = json.loads(payload) if payload else {}
        except (TypeError, json.JSONDecodeError):
            items = {}
        for key, value in items.items():
            records.append((payload, key, value if value != "" else "(empty)"))
    mapping = pd.DataFrame(records, columns=[column, key_name, value_name])
    return frame.merge(mapping, on=column, how="inner")


def _label_detail(included: pd.DataFrame, plan: ReportPlan, config: AppConfig) -> Sheet:
    periods = list(plan.periods)
    labels = [p.label for p in periods]
    subset = included[included["project_id"].isin(config.label_detail_projects)].copy()
    projects = ", ".join(config.label_detail_projects)
    if subset.empty:
        return Sheet("BIU Labels", [Block(pd.DataFrame(), title=f"Label distribution for {projects}")])
    subset["Project"] = subset["project_id"].map(lambda p: config.project_display.get(p, p))
    totals = period_table(subset, ["Project"], periods)
    totals = _add_total_row(totals, "Project", labels)
    exploded = _explode_json(subset, "lp_all", "Label key", "Label value")
    by_key = period_table(exploded, ["Label key", "Label value"], periods)
    by_key = by_key.sort_values(["Label key", labels[-1]], ascending=[True, False], kind="mergesort")
    detail = period_table(exploded, ["Label key", "Label value", "Project", "service"], periods).rename(columns={"service": "Service"})
    detail = detail.sort_values(["Label key", "Label value", labels[-1]], ascending=[True, True, False], kind="mergesort")
    unlabelled = period_table(subset[~subset["lp_has_any"].fillna(False).astype(bool)], ["Project", "service"], periods).rename(columns={"service": "Service"})
    note = (
        "These projects are attributed to their owner in the overall report and are excluded from the label analysis of the main project. "
        "Each label key adds up to the cost carrying that key; a row with several labels appears once per key."
    )
    return Sheet(
        "BIU Labels",
        [
            Block(totals, title=f"Label distribution for {projects}", note=note, money=labels),
            Block(by_key, title="Cost by label key and value", money=labels),
            Block(detail, title="Cost by label key, value, project and service", money=labels),
            Block(unlabelled, title="Cost without any label", money=labels),
        ],
    )


def _genai(included: pd.DataFrame, plan: ReportPlan, config: AppConfig) -> Sheet:
    periods = list(plan.periods)
    frame = included[included["is_genai"]].copy()
    if frame.empty:
        return Sheet("GenAI Usage", [Block(pd.DataFrame(), title="Generative AI usage")])
    frame["Owner"] = frame["owner_label"]
    frame["Project"] = frame["project_id"]
    frame["Model"] = frame["model"]
    frame["Token type"] = frame["token_type"].replace("", "(not token based)")
    frame["Unit"] = frame["usage_unit"]
    by = ["Owner", "Project", "Model", "Token type", "Unit"]
    tokens = period_table(frame, by, periods, column="tokens", prefix="Tokens ", drop_zero=False)
    costs = period_table(frame, by, periods, column="amount", prefix="Cost ", drop_zero=False)
    usage = period_table(frame, by, [plan.main_period], column="usage_amount", prefix="Usage ", drop_zero=False)
    table = tokens.merge(costs, on=by, how="outer").merge(usage, on=by, how="outer").fillna(0.0)
    main_tokens = f"Tokens {plan.main_period.label}"
    main_cost = f"Cost {plan.main_period.label}"
    value_columns = [c for c in table.columns if c not in by]
    table = table[(table[value_columns].abs() >= ZERO).any(axis=1)].copy()
    table["Cost per 1M tokens"] = [
        (cost / tok * 1_000_000) if tok > 0 else None for cost, tok in zip(table[main_cost], table[main_tokens])
    ]
    table = table.sort_values(["Owner", main_cost], ascending=[True, False], kind="mergesort")
    token_columns = [c for c in table.columns if c.startswith("Tokens ") or c.startswith("Usage ")]
    cost_columns = [c for c in table.columns if c.startswith("Cost ") and c != "Cost per 1M tokens"]

    summary_by = ["Owner", "Model"]
    s_tokens = period_table(frame, summary_by, periods, column="tokens", prefix="Tokens ", drop_zero=False)
    s_costs = period_table(frame, summary_by, periods, column="amount", prefix="Cost ", drop_zero=False)
    summary = s_tokens.merge(s_costs, on=summary_by, how="outer").fillna(0.0)
    s_values = [c for c in summary.columns if c not in summary_by]
    summary = summary[(summary[s_values].abs() >= ZERO).any(axis=1)].sort_values(["Owner", main_cost], ascending=[True, False], kind="mergesort")

    main = frame[frame["project_id"] == config.main_project].copy()
    main_block = None
    if not main.empty:
        main = _hierarchy_frame(main)
        main_by = ["Portfolio", "Team", "Env", "Model", "Token type"]
        m_tokens = period_table(main, main_by, [plan.main_period], column="tokens", prefix="Tokens ", drop_zero=False)
        m_costs = period_table(main, main_by, [plan.main_period], column="amount", prefix="Cost ", drop_zero=False)
        main_table = m_tokens.merge(m_costs, on=main_by, how="outer").fillna(0.0)
        m_values = [c for c in main_table.columns if c not in main_by]
        main_table = main_table[(main_table[m_values].abs() >= ZERO).any(axis=1)].sort_values(
            ["Portfolio", main_cost], ascending=[True, False], kind="mergesort"
        )
        main_block = Block(
            main_table,
            title=f"Main project by portfolio label, team, env and model, {plan.main_period.label}",
            numbers=[c for c in main_table.columns if c.startswith("Tokens ")],
            money=[c for c in main_table.columns if c.startswith("Cost ")],
        )

    blocks = [
        Block(
            summary,
            title="Tokens and cost by owner and model",
            note=f"Tokens are usage amounts of token-based SKUs with units {', '.join(config.token_units)}.",
            numbers=[c for c in summary.columns if c.startswith("Tokens ")],
            money=[c for c in summary.columns if c.startswith("Cost ")],
        ),
        Block(
            table,
            title="Detail by owner, project, model and token type",
            numbers=token_columns,
            money=cost_columns + ["Cost per 1M tokens"],
        ),
    ]
    if main_block is not None:
        blocks.append(main_block)
    return Sheet("GenAI Usage", blocks)


def _independent(main: pd.DataFrame, plan: ReportPlan) -> Sheet:
    periods = list(plan.periods)
    labels = [p.label for p in periods]
    exploded = _explode_json(main, "lp_independent", "Label key", "Label value")
    if exploded.empty:
        return Sheet("Independent Labels", [Block(pd.DataFrame(), title="Labels outside the portfolio hierarchy")])
    main_total = _sum(main, plan.main_period)
    in_main = exploded.loc[_mask(exploded, plan.main_period)]
    summary = (
        in_main.groupby("Label key")
        .agg(amount=("amount", "sum"), values=("Label value", "nunique"))
        .reset_index()
        .rename(columns={"amount": f"Cost carrying the key, {plan.main_period.label}", "values": "Distinct values"})
    )
    summary["Share of main project cost"] = summary[f"Cost carrying the key, {plan.main_period.label}"] / main_total if abs(main_total) >= ZERO else None
    summary = summary.sort_values(f"Cost carrying the key, {plan.main_period.label}", ascending=False)
    exploded["Portfolio"] = exploded["portfolio_label"]
    detail = period_table(exploded, ["Label key", "Label value", "Portfolio"], periods)
    detail = detail.sort_values(["Label key", "Label value", labels[-1]], ascending=[True, True, False], kind="mergesort")
    by_value = period_table(exploded, ["Label key", "Label value"], periods)
    by_value = by_value.sort_values(["Label key", labels[-1]], ascending=[True, False], kind="mergesort")
    return Sheet(
        "Independent Labels",
        [
            Block(
                summary,
                title="Label keys outside the portfolio hierarchy (main project)",
                money=[f"Cost carrying the key, {plan.main_period.label}"],
                integers=["Distinct values"],
                percents=["Share of main project cost"],
            ),
            Block(by_value, title="Cost by key and value", money=labels),
            Block(detail, title="Cost by key, value and portfolio label", money=labels),
        ],
    )


def _daily_trend(included: pd.DataFrame, plan: ReportPlan) -> Sheet:
    period = plan.month_period
    subset = included.loc[_mask(included, period)]
    dates = pd.date_range(period.start, period.end, freq="D")
    blocks = []
    for title, column in (("Daily cost by owner", "owner_label"), ("Daily cost by service", "service")):
        if subset.empty:
            blocks.append(Block(pd.DataFrame(), title=title))
            continue
        pivot = subset.pivot_table(index="usage_date", columns=column, values="amount", aggfunc="sum", fill_value=0.0)
        pivot = pivot.reindex(dates, fill_value=0.0)
        order = pivot.sum(axis=0).sort_values(ascending=False).index
        pivot = pivot[order]
        pivot = pivot.loc[:, (pivot.abs() >= ZERO).any(axis=0)]
        pivot["Total"] = pivot.sum(axis=1)
        table = pivot.reset_index().rename(columns={"index": "Date", "usage_date": "Date"})
        table.columns = [str(c) for c in table.columns]
        table["Date"] = pd.to_datetime(table["Date"]).dt.date
        money = [c for c in table.columns if c != "Date"]
        chart = {"type": "column", "category": "Date", "values": "Total", "title": f"{title}, total"} if column == "owner_label" else None
        blocks.append(Block(table, title=f"{title}, {period.label}", money=money, dates=["Date"], chart=chart))
    return Sheet("Daily Trend", blocks)


def _movers(
    included: pd.DataFrame,
    plan: ReportPlan,
    config: AppConfig,
    biggest: changes.BiggestChanges | None = None,
    anomaly_frame: pd.DataFrame | None = None,
) -> Sheet:
    top_n = config.thresholds.top_n
    blocks = []
    if biggest is not None:
        comparison = f"{biggest.current.label} vs {biggest.previous.label}"
        money = [biggest.previous.label, biggest.current.label, "Change"]
        note = (
            f"Owner and service lines where the current or previous cost is at least {format_inr(biggest.minimum)}."
            if biggest.minimum > 0
            else "All owner and service lines, ranked by % change."
        )
        blocks.append(Block(changes.for_sheet(biggest.increases, biggest), title=f"Biggest increases, {comparison}", note=note, money=money, percents=["Change %"]))
        blocks.append(Block(changes.for_sheet(biggest.decreases, biggest), title=f"Biggest decreases, {comparison}", money=money, percents=["Change %"]))
        blocks.append(Block(changes.for_sheet(biggest.new_lines, biggest), title=f"New cost lines, {comparison}", money=money, percents=["Change %"]))
    if anomaly_frame is not None:
        settings = config.changes
        blocks.append(
            Block(
                anomaly_frame,
                title=f"Anomalies on {plan.report_day:%d %b %Y}",
                note=(
                    f"Checks: unusual against the last {settings.anomaly_history_days} days (robust z-score of at least {settings.anomaly_z_threshold:g}), "
                    f"same day last week ({settings.weekday_ratio:g} times or more), sustained 7-day rise ({settings.sustained_rise_pct:.0%} or more), "
                    f"new and stopped cost lines, and Gemini cost per 1M tokens ({settings.unit_cost_ratio:g} times or more). "
                    "Sorted by the amount above the usual level."
                ),
                money=["Report day", "Baseline", "Excess"],
            )
        )
    first_comparison_done = False
    for comparison in plan.comparisons:
        current = plan.period(comparison.target_key)
        previous = comparison.period
        dims = [("owner and line item", ["owner_label", "line_item"]), ("service", ["service"])]
        if not first_comparison_done and comparison.target_key == plan.main_period.key:
            dims.append(("SKU", ["service", "sku"]))
            first_comparison_done = True
        for name, by in dims:
            frame = period_table(included, by, [current, previous], drop_zero=True)
            if frame.empty:
                continue
            frame["Change"] = frame[current.label] - frame[previous.label]
            frame["Change %"] = [
                (change / prev_value) if abs(prev_value) >= ZERO else None for change, prev_value in zip(frame["Change"], frame[previous.label])
            ]
            frame = frame[frame["Change"].abs() >= ZERO]
            frame = frame.reindex(frame["Change"].abs().sort_values(ascending=False).index).head(top_n).reset_index(drop=True)
            frame = frame.rename(columns={"owner_label": "Owner", "line_item": "Line item", "service": "Service", "sku": "SKU"})
            blocks.append(
                Block(
                    frame,
                    title=f"Largest changes by {name}: {current.label} vs {previous.label} ({comparison.description})",
                    money=[current.label, previous.label, "Change"],
                    percents=["Change %"],
                )
            )

    new_since = plan.main_period.start
    main_period = plan.main_period
    records = []
    positive = included[included["amount"].abs() >= ZERO]
    for kind, column, frame in (
        ("Project", "project_id", positive[positive["project_id"] != ""]),
        ("SKU", "sku", positive),
        ("Portfolio value", "lp_portfolio", positive[positive["project_id"] == config.main_project]),
    ):
        data = frame[frame[column].notna() & (frame[column] != "")]
        if data.empty:
            continue
        first = data.groupby(column)["usage_date"].min()
        fresh = first[first >= pd.Timestamp(new_since)]
        for value, first_date in fresh.items():
            amount = _sum(data[data[column] == value], main_period)
            records.append({"Type": kind, "Value": value, "First seen": first_date.date(), main_period.label: amount})
    keys = _explode_json(positive[positive["project_id"] == config.main_project], "lp_independent", "Label key", "Label value")
    if not keys.empty:
        first = keys.groupby("Label key")["usage_date"].min()
        for value, first_date in first[first >= pd.Timestamp(new_since)].items():
            records.append({"Type": "Label key", "Value": value, "First seen": first_date.date(), main_period.label: _sum(keys[keys["Label key"] == value], main_period)})
    first_seen = pd.DataFrame(records, columns=["Type", "Value", "First seen", main_period.label])
    blocks.append(
        Block(
            first_seen.sort_values(main_period.label, ascending=False) if len(first_seen) else first_seen,
            title=f"First seen on or after {new_since:%d %b %Y}",
            note=f"Compared with data since {plan.window_start:%d %b %Y}.",
            money=[main_period.label],
            dates=["First seen"],
        )
    )
    return Sheet("Movers and Anomalies", blocks)


def _unlabelled(main: pd.DataFrame, plan: ReportPlan, config: AppConfig, extras: Extras) -> Sheet:
    periods = list(plan.periods)
    labels = [p.label for p in periods]
    frame = main[main["lp_portfolio"].isna()].copy()
    if frame.empty:
        return Sheet("Unlabelled", [Block(pd.DataFrame(), title="Main project cost without a portfolio label")])
    frame["Label status"] = frame["lp_has_any"].map(lambda v: "Labels without portfolio" if bool(v) else "No labels")
    frame["Attributed to"] = [
        f"{line} (central)" if bucket == BUCKET_CENTRAL else owner for bucket, owner, line in zip(frame["bucket"], frame["owner_label"], frame["line_item"])
    ]
    frame["Rule"] = frame["rule_id"].replace("", "none")
    summary = period_table(frame, ["Attributed to", "Rule", "service"], periods).rename(columns={"service": "Service"})
    detail = period_table(frame, ["Label status", "Attributed to", "service", "sku"], periods).rename(columns={"service": "Service", "sku": "SKU"})
    with_labels = frame[frame["Label status"] == "Labels without portfolio"].copy()
    with_labels["Labels passed"] = with_labels["lp_all"]
    labels_table = period_table(with_labels, ["Labels passed", "service"], periods).rename(columns={"service": "Service"})
    blocks = [
        Block(summary, title="Main project cost without a portfolio label, by where it was attributed", money=labels),
        Block(detail, title="By label status, service and SKU", money=labels),
        Block(labels_table, title="Rows that carry labels but no portfolio", note="These teams pass labels but not the portfolio key.", money=labels),
    ]
    if extras.unlabelled_resources is not None and len(extras.unlabelled_resources):
        resources = extras.unlabelled_resources.copy()
        measure = config.measure_column
        resources["Cost"] = resources[measure] if measure in resources.columns else resources["cost"]
        assigned = []
        for record in resources.to_dict("records"):
            bucket, _, owner, line, _, _ = decide(config, config.main_project, record["service"], record["sku_id"], record["sku"], "regular", "")
            assigned.append(f"{line} (central)" if bucket == BUCKET_CENTRAL else owner)
        resources["Attributed to"] = assigned
        resources = resources.rename(columns={"resource_name": "Resource", "resource_global_name": "Global name", "service": "Service", "sku": "SKU", "labels_json": "Labels"})
        resources = resources[["Resource", "Global name", "Service", "SKU", "Attributed to", "Labels", "Cost"]].sort_values("Cost", ascending=False)
        start = min(p.start for p in plan.periods)
        blocks.append(
            Block(
                resources,
                title=f"Top unlabelled resources, {start:%d %b %Y} to {plan.report_day:%d %b %Y}",
                money=["Cost"],
            )
        )
    elif extras.unlabelled_error:
        blocks.append(Block(pd.DataFrame({"Error": [extras.unlabelled_error]}), title="Resource-level query failed"))
    return Sheet("Unlabelled", blocks)


def _label_quality(main: pd.DataFrame, included: pd.DataFrame, plan: ReportPlan, config: AppConfig, normalizer_merges: dict[str, str], multi_teams: pd.DataFrame) -> tuple[Sheet, list[str]]:
    flags: list[str] = []
    main_period = plan.main_period
    label = main_period.label
    in_period = main.loc[_mask(main, main_period)]
    blocks = []

    labelled = in_period[in_period["lp_portfolio"].notna()].copy()
    if len(labelled):
        checks = {"portfolio": labelled["lp_portfolio"].notna(), "app_owner": labelled["lp_app_owner"].notna(), "team": labelled["lp_team"].notna(), "env": labelled["lp_env"].notna()}
        mandatory = [k for k in config.mandatory_labels if k in checks] or list(checks)
        complete = pd.concat([checks[k] for k in mandatory], axis=1).all(axis=1)
        labelled["_complete"] = labelled["amount"].where(complete, 0.0)
        for key in mandatory:
            labelled[f"Missing {key}"] = labelled["amount"].where(~checks[key], 0.0)
        grouped = labelled.groupby("portfolio_label").agg(
            **{"Total": ("amount", "sum"), "With all mandatory labels": ("_complete", "sum")},
            **{f"Missing {key}": (f"Missing {key}", "sum") for key in mandatory},
        )
        grouped["Compliance"] = [(c / t) if abs(t) >= ZERO else None for c, t in zip(grouped["With all mandatory labels"], grouped["Total"])]
        grouped = grouped.sort_values("Total", ascending=False).reset_index().rename(columns={"portfolio_label": "Portfolio"})
        blocks.append(
            Block(
                grouped,
                title=f"Mandatory label compliance, {label}",
                note=f"Mandatory labels: {', '.join(mandatory)}. Amounts are cost missing each label.",
                money=[c for c in grouped.columns if c not in ("Portfolio", "Compliance")],
                percents=["Compliance"],
            )
        )

    variants = in_period[in_period["lp_portfolio"].notna()].groupby(["lp_portfolio_raw", "lp_portfolio"])["amount"].sum().reset_index()
    if len(variants):
        variants["Display name"] = variants["lp_portfolio"].map(config.owner_display)
        variants["In portfolios.yaml"] = variants["lp_portfolio"].map(lambda v: "Yes" if v in config.portfolio_display else "No")
        variants = variants.rename(columns={"lp_portfolio_raw": "Value as passed", "lp_portfolio": "Merged into", "amount": label})
        variants = variants.sort_values(["Merged into", label], ascending=[True, False])
        blocks.append(Block(variants, title="Portfolio values as passed and where they were merged", money=[label]))
        new_values = sorted(set(variants.loc[variants["In portfolios.yaml"] == "No", "Merged into"]))
        if new_values:
            flags.append(f"Portfolio values not yet in portfolios.yaml: {', '.join(new_values)}. They are reported with an automatic display name.")

    totals = in_period[in_period["lp_portfolio"].notna()].groupby("lp_portfolio")["amount"].sum().to_dict()
    suggestions = suggest_portfolio_aliases(totals, config.known_portfolio_ids())
    if suggestions:
        frame = pd.DataFrame(suggestions, columns=["Portfolio value", "Looks like", label])
        frame["Line to add under aliases in portfolios.yaml"] = [f"{a}: {b}" for a, b, _ in suggestions]
        blocks.append(Block(frame, title="Possible portfolio typos (not merged automatically)", money=[label]))
        for value, target, amount in suggestions:
            flags.append(f"Possible portfolio typo: '{value}' looks like '{target}' ({format_inr(amount)} in {label}).")
    if normalizer_merges:
        merges = pd.DataFrame(sorted(normalizer_merges.items()), columns=["Value", "Merged into (separator-insensitive match)"])
        blocks.append(Block(merges, title="Unregistered portfolio values merged because they differ only in separators"))

    key_records: dict[tuple[str, str, str], float] = {}
    for payload, amount in in_period.groupby("lp_raw_keys")["amount"].sum().items():
        try:
            items = json.loads(payload) if payload else []
        except (TypeError, json.JSONDecodeError):
            items = []
        for raw_key, token, treated in items:
            key_records[(raw_key, token, treated)] = key_records.get((raw_key, token, treated), 0.0) + float(amount)
    if key_records:
        keys = pd.DataFrame([(k[0], k[1], k[2], v) for k, v in key_records.items()], columns=["Key as passed", "Normalized", "Treated as", label])
        keys["Suggested alias"] = [
            (suggest_key_alias(token, config.key_aliases) or "") if treated == INDEPENDENT else "" for token, treated in zip(keys["Normalized"], keys["Treated as"])
        ]
        keys = keys.sort_values(label, ascending=False)
        blocks.append(
            Block(
                keys,
                title=f"Label keys seen in the main project, {label}",
                note="Keys treated as independent are reported on the Independent Labels sheet. Add a key to label_keys.yaml to treat it as a portfolio attribute.",
                money=[label],
            )
        )
        for token, alias in {(t, a) for t, a in zip(keys["Normalized"], keys["Suggested alias"]) if a}:
            flags.append(f"Label key '{token}' looks like '{alias}'. Add it to label_keys.yaml if it is the same key.")

    env_unknown = in_period[(in_period["lp_env"].notna()) & (~in_period["lp_env_known"].fillna(True).astype(bool))]
    if len(env_unknown):
        frame = env_unknown.groupby("lp_env")["amount"].sum().reset_index().rename(columns={"lp_env": "Env value", "amount": label})
        blocks.append(Block(frame.sort_values(label, ascending=False), title="Env values not in env_values.yaml", money=[label]))
        flags.append(f"Env values outside env_values.yaml: {', '.join(sorted(frame['Env value']))}.")

    conflicts = in_period[in_period["lp_conflicts"].fillna("") != ""]
    if len(conflicts):
        frame = conflicts.groupby("lp_conflicts")["amount"].sum().reset_index().rename(columns={"lp_conflicts": "Conflicting values", "amount": label})
        blocks.append(Block(frame.sort_values(label, ascending=False), title="Label sets with conflicting values for the same key", money=[label]))
        flags.append(f"{len(frame)} label set(s) carry conflicting values for the same key (see Label Quality).")

    if len(multi_teams):
        blocks.append(Block(multi_teams, title="Teams appearing under more than one portfolio"))
        flags.append(f"Teams under more than one portfolio: {', '.join(multi_teams['Team'])}.")

    unmapped = included[(included["bucket"] == BUCKET_UNMAPPED)]
    frame = pd.DataFrame()
    if len(unmapped):
        frame = period_table(unmapped.assign(Project=unmapped["project_id"].replace("", "(account level)")), ["Project"], list(plan.periods))
    if len(frame):
        unassigned = set(config.unassigned_projects)
        frame.insert(
            1,
            "Reason",
            frame["Project"].map(
                lambda p: "No project ID (account-level charge)"
                if p == "(account level)"
                else "Owner left empty in project_owners.yaml"
                if p in unassigned
                else "Not in project_owners.yaml"
            ),
        )
        frame["Line to add in project_owners.yaml"] = frame["Project"].map(lambda p: f"{p}: <owner name>" if p != "(account level)" else "")
        blocks.append(Block(frame, title="Projects without an owner", money=[p.label for p in plan.periods]))
        amount = _sum(unmapped, main_period)
        flags.append(f"{len(frame)} project(s) have no owner in project_owners.yaml ({format_inr(amount)} in {label}): {', '.join(frame['Project'].head(10))}.")

    return Sheet("Label Quality", blocks or [Block(pd.DataFrame(), title="Label quality")]), flags


def _reconciliation(
    facts: pd.DataFrame,
    included: pd.DataFrame,
    plan: ReportPlan,
    config: AppConfig,
    extras: Extras,
    history: HistoryData | None,
    completeness: dict,
    field_block: Block | None = None,
) -> Sheet:
    main_period = plan.main_period
    label = main_period.label
    blocks = []
    regular = facts[facts["bucket"] != BUCKET_EXCLUDED]
    subset = regular.loc[_mask(regular, main_period)]
    measures = (
        subset.groupby("service")[["amount", "cost", "cost_eff_default", "cost_at_list", "credits"]]
        .sum()
        .reset_index()
        .rename(
            columns={
                "service": "Service",
                "amount": "Reported usage cost",
                "cost": "cost",
                "cost_eff_default": "cost_at_effective_price_default",
                "cost_at_list": "cost_at_list",
                "credits": "Credits (not applied)",
            }
        )
    )
    measures["cost + credits"] = measures["cost"] + measures["Credits (not applied)"]
    measures = measures.sort_values("Reported usage cost", ascending=False)
    money = [c for c in measures.columns if c != "Service"]
    measures = _add_total_row(measures, "Service", money)
    blocks.append(
        Block(
            measures,
            title=f"Cost measures by service, {label}",
            note=f"The report uses {config.cost_measure}. Credits are shown for reference only and are not deducted. In the console, the Subtotal column corresponds to cost + credits.",
            money=money,
        )
    )

    excluded = facts[facts["bucket"] == BUCKET_EXCLUDED].copy()
    if len(excluded):
        excluded["Cost type"] = excluded["cost_type"]
        table = period_table(excluded, ["Cost type", "service"], list(plan.periods)).rename(columns={"service": "Service"})
        blocks.append(Block(table, title="Rows excluded from the report (tax, adjustments, rounding)", money=[p.label for p in plan.periods]))

    if extras.pacific_daily is not None:
        console = extras.pacific_daily.copy()
        console["usage_date"] = pd.to_datetime(console["usage_date"])
        kinds = console["cost_type"].str.lower()
        regular_rows = console[kinds == "regular"]
        tax_rows = console[kinds == "tax"]
        other_rows = console[(kinds != "regular") & (kinds != "tax")]
        measure = config.measure_column
        records = []
        for period in plan.periods:
            report_total = _sum(included, period)
            negotiated_only = _sum(regular_rows, period, measure) if len(regular_rows) else 0.0
            credits = _sum(regular_rows, period, "credits") if len(regular_rows) else 0.0
            cost = _sum(regular_rows, period, "cost") if len(regular_rows) else 0.0
            records.append(
                {
                    "Period": period.label,
                    "Report total": report_total,
                    "Console subtotal, savings = negotiated only": negotiated_only,
                    "Difference": report_total - negotiated_only,
                    "Credits (other savings)": credits,
                    "Console subtotal, all savings": cost + credits,
                    "Adjustments and rounding": _sum(other_rows, period, "cost") if len(other_rows) else 0.0,
                    "Tax": _sum(tax_rows, period, "cost") if len(tax_rows) else 0.0,
                }
            )
        frame = pd.DataFrame(records)
        blocks.append(
            Block(
                frame,
                title="Tie-out with the billing console",
                note=(
                    f"Same periods on the same {config.time_basis}. In the console, open Reports, group by service, set the time range to the same dates "
                    "and set Savings to negotiated savings only: its Subtotal should equal the report total. Entries that Google posts after the report "
                    "runs can move the console by a small amount; the following daily reports show how much earlier days changed."
                ),
                money=[c for c in frame.columns if c != "Period"],
            )
        )
    elif extras.pacific_error:
        blocks.append(Block(pd.DataFrame({"Error": [extras.pacific_error]}), title="Console tie-out query failed"))

    if completeness:
        status, cutoff = _completeness_text(completeness, config)
        rows = [
            ("Status", status),
            ("Hourly windows present on report day", str(completeness.get("hours_present", ""))),
            ("Hourly windows expected", str(completeness.get("hours_expected", ""))),
            ("Latest export time", cutoff),
            ("Detail", completeness.get("detail", "")),
        ]
        blocks.append(Block(pd.DataFrame(rows, columns=["Check", "Result"]), title=f"Completeness of {plan.report_day:%d %b %Y}"))

    if history is not None and history.previous_daily is not None and len(history.previous_daily):
        previous = history.previous_daily.copy()
        previous["usage_date"] = pd.to_datetime(previous["usage_date"])
        current = included.groupby("usage_date")["amount"].sum().rename("Now").reset_index()
        merged = previous.rename(columns={"amount": "Previous run"}).merge(current, on="usage_date", how="inner")
        merged["Change"] = merged["Now"] - merged["Previous run"]
        threshold = config.thresholds.restatement_min_amount
        merged = merged[merged["Change"].abs() >= threshold].sort_values("usage_date")
        merged["Date"] = merged["usage_date"].dt.date
        merged = merged[["Date", "Previous run", "Now", "Change"]]
        blocks.append(
            Block(
                merged,
                title=f"Late data: days that changed since the run of {history.previous_run_date}",
                note=f"Only changes of at least {format_inr(threshold)} are listed.",
                money=["Previous run", "Now", "Change"],
                dates=["Date"],
            )
        )
    if history is not None and history.month_report_total is not None and plan.report_type != MONTHLY:
        prev_start = plan.window_start
        prev_period = Period("prev_month_full", f"{prev_start:%B %Y}", prev_start, month_end(prev_start))
        now = _sum(included, prev_period)
        frame = pd.DataFrame(
            [
                {
                    "Month": prev_period.label,
                    "Month report": history.month_report_total,
                    "Now": now,
                    "Change": now - history.month_report_total,
                }
            ]
        )
        blocks.append(Block(frame, title=f"Previous month since its report of {history.month_report_run_date}", money=["Month report", "Now", "Change"]))
    if field_block is not None:
        blocks.append(field_block)
    return Sheet("Reconciliation", blocks)


def _allocation_audit(included: pd.DataFrame, plan: ReportPlan) -> Sheet:
    periods = list(plan.periods)
    frame = included.copy()
    frame["Category"] = frame["bucket"]
    frame["Method"] = frame["method"]
    frame["Rule"] = frame["rule_id"].replace("", "-")
    frame["Assigned to"] = frame["owner_label"]
    table = period_table(frame, ["Category", "Method", "Rule", "Assigned to"], periods)
    by_method = period_table(frame, ["Method"], periods)
    labels = [p.label for p in periods]
    return Sheet(
        "Allocation Audit",
        [
            Block(_add_total_row(by_method, "Method", labels), title="Cost by attribution method", money=labels),
            Block(table, title="Cost moved by each rule", money=labels),
        ],
    )


def _data_sheet(facts: pd.DataFrame, plan: ReportPlan, config: AppConfig) -> Sheet:
    facts = facts.loc[_mask(facts, plan.month_period)]
    columns = {
        "usage_date": "Date",
        "project_id": "Project",
        "service": "Service",
        "sku": "SKU",
        "sku_id": "SKU ID",
        "cost_type": "Cost type",
        "bucket": "Category",
        "owner_label": "Owner",
        "line_item": "Line item",
        "method": "Method",
        "rule_id": "Rule",
        "portfolio_label": "Portfolio label",
        "lp_application": "Application",
        "lp_team": "Team",
        "lp_env": "Env",
        "lp_app_owner": "App owner",
        "lp_independent": "Independent labels",
        "model": "Model",
        "token_type": "Token type",
        "usage_unit": "Usage unit",
        "usage_amount": "Usage amount",
        "tokens": "Tokens",
        "amount": "Usage cost",
        "cost": "cost",
        "cost_eff_default": "cost_at_effective_price_default",
        "cost_at_list": "cost_at_list",
        "credits": "Credits (not applied)",
    }
    frame = facts[list(columns)].rename(columns=columns).copy()
    frame["Date"] = pd.to_datetime(frame["Date"]).dt.date
    frame = frame.sort_values(["Date", "Usage cost"], ascending=[True, False])
    note = f"One row per day, project, SKU and label set, {plan.month_period.start:%d %b %Y} to {plan.month_period.end:%d %b %Y}."
    limit = config.thresholds.max_data_rows
    if len(frame) > limit:
        frame = frame.tail(limit)
        note += f" Truncated to the latest {limit} rows."
    return Sheet(
        "Data",
        [
            Block(
                frame,
                note=note,
                money=["Usage cost", "cost", "cost_at_effective_price_default", "cost_at_list", "Credits (not applied)"],
                numbers=["Usage amount", "Tokens"],
                dates=["Date"],
            )
        ],
    )


def _daily_totals(included: pd.DataFrame) -> pd.DataFrame:
    return included.groupby(["usage_date", "bucket", "owner_label", "line_item"], as_index=False)["amount"].sum()


def data_check_result(included: pd.DataFrame, plan: ReportPlan, config: AppConfig) -> dict | None:
    days = max(1, int(config.thresholds.data_check_days))
    daily = included.groupby("usage_date")["amount"].sum()
    daily.index = pd.to_datetime(daily.index)
    report_day = pd.Timestamp(plan.report_day)
    first_day = pd.Timestamp(plan.report_day - timedelta(days=days))
    previous = daily[(daily.index >= first_day) & (daily.index < report_day)]
    if len(previous) < min(3, days):
        return None
    average = float(previous.mean())
    total = float(daily.get(report_day, 0.0))
    ratio = total / average if average > 0 else None
    failed = ratio is not None and ratio < config.thresholds.data_check_min_ratio
    message = (
        f"Data check failed: the total for {plan.report_day:%d %b %Y} is {format_inr(total)}, {ratio:.0%} of the "
        f"{len(previous)}-day average of {format_inr(average)} (minimum {config.thresholds.data_check_min_ratio:.0%}). "
        "The billing export may be incomplete; check before forwarding."
        if failed
        else ""
    )
    return {"failed": failed, "total": total, "average": average, "ratio": ratio, "days": len(previous), "message": message}


def _tieout_difference(included: pd.DataFrame, plan: ReportPlan, config: AppConfig, extras: Extras) -> float | None:
    if extras.pacific_daily is None or len(extras.pacific_daily) == 0:
        return None
    console = extras.pacific_daily.copy()
    console["usage_date"] = pd.to_datetime(console["usage_date"])
    regular = console[console["cost_type"].str.lower() == "regular"]
    period = plan.main_period
    return _sum(included, period) - (_sum(regular, period, config.measure_column) if len(regular) else 0.0)


def _subject(plan: ReportPlan, config: AppConfig, provisional: bool, data_check_failed: bool = False) -> tuple[str, str]:
    prefix = config.email.subject_prefix
    if plan.report_type == MONTHLY:
        subject = f"{prefix} | {plan.main_period.label}"
        stem = f"GCP_Cost_Report_{plan.report_day:%Y-%m}_monthly"
    else:
        parts = [prefix, plan.period("day").label]
        if plan.report_type == WEEKLY:
            parts.append(plan.period("week").label)
        parts.append(plan.period("mtd").label)
        subject = " | ".join(parts)
        stem = f"GCP_Cost_Report_{plan.report_day:%Y-%m-%d}_{plan.report_type}"
    if data_check_failed:
        subject += " | Data check failed"
    elif provisional:
        subject += " | Provisional"
    return subject, stem


def build_report(
    facts: pd.DataFrame,
    plan: ReportPlan,
    config: AppConfig,
    extras: Extras | None = None,
    history: HistoryData | None = None,
    normalizer_merges: dict[str, str] | None = None,
    generated_at: datetime | None = None,
) -> Report:
    extras = extras or Extras()
    generated_at = generated_at or datetime.now(timezone.utc)
    gsu_history = history.gsu_daily if history is not None else None
    gsu_monitoring = extras.gsu.monitoring if extras.gsu is not None else None
    try:
        facts, split_flags, gsu_fee_split = gsu_split.split_gsu_fee(facts, plan, config, gsu_monitoring, gsu_history)
    except Exception as exc:
        log.warning("GSU fee split skipped: %s", exc)
        split_flags, gsu_fee_split = [f"The GSU fee could not be split by model ({type(exc).__name__}: {exc}); it is shown as one line. The total is unchanged."], None
    facts = enrich(facts, config)
    included = facts[facts["bucket"] != BUCKET_EXCLUDED].copy()
    main = included[included["project_id"] == config.main_project].copy()

    completeness = extras.completeness or {}
    provisional = completeness.get("status") == "Provisional"

    management = build_management(included, plan, config)
    headline = _headline(included, plan)
    biggest = changes.biggest_changes(management, plan, config)
    anomaly_frame = anomalies.detect(included, plan, config)

    team_sheet, multi_teams = _team_view(main, plan)
    quality_sheet, quality_flags = _label_quality(main, included, plan, config, normalizer_merges or {}, multi_teams)

    label_checks = new_labels.compute(included, plan, config)
    token_sheet, token_email, token_flags = tokens.build_sheet(included, plan, config)
    gsu_result = None
    if config.gsu.enabled:
        try:
            gsu_result = gsu.analyse(extras.gsu, included, plan, config, gsu_history, gsu_fee_split)
        except Exception as exc:
            log.warning("GSU analysis failed: %s", exc, exc_info=True)
            gsu_result = gsu._empty_result(f"the analysis stopped with an error ({type(exc).__name__}: {exc}); the rest of the report is unaffected")
    data_check = data_check_result(included, plan, config)
    tieout_gap = _tieout_difference(included, plan, config, extras)

    flags: list[str] = list(extras.config_warnings)
    if data_check is not None and data_check["failed"]:
        flags.append(data_check["message"])
    if provisional:
        flags.append(f"Figures are provisional: {completeness.get('detail', 'the report day looks incomplete')}.")
    if tieout_gap is not None and abs(tieout_gap) > config.thresholds.tieout_max_difference:
        flags.append(
            f"The report total for {plan.main_period.label} differs from the billing console basis by {format_inr(tieout_gap)}, "
            f"more than the {format_inr(config.thresholds.tieout_max_difference)} threshold; see the Reconciliation sheet."
        )
    try:
        field_check = export_fields.check(
            extras.export_fields, history.export_fields if history is not None else None, plan.run_date, extras.export_fields_error
        )
    except Exception as exc:
        log.warning("Billing export column check skipped: %s", exc)
        field_check = export_fields.FieldCheck()
    flags.extend(field_check.flags)
    flags.extend(split_flags)
    if gsu_result is not None:
        flags.extend(gsu_result.flags)
    flags.extend(token_flags)
    flags.extend(new_labels.flags(label_checks))
    flags.extend(quality_flags)
    main_total = _sum(main, plan.main_period)
    unlabelled_total = _sum(included[included["bucket"] == BUCKET_UNLABELLED], plan.main_period)
    if abs(main_total) >= ZERO:
        flags.append(
            f"UNLABELLED is {format_inr(unlabelled_total)} in {plan.main_period.label}, "
            f"{unlabelled_total / main_total:.1%} of {config.main_project} cost."
        )

    summary = build_summary(included, plan, config, headline, completeness, flags, generated_at)
    sheets = [
        _portfolio_service(included, plan),
        _portfolio_sku(included, plan, config),
        _hierarchy(main, plan, config),
        _env_view(main, plan),
        team_sheet,
        _projects(included, plan, config),
        _label_detail(included, plan, config),
        _genai(included, plan, config),
        token_sheet,
        *(gsu_result.sheets if gsu_result is not None else []),
        _independent(main, plan),
        _daily_trend(included, plan),
        _movers(included, plan, config, biggest, anomaly_frame),
        _unlabelled(main, plan, config, extras),
        quality_sheet,
        *([new_labels.build_sheet(label_checks, plan, config)] if label_checks else []),
        _reconciliation(facts, included, plan, config, extras, history, completeness, field_check.block),
        _allocation_audit(included, plan),
        _data_sheet(facts, plan, config),
    ]
    subject, stem = _subject(plan, config, provisional, bool(data_check and data_check["failed"]))
    grand_totals = {p.label: _sum(included, p) for p in plan.periods}
    return Report(
        plan=plan,
        config=config,
        management=management,
        summary=summary,
        sheets=sheets,
        flags=flags,
        headline=headline,
        completeness=completeness,
        provisional=provisional,
        generated_at=generated_at,
        daily_totals=_daily_totals(included),
        grand_totals=grand_totals,
        subject=subject,
        file_stem=stem,
        extra={
            "new_labels": label_checks,
            "tokens_email": token_email,
            "gsu": gsu_result,
            "biggest_changes": biggest,
            "anomalies": anomaly_frame,
            "data_check": data_check,
            "export_fields": field_check,
        },
    )
