import dataclasses
import json
import shutil
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

from cost_reporter import pipeline
from cost_reporter.analysis import cost_drivers, enrich
from cost_reporter.attribute import BUCKET_EXCLUDED, BUCKET_PORTFOLIO, decide
from cost_reporter.config import ConfigError, load_config
from cost_reporter.history import TRIGGER_MANUAL, TRIGGER_SCHEDULED
from cost_reporter.pipeline import execute_run, plan_for, prepare_facts
from cost_reporter.sample import SampleRunner

CONFIG_DIR = Path(__file__).resolve().parents[1] / "config"
MAIN = "il-gcp-prj-aiagentspace-ss"


def test_billing_days_are_pacific_and_run_date_is_ist(config):
    assert config.timezone == "America/Los_Angeles"
    assert config.schedule_timezone == "Asia/Kolkata"
    assert "Pacific" in config.time_basis


def test_today_uses_schedule_timezone(config, monkeypatch):
    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 2, 2, 30, tzinfo=timezone.utc).astimezone(tz)

    monkeypatch.setattr(pipeline, "datetime", Frozen)
    assert pipeline.today_in(config) == date(2026, 12, 2)


def test_email_settings_secret_overrides_report_yaml(monkeypatch):
    secret = {
        "smtp_host": "smtp.example.internal",
        "smtp_port": 587,
        "security": "starttls",
        "verify_tls": False,
        "login": False,
        "sender": "reports@example.com",
        "to": ["a@example.com", "b@example.com"],
        "cc": ["c@example.com"],
    }
    monkeypatch.setenv("EMAIL_SETTINGS", json.dumps(secret))
    config = load_config(str(CONFIG_DIR))
    assert config.email.smtp_host == "smtp.example.internal"
    assert config.email.smtp_port == 587
    assert config.email.to == ["a@example.com", "b@example.com"]
    assert config.email.missing_fields() == []
    assert "Secret Manager" in config.email.source


def test_email_settings_secret_in_key_value_form(monkeypatch):
    secret = "\n".join(
        [
            "# SMTP Configuration",
            "SMTP_HOST=smtp.example.internal",
            "SMTP_PORT=587",
            "SMTP_SECURITY=starttls",
            "SMTP_VERIFY_TLS=false",
            "SMTP_LOGIN=false",
            "SMTP_USERNAME=reports@example.com",
            "SMTP_PASSWORD=",
            "",
            "# Email Configuration",
            "SENDER_EMAIL=reports@example.com",
            'EMAIL_TO="a@example.com, b@example.com"',
            "EMAIL_CC=c@example.com",
        ]
    )
    monkeypatch.setenv("EMAIL_SETTINGS", secret)
    config = load_config(str(CONFIG_DIR))
    email = config.email
    assert (email.smtp_host, email.smtp_port, email.security, email.verify_tls, email.login) == ("smtp.example.internal", 587, "starttls", False, False)
    assert email.to == ["a@example.com", "b@example.com"]
    assert email.cc == ["c@example.com"]
    assert email.password == ""
    assert email.missing_fields() == []


@pytest.mark.parametrize(
    "payload, message",
    [
        ("{not json", "not valid JSON"),
        ('{"smtp_hots": "x"}', "unknown keys"),
        ("SMTP_HOTS=x", "unknown keys"),
        ("SMTP_PORT=abc", "whole number"),
        ("SMTP_LOGIN=maybe", "true or false"),
        ("just text", "KEY=VALUE"),
    ],
)
def test_email_settings_secret_errors(monkeypatch, payload, message):
    monkeypatch.setenv("EMAIL_SETTINGS", payload)
    with pytest.raises(ConfigError) as error:
        load_config(str(CONFIG_DIR))
    assert message in str(error.value)


def test_cloud_scheduler_and_health_claims_go_to_sachin(config):
    bucket, owner_id, _, line, _, rule = decide(config, MAIN, "Cloud Scheduler", "S", "Jobs", "regular", "")
    assert (bucket, owner_id, line, rule) == (BUCKET_PORTFOLIO, "sachin_thakkar", "Cloud Scheduler", "cloud_scheduler")
    from cost_reporter.normalize import LabelNormalizer

    assert LabelNormalizer(config).portfolio_id("health_claims") == "sachin_thakkar"
    assert LabelNormalizer(config).portfolio_id("Health Claims") == "sachin_thakkar"


