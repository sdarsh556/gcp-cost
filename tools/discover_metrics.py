from __future__ import annotations

import argparse
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import google.auth
from google.auth.transport.requests import AuthorizedSession

API = "https://monitoring.googleapis.com/v3/projects/{project}"
SCOPE = "https://www.googleapis.com/auth/monitoring.read"


def _paged(session: AuthorizedSession, url: str, params: dict, key: str) -> list[dict]:
    items: list[dict] = []
    params = dict(params)
    while True:
        response = session.get(url, params=params, timeout=120)
        if response.status_code != 200:
            raise RuntimeError(f"HTTP {response.status_code}: {response.text[:500]}")
        body = response.json()
        items.extend(body.get(key, []))
        token = body.get("nextPageToken")
        if not token:
            return items
        params["pageToken"] = token


def _aligner(descriptor: dict) -> str:
    kind = descriptor.get("metricKind", "")
    value_type = descriptor.get("valueType", "")
    if kind in ("DELTA", "CUMULATIVE"):
        return "ALIGN_DELTA"
    if value_type == "DISTRIBUTION":
        return "ALIGN_PERCENTILE_50"
    if value_type in ("BOOL", "STRING"):
        return "ALIGN_NEXT_OLDER"
    return "ALIGN_MAX"


def _value(point: dict) -> float:
    value = point.get("value", {})
    if "int64Value" in value:
        return float(value["int64Value"])
    if "doubleValue" in value:
        return float(value["doubleValue"])
    if "boolValue" in value:
        return 1.0 if value["boolValue"] else 0.0
    if "distributionValue" in value:
        distribution = value["distributionValue"]
        return float(distribution.get("count", 0)) * float(distribution.get("mean", 0.0))
    return 0.0


def _labels(mapping: dict) -> str:
    return ", ".join(f"{k}={v}" for k, v in sorted(mapping.items())) or "-"


def main() -> int:
    parser = argparse.ArgumentParser(description="List Vertex AI publisher metrics and one day of hourly values")
    parser.add_argument("--project", default="il-gcp-prj-aiagentspace-ss")
    parser.add_argument("--date", help="IST day to read, YYYY-MM-DD (default: two days ago)")
    parser.add_argument("--prefix", default="aiplatform.googleapis.com/publisher")
    parser.add_argument("--output", default="output/metrics_discovery.txt")
    args = parser.parse_args()

    ist = ZoneInfo("Asia/Kolkata")
    day = datetime.strptime(args.date, "%Y-%m-%d").date() if args.date else datetime.now(ist).date() - timedelta(days=2)
    start = datetime(day.year, day.month, day.day, tzinfo=ist).astimezone(timezone.utc)
    end = start + timedelta(days=1)
    stamp = lambda moment: moment.strftime("%Y-%m-%dT%H:%M:%SZ")

    credentials, _ = google.auth.default(scopes=[SCOPE])
    session = AuthorizedSession(credentials)
    base = API.format(project=args.project)

    descriptors = _paged(
        session,
        f"{base}/metricDescriptors",
        {"filter": f'metric.type = starts_with("{args.prefix}")', "pageSize": 500},
        "metricDescriptors",
    )
    lines = [
        f"Project: {args.project}",
        f"Day (IST): {day:%d %b %Y}, UTC {stamp(start)} to {stamp(end)}",
        f"Metric descriptors found: {len(descriptors)}",
        "",
        "=== DESCRIPTORS ===",
    ]
    for descriptor in sorted(descriptors, key=lambda d: d["type"]):
        label_keys = ", ".join(label["key"] for label in descriptor.get("labels", [])) or "-"
        lines.append(
            f"{descriptor['type']} | kind={descriptor.get('metricKind')} | value={descriptor.get('valueType')} | "
            f"unit={descriptor.get('unit', '')} | labels: {label_keys}"
        )

    lines += ["", "=== SERIES (hourly values in IST, 00:00 to 23:00) ==="]
    for descriptor in sorted(descriptors, key=lambda d: d["type"]):
        metric_type = descriptor["type"]
        params = {
            "filter": f'metric.type = "{metric_type}"',
            "interval.startTime": stamp(start),
            "interval.endTime": stamp(end),
            "aggregation.alignmentPeriod": "3600s",
            "aggregation.perSeriesAligner": _aligner(descriptor),
            "view": "FULL",
            "pageSize": 1000,
        }
        try:
            series = _paged(session, f"{base}/timeSeries", params, "timeSeries")
        except RuntimeError as exc:
            lines += ["", f"## {metric_type}: ERROR {exc}"]
            continue
        lines += ["", f"## {metric_type} ({len(series)} series, aligner {params['aggregation.perSeriesAligner']})"]
        for item in series:
            hourly = {}
            for point in item.get("points", []):
                moment = datetime.strptime(point["interval"]["endTime"][:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
                hour = (moment - timedelta(hours=1)).astimezone(ist).hour
                hourly[hour] = hourly.get(hour, 0.0) + _value(point)
            values = [hourly.get(h, 0.0) for h in range(24)]
            lines.append(f"resource: {item.get('resource', {}).get('type', '')} [{_labels(item.get('resource', {}).get('labels', {}))}]")
            lines.append(f"metric labels: [{_labels(item.get('metric', {}).get('labels', {}))}]")
            lines.append(f"day total: {sum(values):,.2f} | max hour: {max(values):,.2f}")
            lines.append("hourly: " + ", ".join(f"{v:,.0f}" for v in values))

    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"Wrote {output} ({len(descriptors)} metric descriptors)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
