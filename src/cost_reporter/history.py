from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

import pandas as pd

from .config import AppConfig

log = logging.getLogger(__name__)

RUN_LOG_SCHEMA = [
    ("run_id", "STRING"),
    ("run_date", "DATE"),
    ("report_type", "STRING"),
    ("report_day", "DATE"),
    ("status", "STRING"),
    ("grand_total", "FLOAT64"),
    ("email_sent", "BOOL"),
    ("workbook_uri", "STRING"),
    ("config_fingerprint", "STRING"),
    ("started_at", "TIMESTAMP"),
    ("finished_at", "TIMESTAMP"),
    ("message", "STRING"),
    ("day_timezone", "STRING"),
    ("trigger", "STRING"),
]

DAILY_TOTALS_SCHEMA = [
    ("run_id", "STRING"),
    ("run_date", "DATE"),
    ("usage_date", "DATE"),
    ("bucket", "STRING"),
    ("owner", "STRING"),
    ("line_item", "STRING"),
    ("amount", "FLOAT64"),
]


GSU_HOURS_SCHEMA = [
    ("run_id", "STRING"),
    ("run_date", "DATE"),
    ("hour", "TIMESTAMP"),
    ("gsu_limit", "FLOAT64"),
    ("capacity_units", "FLOAT64"),
    ("dedicated_units", "FLOAT64"),
    ("spillover_units", "FLOAT64"),
    ("shared_units", "FLOAT64"),
    ("model", "STRING"),
    ("location", "STRING"),
]

GSU_DAILY_SCHEMA = [
    ("run_id", "STRING"),
    ("run_date", "DATE"),
    ("recorded_at", "TIMESTAMP"),
    ("day_timezone", "STRING"),
    ("usage_date", "DATE"),
    ("model", "STRING"),
    ("location", "STRING"),
    ("gsus", "FLOAT64"),
    ("capacity_units", "FLOAT64"),
    ("dedicated_units", "FLOAT64"),
    ("spillover_units", "FLOAT64"),
    ("shared_units", "FLOAT64"),
    ("gsu_cost", "FLOAT64"),
    ("payg_cost", "FLOAT64"),
    ("tokens", "FLOAT64"),
    ("term", "STRING"),
]


EXPORT_FIELDS_SCHEMA = [
    ("run_id", "STRING"),
    ("run_date", "DATE"),
    ("first_seen", "DATE"),
    ("field_path", "STRING"),
    ("data_type", "STRING"),
]

EMAIL_LOG_SCHEMA = [
    ("run_id", "STRING"),
    ("run_date", "DATE"),
    ("report_type", "STRING"),
    ("email_kind", "STRING"),
    ("subject", "STRING"),
    ("recipients", "INT64"),
    ("sent_at", "TIMESTAMP"),
    ("trigger", "STRING"),
]

TRIGGER_SCHEDULED = "scheduled"
TRIGGER_MANUAL = "manual"


class HistoryDatasetMissing(RuntimeError):
    pass


@dataclass
class HistoryData:
    previous_run_date: date | None = None
    previous_daily: pd.DataFrame | None = None
    month_report_total: float | None = None
    month_report_run_date: date | None = None
    gsu_daily: pd.DataFrame | None = None
    export_fields: pd.DataFrame | None = None