def test_cost_drivers_ranked_with_cumulative_share(config):
    plan = plan_for(config, date(2026, 11, 22))
    runner = SampleRunner(config, plan.window_start, plan.window_end)
    raw = runner.query_df("extract_costs", "", {"start_date": plan.window_start, "end_date": plan.window_end})
    facts, _ = prepare_facts(raw, config)
    facts = enrich(facts, config)
    included = facts[facts["bucket"] != BUCKET_EXCLUDED]
    drivers = cost_drivers(included, plan)
    main = plan.main_period.label
    assert list(drivers["Rank"]) == list(range(1, len(drivers) + 1))
    assert drivers[main].is_monotonic_decreasing
    assert drivers["Cumulative share"].iloc[-1] == pytest.approx(1.0)
    assert {"Owner", "Service", "Share of total", "Change", "Change %"} <= set(drivers.columns)


class _Sent:
    def __init__(self):
        self.subjects = []

    def __call__(self, email_config, message, recipients):
        self.subjects.append(message["Subject"])


class _FakeStore:
    def __init__(self):
        self.emails = []

    def ensure(self):
        return None

    def load(self, run_date, previous_month_last_day):
        from cost_reporter.history import HistoryData

        return HistoryData()

    def already_sent(self, run_date, report_type, kind="main"):
        return any(e["run_date"] == run_date and e["report_type"] == report_type and e["kind"] == kind and e["trigger"] == TRIGGER_SCHEDULED for e in self.emails)

    def record_email(self, run_id, run_date, report_type, kind, subject, recipients, sent_at, trigger=TRIGGER_MANUAL):
        self.emails.append({"run_date": run_date, "report_type": report_type, "kind": kind, "trigger": trigger})

    def record(self, run, daily_totals):
        return None

    def record_gsu_hours(self, run_id, run_date, hourly):
        return None

    def record_gsu_daily(self, run_id, run_date, daily):
        return None

    def record_export_fields(self, run_id, run_date, fields):
        return None


def test_manual_run_does_not_block_the_scheduled_email(config, tmp_path, monkeypatch):
    email = dataclasses.replace(config.email, smtp_host="smtp.example.internal", sender="r@example.com", to=["a@example.com"], login=False)
    cfg = dataclasses.replace(config, email=email, history=dataclasses.replace(config.history, enabled=True), output_gcs_uri="")
    store = _FakeStore()
    monkeypatch.setattr(pipeline, "HistoryStore", lambda runner, config: store)
    sent = _Sent()
    monkeypatch.setattr(pipeline, "send_message", sent)
    run_date = date(2026, 12, 2)
    plan = plan_for(cfg, run_date)
    runner = SampleRunner(cfg, plan.window_start, plan.window_end)

    def run(scheduled, force=False):
        return execute_run(cfg, run_date, output_dir=str(tmp_path), runner=runner, monitoring=runner.monitoring, scheduled=scheduled, force_email=force)

    run(scheduled=False)
    assert len(sent.subjects) == 2
    run(scheduled=True)
    assert len(sent.subjects) == 4
    run(scheduled=True)
    assert len(sent.subjects) == 4
    run(scheduled=False)
    assert len(sent.subjects) == 6
    run(scheduled=True, force=True)
    assert len(sent.subjects) == 8
    triggers = [e["trigger"] for e in store.emails]
    assert triggers.count(TRIGGER_SCHEDULED) == 4 and triggers.count(TRIGGER_MANUAL) == 4


def test_history_dataset_must_exist(config):
    pytest.importorskip("google.cloud.bigquery")
    from google.api_core.exceptions import NotFound

    from cost_reporter.history import HistoryDatasetMissing, HistoryStore

    class Client:
        def get_dataset(self, name):
            raise NotFound(name)

        def create_dataset(self, *args, **kwargs):
            raise AssertionError("the job must not create datasets")

    class Runner:
        client = Client()

    store = HistoryStore(Runner(), config)
    with pytest.raises(HistoryDatasetMissing) as error:
        store.ensure()
    assert "il-gcp-prj-billing-center.finops_reporting" in str(error.value)


def test_validate_config_from_copy(tmp_path):
    target = tmp_path / "config"
    shutil.copytree(CONFIG_DIR, target)
    config = load_config(str(target))
    assert config.history.dataset == "il-gcp-prj-billing-center.finops_reporting"
