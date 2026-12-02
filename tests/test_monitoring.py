import dataclasses
from datetime import date, datetime, timezone

import pytest

from cost_reporter import monitoring
from cost_reporter.config import GsuOrder
from cost_reporter.gsu import prepare_minutes


class FakeResponse:
    def __init__(self, body):
        self.status_code = 200
        self._body = body
        self.text = ""

    def json(self):
        return self._body


def point(end, value, kind="int64Value"):
    return {"interval": {"startTime": end, "endTime": end}, "value": {kind: str(value) if kind == "int64Value" else value}}


def resource(model, location="asia-south1"):
    return {"type": "aiplatform.googleapis.com/PublisherModel", "labels": {"model_user_id": model, "location": location}}


class FakeSession:
    def __init__(self):
        self.calls = []

    def get(self, url, params=None, timeout=None):
        self.calls.append(params)
        metric = params["filter"].split('"')[1]
        flash = resource("gemini-3.5-flash")
        if metric.endswith("consumed_token_throughput"):
            series = [
                {"resource": flash, "metric": {"labels": {"request_type": "dedicated"}}, "points": [point("2026-11-19T19:01:00Z", 4000), point("2026-11-19T19:02:00Z", 3000)]},
                {"resource": flash, "metric": {"labels": {"request_type": "spillover", "shared_request_type": "standard"}}, "points": [point("2026-11-19T19:01:00Z", 500)]},
                {"resource": flash, "metric": {"labels": {"request_type": "shared", "shared_request_type": "standard"}}, "points": [point("2026-11-19T19:02:00Z", 250)]},
            ]
            if "pageToken" not in params:
                return FakeResponse({"timeSeries": series[:2], "nextPageToken": "next"})
            return FakeResponse({"timeSeries": series[2:]})
        if metric.endswith("dedicated_token_limit"):
            return FakeResponse(
                {
                    "timeSeries": [
                        {"resource": flash, "metric": {}, "points": [point("2026-11-19T20:00:00Z", 4050)]},
                        {"resource": resource("gemini-3.5-pro"), "metric": {}, "points": [point("2026-11-19T20:00:00Z", 0)]},
                    ]
                }
            )
        if metric.endswith("dedicated_gsu_limit"):
            return FakeResponse(
                {
                    "timeSeries": [
                        {"resource": flash, "metric": {}, "points": [point("2026-11-19T20:00:00Z", 6)]},
                        {"resource": resource("gemini-3.5-pro"), "metric": {}, "points": [point("2026-11-19T20:00:00Z", 0)]},
                    ]
                }
            )
        if metric.endswith("token_count"):
            return FakeResponse(
                {"timeSeries": [{"resource": flash, "metric": {"labels": {"request_type": "dedicated", "type": "input"}}, "points": [point("2026-11-19T20:00:00Z", 123)]}]}
            )
        return FakeResponse({})


def test_fetch_detects_gsu_models_and_parses_responses(config):
    source = monitoring.MonitoringSource.__new__(monitoring.MonitoringSource)
    source.session = FakeSession()
    source.config = config
    source.url = "https://example.invalid"
    start = datetime(2026, 11, 19, 19, 0, tzinfo=timezone.utc)
    end = datetime(2026, 11, 19, 20, 0, tzinfo=timezone.utc)
    data = source.fetch(start, end)

    detection_filter = source.session.calls[0]["filter"]
    assert "model_user_id" not in detection_filter
    assert data.pairs == [("gemini-3.5-flash", "asia-south1")]
    assert not data.fallback
    throughput_call = next(c for c in source.session.calls if "consumed_token_throughput" in c["filter"])
    assert 'resource.labels.model_user_id = "gemini-3.5-flash"' in throughput_call["filter"]
    assert 'resource.labels.location = "asia-south1"' in throughput_call["filter"]
    assert throughput_call["aggregation.alignmentPeriod"] == "60s"
    assert not any("gemini-3.5-pro" in c["filter"] for c in source.session.calls)

    minutes = data.minutes.set_index("minute")
    assert minutes.loc["2026-11-19T19:00:00Z", "dedicated"] == 4000
    assert minutes.loc["2026-11-19T19:00:00Z", "spillover"] == 500
    assert minutes.loc["2026-11-19T19:01:00Z", "shared"] == 250
    flash_limits = data.limits[data.limits["model"] == "gemini-3.5-flash"]
    assert float(flash_limits["token_limit"].iloc[0]) == 4050
    assert float(flash_limits["gsu_limit"].iloc[0]) == 6
    assert float(data.tokens["tokens"].iloc[0]) == 123

    frame, coverage = prepare_minutes(data, config, start, end, "gemini-3.5-flash", "asia-south1")
    assert len(frame) == 60
    assert coverage == 1.0
    assert frame["capacity"].iloc[0] == pytest.approx(4050 * 60)
    assert frame["per_gsu_capacity"].iloc[0] == pytest.approx(675 * 60)
    assert frame["dedicated"].sum() == 7000


def test_fetch_falls_back_when_no_gsu_model_is_found(config):
    class Empty(FakeSession):
        def get(self, url, params=None, timeout=None):
            self.calls.append(params)
            return FakeResponse({})

    source = monitoring.MonitoringSource.__new__(monitoring.MonitoringSource)
    source.session = Empty()
    source.url = "https://example.invalid"
    window = (datetime(2026, 11, 19, 19, 0, tzinfo=timezone.utc), datetime(2026, 11, 19, 20, 0, tzinfo=timezone.utc))

    source.config = dataclasses.replace(config, gsu_orders=[], gsu_orders_loaded=False)
    data = source.fetch(*window)
    assert data.fallback
    assert data.pairs == [(config.gsu.model_id, config.gsu.location)]

    lite = GsuOrder("9", "gemini-3.5-flash-lite", "asia-south1", 2, "1 month", date(2026, 11, 1), date(2026, 12, 1))
    source.config = dataclasses.replace(config, gsu_orders=[lite], gsu_orders_loaded=True)
    data = source.fetch(*window)
    assert not data.fallback
    assert data.pairs == [("gemini-3.5-flash-lite", "asia-south1")]
