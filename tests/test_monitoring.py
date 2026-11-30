from datetime import datetime, timezone

import pytest

from cost_reporter import monitoring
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


class FakeSession:
    def __init__(self):
        self.calls = []

    def get(self, url, params=None, timeout=None):
        self.calls.append(params)
        metric = params["filter"].split('"')[1]
        if metric.endswith("consumed_token_throughput"):
            series = [
                {"metric": {"labels": {"request_type": "dedicated"}}, "points": [point("2026-11-19T19:01:00Z", 4000), point("2026-11-19T19:02:00Z", 3000)]},
                {"metric": {"labels": {"request_type": "spillover", "shared_request_type": "standard"}}, "points": [point("2026-11-19T19:01:00Z", 500)]},
                {"metric": {"labels": {"request_type": "shared", "shared_request_type": "standard"}}, "points": [point("2026-11-19T19:02:00Z", 250)]},
            ]
            if "pageToken" not in params:
                return FakeResponse({"timeSeries": series[:2], "nextPageToken": "next"})
            return FakeResponse({"timeSeries": series[2:]})
        if metric.endswith("dedicated_token_limit"):
            return FakeResponse({"timeSeries": [{"metric": {}, "points": [point("2026-11-19T20:00:00Z", 4050)]}]})
        if metric.endswith("dedicated_gsu_limit"):
            return FakeResponse({"timeSeries": [{"metric": {}, "points": [point("2026-11-19T20:00:00Z", 6)]}]})
        if metric.endswith("token_count"):
            return FakeResponse(
                {"timeSeries": [{"metric": {"labels": {"request_type": "dedicated", "type": "input"}}, "points": [point("2026-11-19T20:00:00Z", 123)]}]}
            )
        return FakeResponse({})


def test_fetch_parses_monitoring_responses(config):
    source = monitoring.MonitoringSource.__new__(monitoring.MonitoringSource)
    source.session = FakeSession()
    source.config = config
    source.url = "https://example.invalid"
    start = datetime(2026, 11, 19, 19, 0, tzinfo=timezone.utc)
    end = datetime(2026, 11, 19, 20, 0, tzinfo=timezone.utc)
    data = source.fetch(start, end)

    first_filter = source.session.calls[0]["filter"]
    assert 'resource.labels.model_user_id = "gemini-3.5-flash"' in first_filter
    assert 'resource.labels.location = "asia-south1"' in first_filter
    assert source.session.calls[0]["aggregation.alignmentPeriod"] == "60s"

    minutes = data.minutes.set_index("minute")
    assert minutes.loc["2026-11-19T19:00:00Z", "dedicated"] == 4000
    assert minutes.loc["2026-11-19T19:00:00Z", "spillover"] == 500
    assert minutes.loc["2026-11-19T19:01:00Z", "shared"] == 250
    assert float(data.limits["token_limit"].iloc[0]) == 4050
    assert float(data.limits["gsu_limit"].iloc[0]) == 6
    assert float(data.tokens["tokens"].iloc[0]) == 123

    frame, coverage = prepare_minutes(data, config, start, end)
    assert len(frame) == 60
    assert coverage == 1.0
    assert frame["capacity"].iloc[0] == pytest.approx(4050 * 60)
    assert frame["per_gsu_capacity"].iloc[0] == pytest.approx(675 * 60)
    assert frame["dedicated"].sum() == 7000
