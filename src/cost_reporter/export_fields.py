from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, timedelta

import pandas as pd

from .model import Block

IDENTITY_PATTERN = re.compile(r"service_?account|principal|api_?key|identity|credential|caller|authenticat", re.IGNORECASE)
IGNORED_PATHS = {"billing_account_id"}
FLAG_DAYS = 7

KNOWN_TOP_LEVEL = {
    "billing_account_id",
    "service",
    "sku",
    "usage_start_time",
    "usage_end_time",
    "project",
    "labels",
    "system_labels",
    "location",
    "resource",
    "tags",
    "price",
    "subscription",
    "transaction_type",
    "seller_name",
    "export_time",
    "cost",
    "currency",
    "currency_conversion_rate",
    "usage",
    "credits",
    "invoice",
    "cost_type",
    "adjustment_info",
    "cost_at_list",
    "cost_at_effective_price_default",
    "cost_at_list_consumption_model",
    "consumption_model",
}


@dataclass
class FieldCheck:
    flags: list[str] = field(default_factory=list)
    block: Block | None = None
    new_fields: pd.DataFrame = field(default_factory=lambda: pd.DataFrame(columns=["field_path", "data_type"]))
    identity_fields: list[str] = field(default_factory=list)


def _identity(path: str) -> bool:
    return path not in IGNORED_PATHS and bool(IDENTITY_PATTERN.search(path))


def check(current: pd.DataFrame | None, known: pd.DataFrame | None, run_date: date, error: str | None = None) -> FieldCheck:
    result = FieldCheck()
    if current is None or len(current) == 0:
        detail = error or "the column list of the billing export could not be read"
        result.block = Block(pd.DataFrame({"Status": [f"Not checked: {detail}."]}), title="Billing export columns")
        return result
    fields = current[["field_path", "data_type"]].copy()
    fields["field_path"] = fields["field_path"].astype(str)
    fields["data_type"] = fields["data_type"].astype(str)
    fields = fields.drop_duplicates("field_path").sort_values("field_path").reset_index(drop=True)

    result.identity_fields = [path for path in fields["field_path"] if _identity(path)]
    if result.identity_fields:
        result.flags.append(
            "The billing export now has column(s) that look like service account or API key attribution: "
            f"{', '.join(result.identity_fields[:10])}. Cost by service account and API key can now be added to the report."
        )

    rows = []
    if known is not None:
        known_paths = set(known["field_path"].astype(str)) if len(known) else set()
        first_seen = (
            dict(zip(known["field_path"].astype(str), pd.to_datetime(known["first_seen"]).dt.date))
            if len(known) and "first_seen" in known.columns
            else {}
        )
        baseline = min(first_seen.values()) if first_seen else None
        result.new_fields = fields[~fields["field_path"].isin(known_paths)].reset_index(drop=True)
        recent = []
        if known_paths:
            for path in result.new_fields["field_path"]:
                recent.append((path, run_date))
            for path, seen in first_seen.items():
                if baseline is not None and seen > baseline and seen >= run_date - timedelta(days=FLAG_DAYS - 1) and path in set(fields["field_path"]):
                    recent.append((path, seen))
        basis = "compared with the columns recorded by earlier runs"
    else:
        top_level = fields["field_path"].str.split(".").str[0]
        unknown = fields[~top_level.isin(KNOWN_TOP_LEVEL)]
        result.new_fields = unknown.reset_index(drop=True)
        recent = [(path, None) for path in unknown["field_path"]]
        basis = "compared with the columns this report knows (no run history)"

    recent = sorted(dict(recent).items())
    if recent:
        names = ", ".join(path for path, _ in recent[:15]) + (f" and {len(recent) - 15} more" if len(recent) > 15 else "")
        result.flags.append(f"New column(s) in the billing export ({basis}): {names}.")
    types = dict(zip(fields["field_path"], fields["data_type"]))
    for path, seen in recent:
        rows.append({"Column": path, "Type": types.get(path, ""), "First seen": seen, "Service account or API key": "Yes" if _identity(path) else ""})
    for path in result.identity_fields:
        if path not in dict(recent):
            rows.append({"Column": path, "Type": types.get(path, ""), "First seen": None, "Service account or API key": "Yes"})
    table = pd.DataFrame(rows, columns=["Column", "Type", "First seen", "Service account or API key"])
    if table.empty:
        table = pd.DataFrame({"Status": [f"No new columns ({basis}); {len(fields)} columns checked. No service account or API key columns yet."]})
    result.block = Block(
        table,
        title="Billing export columns",
        note=(
            "Each run reads the column list of the billing export. A new column is flagged for a week after it first appears. "
            "Columns that look like service account or API key attribution are flagged on every run until the report uses them."
        ),
        dates=["First seen"] if "First seen" in table.columns else [],
    )
    return result
