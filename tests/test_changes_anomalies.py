import dataclasses
import json
from datetime import date, timedelta

import pandas as pd
import pytest

from cost_reporter import anomalies, archive, changes
from cost_reporter.analysis import MVRow
from cost_reporter.mailer import render_summary_email
from cost_reporter.pipeline import execute_run, generate, plan_for
from cost_reporter.sample import SampleRunner


def test_columns_per_report_type(config):
    daily = [c.label for c in changes.management_columns(plan_for(config, date(2026, 11, 22)))]
    assert daily == ["19 Nov 2026", "20 Nov 2026", "% change", "MTD 01-20 Nov 2026"]
    weekly = [c.label for c in changes.management_columns(plan_for(config, date(2026, 11, 23)))]
    assert weekly == ["21 Nov 2026", "Week 15-21 Nov 2026", "% change", "MTD 01-21 Nov 2026"]
    monthly = [c.label for c in changes.management_columns(plan_for(config, date(2026, 12, 2)))]
    assert monthly == ["November 2026", "% change"]
    summary = [c.label for c in changes.management_columns(plan_for(config, date(2026, 11, 23)), summary=True)]
    assert summary == ["Week 15-21 Nov 2026", "% change"]
    pct = changes.management_columns(plan_for(config, date(2026, 11, 23)))[2]
    assert pct.header == "% change vs 08-14 Nov 2026"


@pytest.mark.parametrize(
    "current, previous, value, text",
    [(150.0, 100.0, 0.5, "+50.0%"), (0.0, 80.0, -1.0, "-100.0%"), (50.0, 0.0, None, "New"), (0.0, 0.0, None, "")],
)
def test_pct_change(current, previous, value, text):
    result = changes.pct_change(current, previous)
    assert result[1] == text
    assert result[0] == pytest.approx(value) if value is not None else result[0] is None


def _row(owner, line, previous, current, plan):
    cur, prev = changes.change_pair(plan)
    return MVRow("portfolio", owner, line, "line", {cur.label: current, prev.label: previous})


def test_biggest_changes_ranking(config):
    plan = plan_for(config, date(2026, 11, 22))
    rows = [
        _row("Sachin Thakkar", "Cloud Firestore", 4000, 8000, plan),
        _row("Sachin Thakkar", "Vertex AI", 50000, 55000, plan),
        _row("Ratan Saxena", "Cloud Run", 2, 400, plan),
        _row("Ratan Saxena", "Vertex AI", 9000, 3000, plan),
        _row("Imran Kazi", "Vertex AI", 0, 2500, plan),
        MVRow("portfolio", "Sachin Thakkar", "Total", "total", {}),
    ]
    result = changes.biggest_changes(rows, plan, config)
    assert list(result.increases["Service / Line Item"]) == ["Cloud Run", "Cloud Firestore", "Vertex AI"]
    assert result.increases.iloc[0]["Change % text"] == "+19900.0%"
    assert result.increases.iloc[1]["Change % text"] == "+100.0%"
    assert list(result.decreases["Owner"]) == ["Ratan Saxena"]
    assert list(result.new_lines["Owner"]) == ["Imran Kazi"]
    assert result.minimum == 0


def test_minimum_amount_can_be_set(config):
    plan = plan_for(config, date(2026, 11, 22))
    strict = dataclasses.replace(config, changes=dataclasses.replace(config.changes, min_amount_daily=1000.0))
    rows = [_row("Ratan Saxena", "Cloud Run", 2, 400, plan), _row("Sachin Thakkar", "Cloud Firestore", 4000, 8000, plan)]
    assert list(changes.biggest_changes(rows, plan, strict).increases["Service / Line Item"]) == ["Cloud Firestore"]


def test_highlight_every_change(config):
    plan = plan_for(config, date(2026, 11, 22))
    assert changes.highlight(_row("a", "b", 2, 40, plan), plan, config) == "up"
    assert changes.highlight(_row("a", "b", 5000, 2500, plan), plan, config) == "down"
    assert changes.highlight(_row("a", "b", 100, 100, plan), plan, config) == ""


def _series(owner, line, values: dict) -> list[dict]:
    return [{"owner_label": owner, "line_item": line, "usage_date": pd.Timestamp(day), "amount": float(amount), "is_token": False, "tokens": 0.0} for day, amount in values.items()]


