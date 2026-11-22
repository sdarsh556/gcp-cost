from __future__ import annotations

import logging
from datetime import date
from pathlib import Path

import pandas as pd

from . import queries
from .attribute import decide
from .config import AppConfig
from .genai import classify_token_type, parse_model
from .model import Block, Sheet
from .normalize import INDEPENDENT, LabelNormalizer, suggest_key_alias, suggest_portfolio_aliases
from .text import normalize_token

log = logging.getLogger(__name__)

README_ROWS = [
    ("Projects", "Every project with cost in the period and how it is handled today. Unmapped projects need an owner in project_owners.yaml."),
    ("Service by Project", "Service-wise cost per project. Use it to confirm owners, for example the logmon projects."),
    ("Label Keys", "Every raw label key, how it is normalized and whether it is treated as a portfolio attribute or an independent label."),
    ("Portfolio Values", "Raw portfolio values in the main project and the canonical portfolio they merge into."),
    ("Main Unlabelled SKUs", "Cost in the main project without a portfolio label, by SKU, and the rule that would assign it. Confirm the GSU, Gemini Enterprise and Vector Search rows here."),
    ("Cost Measures", "cost, cost_at_effective_price_default, cost_at_list and credits by service. Differences between the first two need review."),
    ("Consumption Models", "Cost by consumption model. Anything other than Default explains a difference between cost and cost_at_effective_price_default."),
    ("GenAI SKUs", "Vertex AI and Gemini SKUs with usage units, the parsed model and token type."),
    ("Cost Types", "Regular, tax, adjustment and rounding rows. Only regular rows are reported."),
    ("Schema", "Columns of the billing export table and which column partitions it."),
]


def _safe(runner, name: str, sql: str, params: dict) -> tuple[pd.DataFrame | None, str | None]:
    try:
        return runner.query_df(f"discovery_{name}", sql, params), None
    except Exception as exc:
        log.warning("Discovery query %s failed: %s", name, exc)
        return None, f"{type(exc).__name__}: {exc}"


def _error_block(name: str, error: str) -> Block:
    return Block(pd.DataFrame({"Error": [error]}), title=f"{name} could not be produced", note="Send this message back so the query can be adjusted.")