class HistoryStore:
    def __init__(self, runner, config: AppConfig):
        from google.cloud import bigquery

        self._bigquery = bigquery
        self.runner = runner
        self.client = runner.client
        self.dataset = config.history.dataset
        self.location = config.history.location
        self.day_timezone = config.timezone
        self.gsu_history_days = int(config.gsu.history_days)

    @property
    def run_log(self) -> str:
        return f"{self.dataset}.run_log"

    @property
    def daily_totals(self) -> str:
        return f"{self.dataset}.daily_totals"

    def ensure(self) -> None:
        from google.api_core.exceptions import NotFound

        bq = self._bigquery
        try:
            self.client.get_dataset(self.dataset)
        except NotFound as exc:
            raise HistoryDatasetMissing(
                f"History dataset {self.dataset} does not exist. Create it, then grant the job's service account BigQuery Data Editor on it."
            ) from exc
        for table_id, schema in (
            (self.run_log, RUN_LOG_SCHEMA),
            (self.daily_totals, DAILY_TOTALS_SCHEMA),
            (self.gsu_hours, GSU_HOURS_SCHEMA),
            (self.gsu_daily, GSU_DAILY_SCHEMA),
            (self.export_fields, EXPORT_FIELDS_SCHEMA),
            (self.email_log, EMAIL_LOG_SCHEMA),
        ):
            table = bq.Table(table_id, schema=[bq.SchemaField(name, kind) for name, kind in schema])
            if table_id != self.run_log:
                table.time_partitioning = bq.TimePartitioning(field="run_date")
            self.client.create_table(table, exists_ok=True)
            self._add_missing_columns(table_id, schema)

    def _add_missing_columns(self, table_id: str, schema: list[tuple[str, str]]) -> None:
        bq = self._bigquery
        table = self.client.get_table(table_id)
        present = {field.name for field in table.schema}
        missing = [bq.SchemaField(name, kind) for name, kind in schema if name not in present]
        if missing:
            table.schema = list(table.schema) + missing
            self.client.update_table(table, ["schema"])
            log.info("Added column(s) %s to %s", ", ".join(f.name for f in missing), table_id)

    @property
    def gsu_daily(self) -> str:
        return f"{self.dataset}.gsu_daily"

    @property
    def export_fields(self) -> str:
        return f"{self.dataset}.export_fields"

    def load_export_fields(self) -> pd.DataFrame:
        sql = f"""
SELECT field_path, MIN(first_seen) AS first_seen
FROM `{self.export_fields}`
GROUP BY field_path
"""
        return self.runner.query_df("history_export_fields", sql, {})

    def record_export_fields(self, run_id: str, run_date: date, fields: pd.DataFrame) -> None:
        if fields is None or len(fields) == 0:
            return
        bq = self._bigquery
        rows = [
            {
                "run_id": run_id,
                "run_date": run_date.isoformat(),
                "first_seen": run_date.isoformat(),
                "field_path": str(record["field_path"]),
                "data_type": str(record.get("data_type", "")),
            }
            for record in fields.to_dict("records")
        ]
        job_config = bq.LoadJobConfig(
            schema=[bq.SchemaField(name, kind) for name, kind in EXPORT_FIELDS_SCHEMA],
            write_disposition=bq.WriteDisposition.WRITE_APPEND,
        )
        self.client.load_table_from_json(rows, self.export_fields, job_config=job_config).result()
        log.info("Billing export columns recorded (%d new)", len(rows))

    def record_gsu_daily(self, run_id: str, run_date: date, daily: pd.DataFrame) -> None:
        bq = self._bigquery
        recorded_at = datetime.now(timezone.utc).isoformat()
        rows = []
        for record in daily.to_dict("records"):
            rows.append(
                {
                    "run_id": run_id,
                    "run_date": run_date.isoformat(),
                    "recorded_at": recorded_at,
                    "day_timezone": self.day_timezone,
                    "usage_date": pd.Timestamp(record["usage_date"]).date().isoformat(),
                    "model": str(record["model"]),
                    "location": str(record["location"]),
                    "gsus": float(record["gsus"]),
                    "capacity_units": float(record["capacity_units"]),
                    "dedicated_units": float(record["dedicated_units"]),
                    "spillover_units": float(record["spillover_units"]),
                    "shared_units": float(record["shared_units"]),
                    "gsu_cost": float(record["gsu_cost"]),
                    "payg_cost": float(record["payg_cost"]),
                    "tokens": float(record["tokens"]),
                    "term": str(record.get("term") or ""),
                }
            )
        job_config = bq.LoadJobConfig(
            schema=[bq.SchemaField(name, kind) for name, kind in GSU_DAILY_SCHEMA],
            write_disposition=bq.WriteDisposition.WRITE_APPEND,
        )
        self.client.load_table_from_json(rows, self.gsu_daily, job_config=job_config).result()
        log.info("GSU daily history for run %s recorded (%d rows)", run_id, len(rows))

    def load_gsu_daily(self, run_date: date) -> pd.DataFrame:
        sql = f"""
SELECT * EXCEPT(rn)
FROM (
  SELECT
    usage_date, model, location, gsus, capacity_units, dedicated_units, spillover_units, shared_units, gsu_cost, payg_cost, tokens, term,
    ROW_NUMBER() OVER (PARTITION BY usage_date, model, location ORDER BY recorded_at DESC) AS rn
  FROM `{self.gsu_daily}`
  WHERE day_timezone = @day_timezone AND usage_date >= @since AND usage_date < @run_date
)
WHERE rn = 1
ORDER BY usage_date
"""
        since = run_date - timedelta(days=self.gsu_history_days)
        return self.runner.query_df("history_gsu_daily", sql, {"day_timezone": self.day_timezone, "since": since, "run_date": run_date})

    @property
    def gsu_hours(self) -> str:
        return f"{self.dataset}.gsu_hours"

    def record_gsu_hours(self, run_id: str, run_date: date, hourly: pd.DataFrame) -> None:
        bq = self._bigquery
        rows = [
            {
                "run_id": run_id,
                "run_date": run_date.isoformat(),
                "hour": pd.Timestamp(record["hour"]).isoformat(),
                "gsu_limit": float(record["gsu_limit"]),
                "capacity_units": float(record["capacity"]),
                "dedicated_units": float(record["dedicated"]),
                "spillover_units": float(record["spillover"]),
                "shared_units": float(record["shared"]),
                "model": str(record.get("model", "")),
                "location": str(record.get("location", "")),
            }
            for record in hourly.to_dict("records")
        ]
        job_config = bq.LoadJobConfig(
            schema=[bq.SchemaField(name, kind) for name, kind in GSU_HOURS_SCHEMA],
            write_disposition=bq.WriteDisposition.WRITE_APPEND,
        )
        self.client.load_table_from_json(rows, self.gsu_hours, job_config=job_config).result()
        log.info("GSU hours for run %s recorded (%d rows)", run_id, len(rows))

    @property
    def email_log(self) -> str:
        return f"{self.dataset}.email_log"

    def already_sent(self, run_date: date, report_type: str, kind: str = "main") -> bool:
        sql = f"""
SELECT COUNT(*) AS sent
FROM `{self.email_log}`
WHERE run_date = @run_date AND report_type = @report_type AND email_kind = @kind AND `trigger` = @trigger
"""
        params = {"run_date": run_date, "report_type": report_type, "kind": kind, "trigger": TRIGGER_SCHEDULED}
        frame = self.runner.query_df("history_already_sent", sql, params)
        return bool(len(frame)) and int(frame.iloc[0]["sent"]) > 0

    def record_email(
        self,
        run_id: str,
        run_date: date,
        report_type: str,
        kind: str,
        subject: str,
        recipients: int,
        sent_at: datetime,
        trigger: str = TRIGGER_MANUAL,
    ) -> None:
        bq = self._bigquery
        row = {
            "run_id": run_id,
            "run_date": run_date.isoformat(),
            "report_type": report_type,
            "email_kind": kind,
            "subject": subject,
            "recipients": int(recipients),
            "sent_at": sent_at.isoformat(),
            "trigger": trigger,
        }
        job_config = bq.LoadJobConfig(
            schema=[bq.SchemaField(name, kind_) for name, kind_ in EMAIL_LOG_SCHEMA],
            write_disposition=bq.WriteDisposition.WRITE_APPEND,
        )
        self.client.load_table_from_json([row], self.email_log, job_config=job_config).result()
        log.info("Email '%s' recorded in %s", kind, self.email_log)

    def load(self, run_date: date, previous_month_last_day: date) -> HistoryData:
        data = HistoryData()
        sql = f"""
WITH last_run AS (
  SELECT run_id, run_date
  FROM `{self.run_log}`
  WHERE status = 'success' AND run_date < @run_date AND day_timezone = @day_timezone
  ORDER BY finished_at DESC
  LIMIT 1
)
SELECT t.usage_date, SUM(t.amount) AS amount, ANY_VALUE(r.run_date) AS run_date
FROM `{self.daily_totals}` AS t
JOIN last_run AS r ON t.run_id = r.run_id
GROUP BY t.usage_date
ORDER BY t.usage_date
"""
        previous = self.runner.query_df("history_previous_daily", sql, {"run_date": run_date, "day_timezone": self.day_timezone})
        if len(previous):
            data.previous_run_date = previous["run_date"].iloc[0]
            data.previous_daily = previous[["usage_date", "amount"]].copy()
        sql = f"""
SELECT grand_total, run_date
FROM `{self.run_log}`
WHERE status = 'success' AND report_type = 'monthly' AND report_day = @report_day AND day_timezone = @day_timezone
ORDER BY finished_at DESC
LIMIT 1
"""
        month = self.runner.query_df("history_month_report", sql, {"report_day": previous_month_last_day, "day_timezone": self.day_timezone})
        if len(month):
            data.month_report_total = float(month.iloc[0]["grand_total"])
            data.month_report_run_date = month.iloc[0]["run_date"]
        try:
            data.gsu_daily = self.load_gsu_daily(run_date)
        except Exception as exc:
            log.warning("GSU daily history unavailable: %s", exc)
        try:
            data.export_fields = self.load_export_fields()
        except Exception as exc:
            log.warning("Billing export column history unavailable: %s", exc)
        return data

    def record(self, run: dict, daily_totals: pd.DataFrame | None) -> None:
        bq = self._bigquery
        run = {"day_timezone": self.day_timezone, **run}
        row = {name: run.get(name) for name, _ in RUN_LOG_SCHEMA}
        for key, value in list(row.items()):
            if isinstance(value, datetime):
                row[key] = value.isoformat()
            elif isinstance(value, date):
                row[key] = value.isoformat()
        job_config = bq.LoadJobConfig(
            schema=[bq.SchemaField(name, kind) for name, kind in RUN_LOG_SCHEMA],
            write_disposition=bq.WriteDisposition.WRITE_APPEND,
        )
        self.client.load_table_from_json([row], self.run_log, job_config=job_config).result()
        if daily_totals is not None and len(daily_totals):
            rows = []
            for record in daily_totals.to_dict("records"):
                rows.append(
                    {
                        "run_id": run["run_id"],
                        "run_date": run["run_date"].isoformat(),
                        "usage_date": pd.Timestamp(record["usage_date"]).date().isoformat(),
                        "bucket": str(record["bucket"]),
                        "owner": str(record["owner_label"]),
                        "line_item": str(record["line_item"]),
                        "amount": float(record["amount"]),
                    }
                )
            job_config = bq.LoadJobConfig(
                schema=[bq.SchemaField(name, kind) for name, kind in DAILY_TOTALS_SCHEMA],
                write_disposition=bq.WriteDisposition.WRITE_APPEND,
            )
            self.client.load_table_from_json(rows, self.daily_totals, job_config=job_config).result()
        log.info("Run %s recorded in %s", run["run_id"], self.dataset)
