from __future__ import annotations

import logging
import re
import time
from datetime import date, datetime

import pandas as pd

log = logging.getLogger(__name__)


def used_params(sql: str, params: dict) -> dict:
    return {name: value for name, value in params.items() if re.search(rf"@{re.escape(name)}\b", sql)}


class BigQueryRunner:
    def __init__(self, project: str | None = None, location: str | None = None):
        from google.cloud import bigquery

        self._bigquery = bigquery
        self.client = bigquery.Client(project=project, location=location)
        self.bytes_processed = 0

    def _parameters(self, params: dict) -> list:
        bq = self._bigquery
        result = []
        for name, value in params.items():
            if isinstance(value, (list, tuple, set)):
                result.append(bq.ArrayQueryParameter(name, "STRING", [str(v) for v in value]))
            elif isinstance(value, bool):
                result.append(bq.ScalarQueryParameter(name, "BOOL", value))
            elif isinstance(value, int):
                result.append(bq.ScalarQueryParameter(name, "INT64", value))
            elif isinstance(value, float):
                result.append(bq.ScalarQueryParameter(name, "FLOAT64", value))
            elif isinstance(value, datetime):
                result.append(bq.ScalarQueryParameter(name, "TIMESTAMP", value))
            elif isinstance(value, date):
                result.append(bq.ScalarQueryParameter(name, "DATE", value))
            else:
                result.append(bq.ScalarQueryParameter(name, "STRING", None if value is None else str(value)))
        return result

    def query_df(self, name: str, sql: str, params: dict | None = None) -> pd.DataFrame:
        params = used_params(sql, params or {})
        job_config = self._bigquery.QueryJobConfig(query_parameters=self._parameters(params))
        started = time.monotonic()
        job = self.client.query(sql, job_config=job_config)
        result = job.result()
        columns = [field.name for field in result.schema]
        rows = [tuple(row.values()) for row in result]
        frame = pd.DataFrame.from_records(rows, columns=columns)
        processed = job.total_bytes_processed or 0
        self.bytes_processed += processed
        log.info(
            "Query %s: %d rows, %.1f MB processed, %.1f s",
            name,
            len(frame),
            processed / 1_000_000,
            time.monotonic() - started,
        )
        return frame

    def execute(self, name: str, sql: str, params: dict | None = None) -> None:
        params = used_params(sql, params or {})
        job_config = self._bigquery.QueryJobConfig(query_parameters=self._parameters(params))
        self.client.query(sql, job_config=job_config).result()
        log.info("Statement %s completed", name)