def test_anomaly_checks(config):
    plan = plan_for(config, date(2026, 11, 22))
    day = plan.report_day
    days = [day - timedelta(days=offset) for offset in range(28, 0, -1)]
    rows = []
    rows += _series("Sachin Thakkar", "Cloud Firestore", {**{d: 1000 + (d.day % 3) * 20 for d in days}, day: 6000})
    rows += _series("Ratan Saxena", "Vertex AI", {**{d: 3000 for d in days}, day: 3050})
    rows += _series("Imran Kazi", "Vertex AI", {**{d: 0 for d in days}, day: 4000})
    rows += _series("Steve Dsouza", "Cloud Logging", {**{d: 2000 for d in days}, day: 0})
    rising = {d: 1000 for d in days}
    for offset in range(1, 7):
        rising[day - timedelta(days=offset)] = 2500
    rows += _series("Yatish Bhatia", "Vertex AI", {**rising, day: 2500})
    frame = anomalies.detect(pd.DataFrame(rows), plan, config)
    found = set(zip(frame["Check"], frame["Owner"]))
    assert (anomalies.CHECK_UNUSUAL, "Sachin Thakkar") in found
    assert (anomalies.CHECK_WEEKDAY, "Sachin Thakkar") in found
    assert (anomalies.CHECK_NEW, "Imran Kazi") in found
    assert (anomalies.CHECK_STOPPED, "Steve Dsouza") in found
    assert (anomalies.CHECK_SUSTAINED, "Yatish Bhatia") in found
    assert not any(owner == "Ratan Saxena" for _, owner in found)
    items = anomalies.email_items(frame, 5)
    assert items["Owner"].is_unique or len(items) <= 5


def test_unit_cost_anomaly(config):
    plan = plan_for(config, date(2026, 11, 22))
    day = plan.report_day
    rows = []
    for offset in range(1, 8):
        rows.append({"owner_label": "Ratan Saxena", "line_item": "Vertex AI", "usage_date": pd.Timestamp(day - timedelta(days=offset)), "amount": 1570.0, "is_token": True, "tokens": 10_000_000.0})
    rows.append({"owner_label": "Ratan Saxena", "line_item": "Vertex AI", "usage_date": pd.Timestamp(day), "amount": 9430.0, "is_token": True, "tokens": 10_000_000.0})
    frame = anomalies.detect(pd.DataFrame(rows), plan, config)
    assert anomalies.CHECK_UNIT_COST in set(frame["Check"])


def build(config, run_date, tmp_path):
    plan = plan_for(config, run_date)
    runner = SampleRunner(config, plan.window_start, plan.window_end)
    return generate(config, runner, plan, tmp_path, monitoring=runner.monitoring)


def test_management_rows_carry_previous_period(config, tmp_path):
    report, _, _ = build(config, date(2026, 11, 22), tmp_path)
    grand = [r for r in report.management if r.kind == "grand"][0]
    cur, prev, value, _ = changes.row_change(grand, report.plan)
    headline = report.headline
    previous_day = headline[headline["Compared with"].str.contains("previous day")].iloc[0]
    assert cur == pytest.approx(previous_day["Amount"])
    assert prev == pytest.approx(previous_day["Comparison amount"])
    assert report.extra["biggest_changes"] is not None
    assert "summary" not in report.extra["previews"]


def test_summary_email_weekly_and_monthly(config, tmp_path):
    weekly, _, _ = build(config, date(2026, 11, 23), tmp_path / "w")
    subject, html, text = render_summary_email(weekly)
    assert subject == "GCP Weekly Cost Report | 15-21 Nov 2026"
    assert "The total GCP cost for the week 15-21 Nov 2026 is" in text
    assert "% change" in html and "MTD" not in html and "<br>21 Nov 2026</th>" not in html
    assert "<br>Week 15-21 Nov 2026</th>" in html
    assert "summary" in weekly.extra["previews"]
    monthly, _, _ = build(config, date(2026, 12, 2), tmp_path / "m")
    subject, _, text = render_summary_email(monthly)
    assert subject == "GCP Monthly Cost Report | November 2026"
    assert "The total GCP cost for November 2026 is" in text


class _Sent:
    def __init__(self):
        self.subjects = []

    def __call__(self, email_config, message, recipients):
        self.subjects.append(message["Subject"])


@pytest.mark.parametrize(
    "run_date, kinds, expected",
    [
        (date(2026, 11, 22), "both", ["GCP Cost Report | 20 Nov 2026 | MTD 01-20 Nov 2026"]),
        (date(2026, 11, 23), "both", ["GCP Cost Report | 21 Nov 2026 | Week 15-21 Nov 2026 | MTD 01-21 Nov 2026", "GCP Weekly Cost Report | 15-21 Nov 2026"]),
        (date(2026, 11, 23), "summary", ["GCP Weekly Cost Report | 15-21 Nov 2026"]),
        (date(2026, 12, 2), "both", ["GCP Cost Report | November 2026", "GCP Monthly Cost Report | November 2026"]),
    ],
)
def test_execute_run_sends_expected_emails(config, tmp_path, monkeypatch, run_date, kinds, expected):
    email = dataclasses.replace(config.email, smtp_host="smtp.example.internal", sender="r@example.com", username="r@example.com", to=["a@example.com"], login=False)
    cfg = dataclasses.replace(config, email=email)
    sent = _Sent()
    monkeypatch.setattr("cost_reporter.pipeline.send_message", sent)
    plan = plan_for(cfg, run_date)
    runner = SampleRunner(cfg, plan.window_start, plan.window_end)
    result = execute_run(cfg, run_date, use_history=False, output_dir=str(tmp_path), runner=runner, email_kinds=kinds, monitoring=runner.monitoring)
    assert sent.subjects == expected
    assert result.email_sent == (kinds != "summary")