def run_discovery(config: AppConfig, runner, start: date, end: date, output_dir: Path) -> tuple[Path, Path]:
    from .excel import write_sheets

    normalizer = LabelNormalizer(config)
    params = queries.window_params(config, start, end)
    params.update(
        {
            "main_project": config.main_project,
            "portfolio_keys": portfolio_key_aliases(config),
            "genai_services": config.genai_services,
            "table_name": config.billing_table.split(".")[2],
        }
    )
    sql = queries.discovery_queries(config)
    results = {name: _safe(runner, name, statement, params) for name, statement in sql.items()}
    period = f"{start:%d %b %Y} to {end:%d %b %Y} ({config.timezone} days)"
    sheets: list[Sheet] = []

    readme = pd.DataFrame(README_ROWS, columns=["Sheet", "Purpose"])
    sheets.append(Sheet("README", [Block(readme, title=f"Discovery for {period}", note=f"Billing table: {config.billing_table}")]))

    projects, error = results["projects"]
    draft_rows: list[tuple[str, str]] = []
    if projects is not None:
        projects = projects.copy()
        projects["handling"] = projects["project_id"].map(config.project_mode)
        projects["owner"] = projects["project_id"].map(lambda p: config.owner_display(config.project_owners.get(p)))
        projects["display_name"] = projects["project_id"].map(lambda p: config.project_display.get(p, ""))
        for record in projects.to_dict("records"):
            pid = record["project_id"]
            if not pid or pid == config.main_project:
                continue
            draft_rows.append((pid, record["owner"] or ""))
        sheets.append(
            Sheet(
                "Projects",
                [Block(projects, title="Projects", money=["cost_eff_default", "cost"], integers=["row_count"])],
            )
        )
    else:
        sheets.append(Sheet("Projects", [_error_block("Projects", error)]))

    frame, error = results["service_by_project"]
    if frame is not None:
        frame = frame.copy()
        frame["owner"] = frame["project_id"].map(
            lambda p: "Label-driven" if p == config.main_project else config.owner_display(config.project_owners.get(p)) or "Unmapped"
        )
        sheets.append(Sheet("Service by Project", [Block(frame, money=["cost_eff_default"])]))
    else:
        sheets.append(Sheet("Service by Project", [_error_block("Service by Project", error)]))

    frame, error = results["label_keys"]
    if frame is not None:
        frame = frame.copy()
        info = frame["raw_key"].map(normalizer.key_info)
        frame["normalized_key"] = info.map(lambda i: i[1])
        frame["treated_as"] = info.map(lambda i: i[0])
        frame["suggested_alias"] = [
            (suggest_key_alias(token, config.key_aliases) or "") if treated == INDEPENDENT else ""
            for token, treated in zip(frame["normalized_key"], frame["treated_as"])
        ]
        sheets.append(Sheet("Label Keys", [Block(frame, money=["cost_eff_default"], integers=["row_count", "distinct_values"])]))
    else:
        sheets.append(Sheet("Label Keys", [_error_block("Label Keys", error)]))

    frame, error = results["portfolio_values"]
    if frame is not None:
        frame = frame.copy()
        frame["canonical_id"] = frame["raw_value"].map(lambda v: normalizer.portfolio_id(v) or "")
        known = config.known_portfolio_ids()
        frame["display_name"] = frame["canonical_id"].map(config.owner_display)
        frame["in_portfolios_yaml"] = frame["canonical_id"].map(lambda v: "Yes" if v in config.portfolio_display else "No")
        totals = frame.groupby("canonical_id")["cost_eff_default"].sum().to_dict()
        suggestions = {pid: target for pid, target, _ in suggest_portfolio_aliases(totals, known)}
        frame["possible_typo_of"] = frame["canonical_id"].map(lambda v: suggestions.get(v, ""))
        sheets.append(Sheet("Portfolio Values", [Block(frame, money=["cost_eff_default"], integers=["row_count"])]))
    else:
        sheets.append(Sheet("Portfolio Values", [_error_block("Portfolio Values", error)]))

    frame, error = results["main_unlabelled_skus"]
    if frame is not None:
        frame = frame.copy()
        assigned = []
        for record in frame.to_dict("records"):
            bucket, _, owner, line, method, rule_id = decide(
                config, config.main_project, record["service"], record["sku_id"], record["sku"], "regular", ""
            )
            target = line if bucket == "Central" else owner
            assigned.append((f"{bucket}: {target}", line, rule_id or method))
        frame["assigned_to"] = [a[0] for a in assigned]
        frame["line_item"] = [a[1] for a in assigned]
        frame["rule"] = [a[2] for a in assigned]
        frame["model"] = frame["sku"].map(lambda s: parse_model(s) or "")
        sheets.append(
            Sheet(
                "Main Unlabelled SKUs",
                [Block(frame, money=["cost_eff_default", "cost"], numbers=["usage_amount"], note="Rows assigned to UNLABELLED stay there in the report.")],
            )
        )
    else:
        sheets.append(Sheet("Main Unlabelled SKUs", [_error_block("Main Unlabelled SKUs", error)]))

    frame, error = results["cost_measures"]
    if frame is not None:
        frame = frame.copy()
        frame["effective_minus_cost"] = frame["cost_at_effective_price_default"] - frame["cost"]
        frame["list_minus_cost"] = frame["cost_at_list"] - frame["cost"]
        money = ["cost", "cost_at_effective_price_default", "cost_at_list", "credits", "effective_minus_cost", "list_minus_cost"]
        sheets.append(Sheet("Cost Measures", [Block(frame, money=money)]))
    else:
        sheets.append(Sheet("Cost Measures", [_error_block("Cost Measures", error)]))

    frame, error = results["consumption_models"]
    if frame is not None:
        sheets.append(Sheet("Consumption Models", [Block(frame, money=["cost", "cost_at_effective_price_default", "cost_at_list"], integers=["row_count"])]))
    else:
        sheets.append(Sheet("Consumption Models", [_error_block("Consumption Models", error)]))

    frame, error = results["genai_skus"]
    if frame is not None:
        frame = frame.copy()
        frame["model"] = frame["sku"].map(lambda s: parse_model(s) or "")
        frame["token_type"] = frame["sku"].map(lambda s: classify_token_type(s) or "")
        frame["counted_as_tokens"] = [
            "Yes" if token_type and str(unit).lower() in config.token_units else "No"
            for token_type, unit in zip(frame["token_type"], frame["usage_unit"])
        ]
        sheets.append(
            Sheet("GenAI SKUs", [Block(frame, money=["cost_eff_default"], numbers=["usage_amount", "amount_in_pricing_units"])])
        )
    else:
        sheets.append(Sheet("GenAI SKUs", [_error_block("GenAI SKUs", error)]))

    frame, error = results["cost_types"]
    if frame is not None:
        sheets.append(Sheet("Cost Types", [Block(frame, money=["cost", "cost_at_effective_price_default"])]))
    else:
        sheets.append(Sheet("Cost Types", [_error_block("Cost Types", error)]))

    frame, error = results["schema"]
    if frame is not None:
        sheets.append(Sheet("Schema", [Block(frame)]))
    else:
        sheets.append(Sheet("Schema", [_error_block("Schema", error)]))

    output_dir.mkdir(parents=True, exist_ok=True)
    workbook_path = output_dir / f"discovery_{start:%Y-%m-%d}_{end:%Y-%m-%d}.xlsx"
    write_sheets(workbook_path, sheets)

    draft_path = output_dir / "project_owners.draft.yaml"
    lines = []
    for pid, owner in draft_rows:
        value = owner if owner else '""'
        lines.append(f"{pid}: {value}")
    draft_path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    log.info("Discovery workbook written to %s", workbook_path)
    log.info("Draft project owner file written to %s", draft_path)
    return workbook_path, draft_path


def portfolio_key_aliases(config: AppConfig) -> list[str]:
    return sorted(normalize_token(k) for k, v in config.key_aliases.items() if v == "portfolio")
