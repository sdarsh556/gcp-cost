from __future__ import annotations

from datetime import date, timedelta

from .config import AppConfig

LABELS_JSON = (
    "TO_JSON_STRING(ARRAY(SELECT AS STRUCT l.key AS key, l.value AS value "
    "FROM UNNEST(labels) AS l ORDER BY l.key, l.value))"
)
NORMALIZED_KEY = "REGEXP_REPLACE(REGEXP_REPLACE(LOWER(TRIM(l.key)), r'[^a-z0-9]+', '_'), r'^_+|_+$', '')"
CREDITS = "IFNULL((SELECT SUM(c.amount) FROM UNNEST(credits) AS c), 0)"
COST = "IFNULL(cost, 0)"
COST_EFF = "IFNULL(cost_at_effective_price_default, IFNULL(cost, 0))"
COST_LIST = "IFNULL(cost_at_list, IFNULL(cost, 0))"


def _table(config: AppConfig) -> str:
    return f"`{config.billing_table}`"


def _where(config: AppConfig, tz_param: str = "@tz") -> str:
    clauses = []
    if config.partition_filter:
        clauses.append("_PARTITIONTIME >= TIMESTAMP(@partition_start)")
    clauses.append(f"usage_start_time >= TIMESTAMP(@start_date, {tz_param})")
    clauses.append(f"usage_start_time < TIMESTAMP(DATE_ADD(@end_date, INTERVAL 1 DAY), {tz_param})")
    return "\n  AND ".join(clauses)


def window_params(config: AppConfig, start: date, end: date, tz: str | None = None) -> dict:
    return {
        "start_date": start,
        "end_date": end,
        "tz": tz or config.timezone,
        "partition_start": start - timedelta(days=config.partition_buffer_days),
    }


def extract_costs(config: AppConfig) -> str:
    return f"""
WITH base AS (
  SELECT
    DATE(usage_start_time, @tz) AS usage_date,
    IFNULL(project.id, '') AS project_id,
    IFNULL(project.name, '') AS project_name,
    IFNULL(service.description, '') AS service,
    IFNULL(sku.id, '') AS sku_id,
    IFNULL(sku.description, '') AS sku,
    IFNULL(cost_type, 'regular') AS cost_type,
    {LABELS_JSON} AS labels_json,
    IFNULL(usage.unit, '') AS usage_unit,
    IFNULL(usage.pricing_unit, '') AS pricing_unit,
    IFNULL(usage.amount, 0) AS usage_amount,
    {COST} AS cost,
    {COST_EFF} AS cost_eff_default,
    {COST_LIST} AS cost_at_list,
    {CREDITS} AS credits,
    export_time
  FROM {_table(config)}
  WHERE {_where(config)}
)
SELECT
  usage_date,
  project_id,
  ANY_VALUE(project_name) AS project_name,
  service,
  sku_id,
  sku,
  cost_type,
  labels_json,
  usage_unit,
  pricing_unit,
  SUM(usage_amount) AS usage_amount,
  SUM(cost) AS cost,
  SUM(cost_eff_default) AS cost_eff_default,
  SUM(cost_at_list) AS cost_at_list,
  SUM(credits) AS credits,
  COUNT(*) AS row_count,
  MAX(export_time) AS max_export_time
FROM base
GROUP BY usage_date, project_id, service, sku_id, sku, cost_type, labels_json, usage_unit, pricing_unit
"""


def hourly_model_usage(config: AppConfig) -> str:
    return f"""
WITH base AS (
  SELECT
    TIMESTAMP_TRUNC(usage_start_time, HOUR) AS usage_hour,
    IFNULL(location.region, '') AS region,
    IFNULL(sku.id, '') AS sku_id,
    IFNULL(sku.description, '') AS sku,
    IFNULL(usage.unit, '') AS usage_unit,
    IFNULL(usage.pricing_unit, '') AS pricing_unit,
    {LABELS_JSON} AS labels_json,
    IFNULL(usage.amount, 0) AS usage_amount,
    {COST} AS cost,
    {COST_EFF} AS cost_eff_default,
    {COST_LIST} AS cost_at_list
  FROM {_table(config)}
  WHERE {_where(config)}
    AND project.id = @gsu_project
    AND IFNULL(cost_type, 'regular') = 'regular'
    AND LOWER(IFNULL(service.description, '')) IN UNNEST(@genai_services)
    AND LOWER(IFNULL(sku.description, '')) LIKE @sku_like
)
SELECT
  usage_hour,
  region,
  sku_id,
  sku,
  usage_unit,
  pricing_unit,
  labels_json,
  SUM(usage_amount) AS usage_amount,
  SUM(cost) AS cost,
  SUM(cost_eff_default) AS cost_eff_default,
  SUM(cost_at_list) AS cost_at_list
FROM base
GROUP BY usage_hour, region, sku_id, sku, usage_unit, pricing_unit, labels_json
"""