def test_archive_files(config, tmp_path):
    report, workbook, _ = build(config, date(2026, 11, 23), tmp_path)
    files = archive.prepare_files(report, workbook, tmp_path, {"main": True, "summary": True})
    names = set(files)
    assert {"management_view.csv", "email_main.html", "email_summary.html", "manifest.json", workbook.name, report.extra["email_workbook"].name} <= names
    assert any(name.startswith("GSU_Economics_2026-11-21") for name in names)
    manifest = json.loads(files["manifest.json"].read_text(encoding="utf-8"))
    assert manifest["report_day"] == "2026-11-21"
    assert manifest["emails_sent"] == {"main": True, "summary": True}
    assert archive.folder_uri("gs://bucket/reports/", date(2026, 11, 30)) == "gs://bucket/reports/2026/11/30"
    csv = pd.read_csv(files["management_view.csv"], encoding="utf-8-sig")
    assert "% change vs 08-14 Nov 2026" in csv.columns


def _mv(plan, section, group, line, kind, **by_key):
    return MVRow(section, group, line, kind, {plan.period(key).label: value for key, value in by_key.items()})


def test_zero_cost_lines_are_hidden_from_the_management_view(config):
    plan = plan_for(config, date(2026, 12, 2))
    rows = [
        _mv(plan, "central", "Central", "Support", "line", month=5200.0, prev_month=5200.0),
        _mv(plan, "central", "Central", "Old Subscription", "line", month=0.0, prev_month=900.0),
        _mv(plan, "portfolio", "Sachin Thakkar", "BigQuery", "line", month=1200.0, prev_month=1000.0),
        _mv(plan, "portfolio", "Sachin Thakkar", "Cloud DNS", "line", month=0.2, prev_month=4.0),
        _mv(plan, "portfolio", "Sachin Thakkar", "Total", "total", month=1200.2, prev_month=1004.0),
        _mv(plan, "portfolio", "Steve Dsouza", "Pub/Sub", "line", month=0.0, prev_month=30.0),
        _mv(plan, "portfolio", "Steve Dsouza", "Total", "total", month=0.0, prev_month=30.0),
        _mv(plan, "grand", "Grand Total", "", "grand", month=6400.2, prev_month=7134.0),
    ]
    kept = [(row.group, row.line) for row in changes.visible_rows(rows, plan)]
    assert kept == [("Central", "Support"), ("Sachin Thakkar", "BigQuery"), ("Sachin Thakkar", "Total"), ("Grand Total", "")]
    frame = changes.management_frame(rows, plan, summary=True)
    assert list(frame["Service / Line Item"]) == ["Support", "BigQuery", "Total", ""]


def test_daily_view_keeps_lines_with_month_to_date_cost(config):
    plan = plan_for(config, date(2026, 11, 22))
    rows = [
        _mv(plan, "portfolio", "Ratan Saxena", "Cloud Run", "line", day=0.0, prev_day=0.0, mtd=350.0),
        _mv(plan, "portfolio", "Ratan Saxena", "Artifact Registry", "line", day=0.0, prev_day=12.0, mtd=0.0),
        _mv(plan, "portfolio", "Ratan Saxena", "Total", "total", day=0.0, prev_day=12.0, mtd=350.0),
        _mv(plan, "grand", "Grand Total", "", "grand", day=0.0, prev_day=12.0, mtd=350.0),
    ]
    kept = [row.line for row in changes.visible_rows(rows, plan)]
    assert kept == ["Cloud Run", "Total", ""]
    weekly = plan_for(config, date(2026, 11, 23))
    week_rows = [
        _mv(weekly, "portfolio", "Ratan Saxena", "Cloud Run", "line", day=0.0, week=0.0, prev_week=80.0, mtd=0.0),
        _mv(weekly, "grand", "Grand Total", "", "grand", day=0.0, week=0.0, prev_week=80.0, mtd=0.0),
    ]
    assert [row.line for row in changes.visible_rows(week_rows, weekly)] == [""]
    assert [row.line for row in changes.visible_rows(week_rows, weekly, summary=True)] == [""]
