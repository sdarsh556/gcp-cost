from __future__ import annotations

import re

import numpy as np
import pandas as pd

from .config import AppConfig
from .genai import parse_model

BUCKET_CENTRAL = "Central"
BUCKET_PORTFOLIO = "Portfolio"
BUCKET_UNLABELLED = "Unlabelled"
BUCKET_UNMAPPED = "Unmapped project"
BUCKET_EXCLUDED = "Excluded"
BUCKET_ORDER = [BUCKET_CENTRAL, BUCKET_PORTFOLIO, BUCKET_UNLABELLED, BUCKET_UNMAPPED, BUCKET_EXCLUDED]

UNLABELLED_NAME = "UNLABELLED"
UNMAPPED_NAME = "UNMAPPED PROJECTS"
CENTRAL_NAME = "Central"
NO_PORTFOLIO = "No Portfolio"

METHOD_CENTRAL = "central_rule"
METHOD_PROJECT = "project_owner"
METHOD_LABEL = "label"
METHOD_REASSIGN = "unlabelled_reassignment"
METHOD_UNLABELLED = "unlabelled"
METHOD_UNMAPPED = "unmapped_project"
METHOD_EXCLUDED = "excluded_cost_type"
METHOD_SPLIT = "unlabelled_split"
METHOD_DEFAULT = "unlabelled_default_owner"
METHOD_CENTRAL_UNIT = "central_rule_by_unit"
GSU_RULE_ID = "gsu"
_GSU_SERVICE = re.compile(r"vertex|agent|gemini|generative|ai platform", re.IGNORECASE)
_GSU_SKU = re.compile(r"throughput|scale unit|\bgsu\b", re.IGNORECASE)

SPLIT_OWNER = "__split__"
SCALED_COLUMNS = ("amount", "cost", "cost_eff_default", "cost_at_list", "credits", "usage_amount")

KEY_COLUMNS = ["project_id", "service", "sku_id", "sku", "cost_type", "_portfolio_key"]
DECISION_COLUMNS = ["bucket", "owner_id", "owner", "line_item", "method", "rule_id"]


class AttributionError(RuntimeError):
    pass


def decide(config: AppConfig, project_id: str, service: str, sku_id: str, sku: str, cost_type: str, portfolio: str) -> tuple:
    service = service or "(unknown service)"
    if (cost_type or "regular").strip().lower() != "regular":
        return (BUCKET_EXCLUDED, "excluded", "Excluded", service, METHOD_EXCLUDED, cost_type)

    is_main = project_id == config.main_project
    labelled = bool(portfolio) and is_main

    for rule in config.central_rules:
        if labelled and not rule.include_labelled:
            continue
        if rule.matcher.matches(project_id, service, sku_id, sku, config.main_project):
            line = rule.line_item
            if "{model}" in line:
                model = parse_model(sku)
                line = line.replace("{model}", model).strip() if model else rule.fallback_line_item
            return (BUCKET_CENTRAL, "central", CENTRAL_NAME, line, METHOD_CENTRAL, rule.id)

    if project_id and not is_main and project_id in config.project_owners:
        owner_id = config.project_owners[project_id]
        line = config.project_display.get(project_id, project_id)
        return (BUCKET_PORTFOLIO, owner_id, config.owner_display(owner_id), line, METHOD_PROJECT, project_id)

    if is_main:
        if labelled:
            line = service
            for rule in config.line_item_rules:
                if rule.matcher.matches(project_id, service, sku_id, sku, config.main_project):
                    line = rule.line_item
                    break
            return (BUCKET_PORTFOLIO, portfolio, config.owner_display(portfolio), line, METHOD_LABEL, "")
        for rule in config.split_rules:
            if rule.matcher.matches(project_id, service, sku_id, sku, config.main_project):
                owners = ", ".join(config.owner_display(owner) for owner, _ in rule.shares)
                return (BUCKET_PORTFOLIO, SPLIT_OWNER, f"Split: {owners}", rule.line_item or service, METHOD_SPLIT, rule.id)
        for rule in config.reassign_rules:
            if rule.matcher.matches(project_id, service, sku_id, sku, config.main_project):
                return (BUCKET_PORTFOLIO, rule.owner_id, config.owner_display(rule.owner_id), rule.line_item or service, METHOD_REASSIGN, rule.id)
        return (BUCKET_UNLABELLED, "unlabelled", UNLABELLED_NAME, service, METHOD_UNLABELLED, "")

    line = project_id if project_id else f"(no project) {service}"
    return (BUCKET_UNMAPPED, "unmapped", UNMAPPED_NAME, line, METHOD_UNMAPPED, project_id)


def attribute(df: pd.DataFrame, config: AppConfig) -> pd.DataFrame:
    out = df.drop(columns=[c for c in DECISION_COLUMNS + ["owner_label"] if c in df.columns]).copy()
    out["_portfolio_key"] = out["lp_portfolio"].fillna("").astype(str)
    unique = out[KEY_COLUMNS].drop_duplicates().reset_index(drop=True)
    decisions = [decide(config, *row) for row in unique.itertuples(index=False, name=None)]
    decision_frame = pd.DataFrame(decisions, columns=DECISION_COLUMNS)
    table = pd.concat([unique, decision_frame], axis=1)
    out = out.merge(table, on=KEY_COLUMNS, how="left").drop(columns=["_portfolio_key"])
    out = _detect_gsu_fee_by_unit(out, config)
    out = _expand_splits(out, config)
    out = _apply_default_owner(out, config)
    out["owner_label"] = np.where(out["bucket"] == BUCKET_CENTRAL, out["line_item"], out["owner"])
    validate_attribution(out)
    return out