def export_fields(config: AppConfig) -> str:
    project, dataset, _ = config.billing_table.split(".")
    return f"""
SELECT field_path, data_type
FROM `{project}.{dataset}.INFORMATION_SCHEMA.COLUMN_FIELD_PATHS`
WHERE table_name = @table_name
ORDER BY field_path
"""


def unlabelled_resources(config: AppConfig) -> str:
    limit = max(1, int(config.unlabelled_resource_limit))
    return f"""
WITH base AS (
  SELECT
    IFNULL(resource.name, '') AS resource_name,
    IFNULL(resource.global_name, '') AS resource_global_name,
    IFNULL(service.description, '') AS service,
    IFNULL(sku.id, '') AS sku_id,
    IFNULL(sku.description, '') AS sku,
    {LABELS_JSON} AS labels_json,
    {COST} AS cost,
    {COST_EFF} AS cost_eff_default,
    {COST_LIST} AS cost_at_list
  FROM {_table(config)}
  WHERE {_where(config)}
    AND project.id = @main_project
    AND IFNULL(cost_type, 'regular') = 'regular'
    AND NOT EXISTS (
      SELECT 1 FROM UNNEST(labels) AS l
      WHERE {NORMALIZED_KEY} IN UNNEST(@portfolio_keys)
        AND TRIM(IFNULL(l.value, '')) != ''
    )
)
SELECT
  resource_name,
  ANY_VALUE(resource_global_name) AS resource_global_name,
  service,
  sku_id,
  sku,
  labels_json,
  SUM(cost) AS cost,
  SUM(cost_eff_default) AS cost_eff_default,
  SUM(cost_at_list) AS cost_at_list
FROM base
GROUP BY 1, 3, 4, 5, 6
ORDER BY 8 DESC
LIMIT {limit}
"""


def pacific_daily(config: AppConfig) -> str:
    return f"""
SELECT
  DATE(usage_start_time, @tz) AS usage_date,
  IFNULL(cost_type, 'regular') AS cost_type,
  SUM({COST}) AS cost,
  SUM({COST_EFF}) AS cost_eff_default,
  SUM({COST_LIST}) AS cost_at_list,
  SUM({CREDITS}) AS credits
FROM {_table(config)}
WHERE {_where(config)}
GROUP BY 1, 2
"""


def completeness(config: AppConfig) -> str:
    return f"""
SELECT
  COUNT(DISTINCT TIMESTAMP_TRUNC(usage_start_time, HOUR)) AS hours_present,
  MAX(export_time) AS max_export_time,
  SUM({COST_EFF}) AS cost_eff_default
FROM {_table(config)}
WHERE {_where(config)}
"""


