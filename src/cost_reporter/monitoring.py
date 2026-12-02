from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone

import pandas as pd

from .config import AppConfig
from .gsu import CHARACTER_COLUMNS, LIMIT_COLUMNS, MINUTE_COLUMNS, TOKEN_COLUMNS, GsuMonitoring, detect_pairs

log = logging.getLogger(__name__)

API = "https://monitoring.googleapis.com/v3/projects/{project}/timeSeries"
SCOPE = "https://www.googleapis.com/auth/monitoring.read"
PREFIX = "aiplatform.googleapis.com/publisher/online_serving/"
THROUGHPUT = PREFIX + "consumed_token_throughput"
TOKEN_LIMIT = PREFIX + "dedicated_token_limit"
GSU_LIMIT = PREFIX + "dedicated_gsu_limit"
TOKEN_COUNT = PREFIX + "token_count"
CHARACTER_COUNT = PREFIX + "character_count"
RESOURCE = "aiplatform.googleapis.com/PublisherModel"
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


def _request_type(value: str) -> str:
    text = str(value or "").lower()
    if text == "dedicated":
        return "dedicated"
    if text == "spillover":
        return "spillover"
    return "shared"


class MonitoringSource:
    def __init__(self, config: AppConfig):
        import google.auth
        from google.auth.transport.requests import AuthorizedSession

        credentials, _ = google.auth.default(scopes=[SCOPE])
        self.session = AuthorizedSession(credentials)
        self.config = config
        self.url = API.format(project=config.gsu.project)

    @staticmethod
    def _filter(metric: str, model: str | None = None, location: str | None = None) -> str:
        text = f'metric.type = "{metric}" AND resource.type = "{RESOURCE}"'
        if model:
            text += f' AND resource.labels.model_user_id = "{model}"'
        if location:
            text += f' AND resource.labels.location = "{location}"'
        return text

    def _series(self, metric: str, start: datetime, end: datetime, period_seconds: int, aligner: str, model: str | None = None, location: str | None = None) -> list[dict]:
        results: list[dict] = []
        chunk_start = start
        while chunk_start < end:
            chunk_end = min(end, chunk_start + MAX_CHUNK)
            params = {
                "filter": self._filter(metric, model, location),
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
    def _points(series: list[dict], period_seconds: int, labels: tuple[str, ...], model: str | None = None, location: str | None = None) -> pd.DataFrame:
        records = []
        for item in series:
            metric_labels = item.get("metric", {}).get("labels", {})
            resource_labels = item.get("resource", {}).get("labels", {})
            series_model = resource_labels.get("model_user_id") or model or ""
            series_location = resource_labels.get("location") or location or ""
            for point in item.get("points", []):
                end_time = pd.Timestamp(point["interval"]["endTime"]).tz_convert("UTC")
                record = {"start": end_time - timedelta(seconds=period_seconds), "value": _value(point), "model": series_model, "location": series_location}
                for label in labels:
                    record[label] = metric_labels.get(label, "")
                records.append(record)
        return pd.DataFrame(records, columns=["start", "value", "model", "location", *labels])

    def _limits(self, start: datetime, end: datetime, model: str | None = None, location: str | None = None) -> pd.DataFrame:
        token_limit = self._points(self._series(TOKEN_LIMIT, start, end, 3600, "ALIGN_MAX", model, location), 3600, (), model, location)
        gsu_limit = self._points(self._series(GSU_LIMIT, start, end, 3600, "ALIGN_MAX", model, location), 3600, (), model, location)
        if not len(token_limit) and not len(gsu_limit):
            return pd.DataFrame(columns=LIMIT_COLUMNS)
        keys = ["start", "model", "location"]
        a = token_limit.groupby(keys)["value"].max().rename("token_limit") if len(token_limit) else pd.Series(dtype=float, name="token_limit")
        b = gsu_limit.groupby(keys)["value"].max().rename("gsu_limit") if len(gsu_limit) else pd.Series(dtype=float, name="gsu_limit")
        frame = pd.concat([a, b], axis=1)
        frame.index.names = keys
        return frame.reset_index().rename(columns={"start": "hour"})[LIMIT_COLUMNS]

    def fetch(self, start: datetime, end: datetime) -> GsuMonitoring:
        started = time.monotonic()
        gsu = self.config.gsu
        start_day = start.astimezone(self.config.tzinfo).date()
        end_day = (end - timedelta(seconds=1)).astimezone(self.config.tzinfo).date()

        if gsu.auto_detect:
            limits = self._limits(start, end)
        else:
            limits = self._limits(start, end, gsu.model_id, gsu.location)
        pairs = detect_pairs(limits, self.config, start_day, end_day)
        fallback = not pairs
        if fallback:
            pairs = [(gsu.model_id, gsu.location)]
            log.warning("No GSU model detected in Cloud Monitoring; reading %s in %s as a fallback", gsu.model_id, gsu.location)

        minute_frames, token_frames, character_frames = [], [], []
        for model, location in pairs:
            throughput = self._points(self._series(THROUGHPUT, start, end, 60, "ALIGN_DELTA", model, location), 60, ("request_type",), model, location)
            if len(throughput):
                throughput["request_type"] = throughput["request_type"].map(_request_type)
                pivot = (
                    throughput.pivot_table(index="start", columns="request_type", values="value", aggfunc="sum", fill_value=0.0)
                    .reindex(columns=["dedicated", "spillover", "shared"], fill_value=0.0)
                    .reset_index()
                    .rename(columns={"start": "minute"})
                )
                pivot["model"] = model
                pivot["location"] = location
                minute_frames.append(pivot[MINUTE_COLUMNS])

            tokens = self._points(self._series(TOKEN_COUNT, start, end, 3600, "ALIGN_DELTA", model, location), 3600, ("request_type", "type"), model, location)
            if len(tokens):
                tokens = tokens.groupby(["start", "model", "location", "request_type", "type"], as_index=False)["value"].sum()
                token_frames.append(tokens.rename(columns={"start": "hour", "value": "tokens"})[TOKEN_COLUMNS])

            try:
                characters = self._points(self._series(CHARACTER_COUNT, start, end, 3600, "ALIGN_DELTA", model, location), 3600, ("request_type", "type"), model, location)
            except RuntimeError as exc:
                log.warning("Cloud Monitoring character_count for %s unavailable: %s", model, exc)
                characters = pd.DataFrame()
            if len(characters):
                characters = characters.groupby(["start", "model", "location", "request_type", "type"], as_index=False)["value"].sum()
                character_frames.append(characters.rename(columns={"start": "hour", "value": "characters"})[CHARACTER_COLUMNS])

        minutes = pd.concat(minute_frames, ignore_index=True) if minute_frames else pd.DataFrame(columns=MINUTE_COLUMNS)
        tokens_all = pd.concat(token_frames, ignore_index=True) if token_frames else pd.DataFrame(columns=TOKEN_COLUMNS)
        characters_all = pd.concat(character_frames, ignore_index=True) if character_frames else pd.DataFrame(columns=CHARACTER_COLUMNS)

        log.info(
            "Cloud Monitoring: GSU models %s; %d throughput minutes, %d limit hours, %d token rows (%.1f s)",
            ", ".join(f"{m} ({l})" for m, l in pairs) + (" (fallback)" if fallback else ""),
            len(minutes),
            len(limits),
            len(tokens_all),
            time.monotonic() - started,
        )
        return GsuMonitoring(minutes=minutes, limits=limits, tokens=tokens_all, characters=characters_all, pairs=pairs, fallback=fallback)