def _detect_gsu_fee_by_unit(df: pd.DataFrame, config: AppConfig) -> pd.DataFrame:
    if "usage_unit" not in df.columns or "pricing_unit" not in df.columns or df.empty:
        return df
    unit = df["usage_unit"].fillna("").astype(str).str.strip().str.lower()
    pricing = df["pricing_unit"].fillna("").astype(str).str.strip().str.lower()
    service = df["service"].fillna("").astype(str)
    sku = df["sku"].fillna("").astype(str)
    project = config.gsu.project or config.main_project
    looks_like_fee = (
        (df["project_id"] == project)
        & df["bucket"].isin([BUCKET_UNLABELLED, BUCKET_PORTFOLIO])
        & (df["method"] != METHOD_LABEL)
        & unit.isin(["seconds", "second", "s"])
        & pricing.str.startswith("month")
        & (service.str.contains(_GSU_SERVICE) | service.str.lower().isin(config.genai_services) | sku.str.contains(_GSU_SKU))
    )
    if not looks_like_fee.any():
        return df
    rule = next((r for r in config.central_rules if r.id == GSU_RULE_ID), None)
    line = rule.fallback_line_item if rule is not None else "GSU"
    df = df.copy()
    df.loc[looks_like_fee, "bucket"] = BUCKET_CENTRAL
    df.loc[looks_like_fee, "owner_id"] = "central"
    df.loc[looks_like_fee, "owner"] = CENTRAL_NAME
    df.loc[looks_like_fee, "line_item"] = line
    df.loc[looks_like_fee, "method"] = METHOD_CENTRAL_UNIT
    df.loc[looks_like_fee, "rule_id"] = GSU_RULE_ID
    return df


def _expand_splits(df: pd.DataFrame, config: AppConfig) -> pd.DataFrame:
    mask = df["method"] == METHOD_SPLIT
    if not mask.any():
        return df
    rules = {rule.id: rule for rule in config.split_rules}
    shares_per_row = [rules[rule_id].shares if is_split else ((None, 1.0),) for is_split, rule_id in zip(mask, df["rule_id"])]
    repeats = [len(shares) for shares in shares_per_row]
    out = df.loc[df.index.repeat(repeats)].reset_index(drop=True)
    flat = [pair for shares in shares_per_row for pair in shares]
    factors = np.array([share for _, share in flat], dtype=float)
    for column in SCALED_COLUMNS:
        if column in out.columns:
            out[column] = out[column].to_numpy(dtype=float) * factors
    owners = [owner for owner, _ in flat]
    split_mask = np.array([owner is not None for owner in owners])
    out.loc[split_mask, "owner_id"] = [owner for owner in owners if owner is not None]
    out.loc[split_mask, "owner"] = [config.owner_display(owner) for owner in owners if owner is not None]
    return out


def _apply_default_owner(df: pd.DataFrame, config: AppConfig) -> pd.DataFrame:
    rule = config.default_owner
    if rule is None:
        return df
    service_key = df["service"].fillna("").str.strip().str.lower()
    candidates = (df["bucket"] == BUCKET_UNLABELLED) & (df["project_id"] == config.main_project) & ~service_key.isin(rule.exclude_services)
    if not candidates.any():
        return df
    if rule.only_existing_services:
        owned = (
            (df["owner_id"] == rule.owner_id)
            & (df["project_id"] == config.main_project)
            & df["method"].isin([METHOD_LABEL, METHOD_REASSIGN, METHOD_SPLIT])
            & (df["amount"].abs() > 0)
        )
        existing = set(service_key[owned])
        candidates &= service_key.isin(existing)
    if not candidates.any():
        return df
    df = df.copy()
    df.loc[candidates, "bucket"] = BUCKET_PORTFOLIO
    df.loc[candidates, "owner_id"] = rule.owner_id
    df.loc[candidates, "owner"] = config.owner_display(rule.owner_id)
    df.loc[candidates, "line_item"] = df.loc[candidates, "service"]
    df.loc[candidates, "method"] = METHOD_DEFAULT
    df.loc[candidates, "rule_id"] = "default_owner"
    return df


def validate_attribution(df: pd.DataFrame) -> None:
    if df["bucket"].isna().any():
        raise AttributionError(f"{int(df['bucket'].isna().sum())} rows were not attributed")
    included = df[df["bucket"] != BUCKET_EXCLUDED]
    if included["owner"].isna().any() or (included["line_item"].astype(str).str.len() == 0).any():
        raise AttributionError("Some attributed rows have no owner or line item")
    regular = df[df["cost_type"].str.lower() == "regular"]["amount"].sum()
    attributed = included["amount"].sum()
    if abs(regular - attributed) > 0.01:
        raise AttributionError(f"Attributed total {attributed:.2f} does not equal regular usage total {regular:.2f}")