def discovery_queries(config: AppConfig) -> dict[str, str]:
    table = _table(config)
    where = _where(config)
    project, dataset, table_name = config.billing_table.split(".")
    return {
        "projects": f"""
SELECT
  IFNULL(project.id, '') AS project_id,
  ANY_VALUE(IFNULL(project.name, '')) AS project_name,
  SUM({COST_EFF}) AS cost_eff_default,
  SUM({COST}) AS cost,
  COUNT(*) AS row_count
FROM {table}
WHERE {where}
GROUP BY 1
ORDER BY 3 DESC
""",
        "service_by_project": f"""
SELECT
  IFNULL(project.id, '') AS project_id,
  IFNULL(service.description, '') AS service,
  SUM({COST_EFF}) AS cost_eff_default
FROM {table}
WHERE {where}
GROUP BY 1, 2
ORDER BY 1, 3 DESC
""",
        "label_keys": f"""
SELECT
  IF(project.id = @main_project, 'main project', 'other projects') AS scope,
  l.key AS raw_key,
  COUNT(*) AS row_count,
  COUNT(DISTINCT l.value) AS distinct_values,
  SUM({COST_EFF}) AS cost_eff_default,
  ARRAY_TO_STRING(ARRAY_AGG(DISTINCT IFNULL(l.value, '') LIMIT 15), ' | ') AS sample_values
FROM {table}, UNNEST(labels) AS l
WHERE {where}
GROUP BY 1, 2
ORDER BY 5 DESC
""",
        "portfolio_values": f"""
SELECT
  l.key AS raw_key,
  IFNULL(l.value, '') AS raw_value,
  COUNT(*) AS row_count,
  SUM({COST_EFF}) AS cost_eff_default
FROM {table}, UNNEST(labels) AS l
WHERE {where}
  AND project.id = @main_project
  AND {NORMALIZED_KEY} IN UNNEST(@portfolio_keys)
GROUP BY 1, 2
ORDER BY 4 DESC
""",
        "main_unlabelled_skus": f"""
SELECT
  IFNULL(service.description, '') AS service,
  IFNULL(sku.id, '') AS sku_id,
  IFNULL(sku.description, '') AS sku,
  IFNULL(usage.unit, '') AS usage_unit,
  SUM(IFNULL(usage.amount, 0)) AS usage_amount,
  SUM({COST_EFF}) AS cost_eff_default,
  SUM({COST}) AS cost
FROM {table}
WHERE {where}
  AND project.id = @main_project
  AND IFNULL(cost_type, 'regular') = 'regular'
  AND NOT EXISTS (
    SELECT 1 FROM UNNEST(labels) AS l
    WHERE {NORMALIZED_KEY} IN UNNEST(@portfolio_keys)
      AND TRIM(IFNULL(l.value, '')) != ''
  )
GROUP BY 1, 2, 3, 4
ORDER BY 6 DESC
""",
        "cost_measures": f"""
SELECT
  IFNULL(service.description, '') AS service,
  IFNULL(cost_type, 'regular') AS cost_type,
  SUM({COST}) AS cost,
  SUM({COST_EFF}) AS cost_at_effective_price_default,
  SUM({COST_LIST}) AS cost_at_list,
  SUM({CREDITS}) AS credits
FROM {table}
WHERE {where}
GROUP BY 1, 2
ORDER BY 4 DESC
""",
        "consumption_models": f"""
SELECT
  IFNULL(service.description, '') AS service,
  IFNULL(consumption_model.description, '') AS consumption_model,
  SUM({COST}) AS cost,
  SUM({COST_EFF}) AS cost_at_effective_price_default,
  SUM({COST_LIST}) AS cost_at_list,
  COUNT(*) AS row_count
FROM {table}
WHERE {where}
GROUP BY 1, 2
ORDER BY 3 DESC
""",
        "genai_skus": f"""
SELECT
  IFNULL(project.id, '') AS project_id,
  IFNULL(service.description, '') AS service,
  IFNULL(sku.id, '') AS sku_id,
  IFNULL(sku.description, '') AS sku,
  IFNULL(usage.unit, '') AS usage_unit,
  IFNULL(usage.pricing_unit, '') AS pricing_unit,
  SUM(IFNULL(usage.amount, 0)) AS usage_amount,
  SUM(IFNULL(usage.amount_in_pricing_units, 0)) AS amount_in_pricing_units,
  SUM({COST_EFF}) AS cost_eff_default
FROM {table}
WHERE {where}
  AND LOWER(IFNULL(service.description, '')) IN UNNEST(@genai_services)
GROUP BY 1, 2, 3, 4, 5, 6
ORDER BY 9 DESC
""",
        "cost_types": f"""
SELECT
  IFNULL(cost_type, 'regular') AS cost_type,
  IFNULL(project.id, '') AS project_id,
  IFNULL(service.description, '') AS service,
  SUM({COST}) AS cost,
  SUM({COST_EFF}) AS cost_at_effective_price_default
FROM {table}
WHERE {where}
GROUP BY 1, 2, 3
ORDER BY 1, 4 DESC
""",
        "schema": f"""
SELECT column_name, data_type, is_partitioning_column
FROM `{project}.{dataset}.INFORMATION_SCHEMA.COLUMNS`
WHERE table_name = @table_name
ORDER BY ordinal_position
""",
    }
