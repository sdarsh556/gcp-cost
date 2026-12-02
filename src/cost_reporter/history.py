from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime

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


class HistoryStore:
    def __init__(self, runner, config: AppConfig):
        from google.cloud import bigquery

        self._bigquery = bigquery
        self.runner = runner
        self.client = runner.client
        self.dataset = config.history.dataset
        self.location = config.history.location
        self.day_timezone = config.timezone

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
            (self.email_log, EMAIL_LOG_SCHEMA),
        ):
            table = bq.Table(table_id, schema=[bq.SchemaField(name, kind) for name, kind in schema])
            if table_id != self.run_log:
                table.time_partitioning = bq.TimePartitioning(field="run_date")
            self.client.create_table(table, exists_ok=True)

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
