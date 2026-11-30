from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone

import pandas as pd

from .config import AppConfig
from .gsu import GsuMonitoring

log = logging.getLogger(__name__)

API = "https://monitoring.googleapis.com/v3/projects/{project}/timeSeries"
SCOPE = "https://www.googleapis.com/auth/monitoring.read"
PREFIX = "aiplatform.googleapis.com/publisher/online_serving/"
THROUGHPUT = PREFIX + "consumed_token_throughput"
TOKEN_LIMIT = PREFIX + "dedicated_token_limit"
GSU_LIMIT = PREFIX + "dedicated_gsu_limit"
TOKEN_COUNT = PREFIX + "token_count"
MAX_CHUNK = timedelta(days=8)


def _stamp(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _value(point: dict) -> float:
    value = point.get("value", {})
    if "int64Value" in value:
        return float(value["int64Value"])
    if "doubleValue" in value:
        return float(value["doubleValue"])
    return 0.0


class MonitoringSource:
    def __init__(self, config: AppConfig):
        import google.auth
        from google.auth.transport.requests import AuthorizedSession

        credentials, _ = google.auth.default(scopes=[SCOPE])
        self.session = AuthorizedSession(credentials)
        self.config = config
        self.url = API.format(project=config.gsu.project)

    def _filter(self, metric: str) -> str:
        gsu = self.config.gsu
        return (
            f'metric.type = "{metric}" AND resource.type = "aiplatform.googleapis.com/PublisherModel" '
            f'AND resource.labels.model_user_id = "{gsu.model_id}" AND resource.labels.location = "{gsu.location}"'
        )

    def _series(self, metric: str, start: datetime, end: datetime, period_seconds: int, aligner: str) -> list[dict]:
        results: list[dict] = []
        chunk_start = start
        while chunk_start < end:
            chunk_end = min(end, chunk_start + MAX_CHUNK)
            params = {
                "filter": self._filter(metric),
                "interval.startTime": _stamp(chunk_start),
                "interval.endTime": _stamp(chunk_end),
                "aggregation.alignmentPeriod": f"{period_seconds}s",
                "aggregation.perSeriesAligner": aligner,
                "view": "FULL",
                "pageSize": 100000,
            }
            while True:
                response = self.session.get(self.url, params=params, timeout=180)
                if response.status_code != 200:
                    raise RuntimeError(f"Cloud Monitoring {metric}: HTTP {response.status_code}: {response.text[:300]}")
                body = response.json()
                results.extend(body.get("timeSeries", []))
                token = body.get("nextPageToken")
                if not token:
                    break
                params["pageToken"] = token
            chunk_start = chunk_end
        return results

    @staticmethod
    def _points(series: list[dict], period_seconds: int, labels: tuple[str, ...]) -> pd.DataFrame:
        records = []
        for item in series:
            metric_labels = item.get("metric", {}).get("labels", {})
            for point in item.get("points", []):
                end_time = pd.Timestamp(point["interval"]["endTime"]).tz_convert("UTC")
                record = {"start": end_time - timedelta(seconds=period_seconds), "value": _value(point)}
                for label in labels:
                    record[label] = metric_labels.get(label, "")
                records.append(record)
        return pd.DataFrame(records, columns=["start", "value", *labels])

    def fetch(self, start: datetime, end: datetime) -> GsuMonitoring:
        started = time.monotonic()
        throughput = self._points(self._series(THROUGHPUT, start, end, 60, "ALIGN_DELTA"), 60, ("request_type",))
        if len(throughput):
            throughput["request_type"] = throughput["request_type"].str.lower().map(
                lambda v: "dedicated" if v == "dedicated" else "spillover" if v == "spillover" else "shared"
            )
            minutes = (
                throughput.pivot_table(index="start", columns="request_type", values="value", aggfunc="sum", fill_value=0.0)
                .reindex(columns=["dedicated", "spillover", "shared"], fill_value=0.0)
                .reset_index()
                .rename(columns={"start": "minute"})
            )
        else:
            minutes = pd.DataFrame(columns=["minute", "dedicated", "spillover", "shared"])

        token_limit = self._points(self._series(TOKEN_LIMIT, start, end, 3600, "ALIGN_MAX"), 3600, ())
        gsu_limit = self._points(self._series(GSU_LIMIT, start, end, 3600, "ALIGN_MAX"), 3600, ())
        limits = pd.DataFrame(columns=["hour", "token_limit", "gsu_limit"])
        if len(token_limit) or len(gsu_limit):
            a = token_limit.groupby("start")["value"].max().rename("token_limit") if len(token_limit) else pd.Series(dtype=float, name="token_limit")
            b = gsu_limit.groupby("start")["value"].max().rename("gsu_limit") if len(gsu_limit) else pd.Series(dtype=float, name="gsu_limit")
            limits = pd.concat([a, b], axis=1).reset_index().rename(columns={"start": "hour", "index": "hour"})

        tokens = self._points(self._series(TOKEN_COUNT, start, end, 3600, "ALIGN_DELTA"), 3600, ("request_type", "type"))
        if len(tokens):
            tokens = tokens.groupby(["start", "request_type", "type"], as_index=False)["value"].sum()
            tokens = tokens.rename(columns={"start": "hour", "value": "tokens"})
        else:
            tokens = pd.DataFrame(columns=["hour", "request_type", "type", "tokens"])

        log.info(
            "Cloud Monitoring: %d throughput minutes, %d limit hours, %d token rows for %s in %s (%.1f s)",
            len(minutes),
            len(limits),
            len(tokens),
            self.config.gsu.model_id,
            self.config.gsu.location,
            time.monotonic() - started,
        )
        return GsuMonitoring(minutes=minutes, limits=limits, tokens=tokens)
