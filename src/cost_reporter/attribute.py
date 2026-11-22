from __future__ import annotations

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
    out["owner_label"] = np.where(out["bucket"] == BUCKET_CENTRAL, out["line_item"], out["owner"])
    validate_attribution(out)
    return out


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
