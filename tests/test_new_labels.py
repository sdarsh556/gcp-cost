import json
from datetime import date
from pathlib import Path

import pandas as pd

from cost_reporter import new_labels
from cost_reporter.analysis import enrich
from cost_reporter.attribute import BUCKET_EXCLUDED, BUCKET_PORTFOLIO, BUCKET_UNMAPPED
from cost_reporter.config import load_config
from cost_reporter.pipeline import owner_mapping_warnings, plan_for, prepare_facts

MAIN = "il-gcp-prj-aiagentspace-ss"
CONFIG_DIR = Path(__file__).resolve().parents[1] / "config"


def row(day, labels, project=MAIN, amount=10.0):
    return {
        "usage_date": day,
        "project_id": project,
        "project_name": project,
        "service": "Vertex AI",
        "sku_id": "A",
        "sku": "Gemini 3.5 Flash Regional Text Input",
        "cost_type": "regular",
        "labels_json": json.dumps([{"key": k, "value": v} for k, v in labels.items()]),
        "usage_unit": "count",
        "usage_amount": 1.0,
        "cost": amount,
        "cost_eff_default": amount,
        "cost_at_list": amount,
        "credits": 0.0,
        "row_count": 1,
    }


def checks_for(config, rows, run_date):
    facts, _ = prepare_facts(pd.DataFrame(rows), config)
    facts = enrich(facts, config)
    included = facts[facts["bucket"] != BUCKET_EXCLUDED]
    return new_labels.compute(included, plan_for(config, run_date), config)


def test_daily_new_label_against_previous_day(config):
    base = {"portfolio": "ratan_saxena", "team": "motor_ai", "env": "prod"}
    rows = [
        row(date(2026, 11, 19), base),
        row(date(2026, 11, 20), base),
        row(date(2026, 11, 20), {"portfolio": "Ratan Saxena", "team": "motor_ai", "env": "PROD"}),
        row(date(2026, 11, 20), {"portfolio": "ratan_saxena", "team": "fraud_ai", "env": "prod", "data_type": "pii"}),
        row(date(2026, 11, 20), {"team": "ignored_owner_project"}, project="il-gcp-prj-transit-hub-net"),
    ]
    checks = checks_for(config, rows, date(2026, 11, 22))
    assert [c.name for c in checks] == ["Day"]
    day = checks[0]
    assert set(zip(day.detail["Label key"], day.detail["Label value"])) == {("team", "fraud_ai"), ("data_type", "pii")}
    assert day.new_keys == 1
    assert day.first_time == 2


def test_label_that_skipped_a_day_is_marked_as_seen_before(config):
    labels = {"portfolio": "yatish_bhatia", "data_type": "batch"}
    rows = [
        row(date(2026, 11, 14), labels),
        row(date(2026, 11, 19), {"portfolio": "yatish_bhatia"}),
        row(date(2026, 11, 20), labels),
    ]
    day = checks_for(config, rows, date(2026, 11, 22))[0]
    detail = day.detail.set_index(["Label key", "Label value"])
    assert detail.loc[("data_type", "batch"), "Seen earlier in window"] == "Yes"
    assert day.first_time == 0


def test_weekly_run_has_day_and_week_checks(config):
    rows = [
        row(date(2026, 11, 3), {"portfolio": "sachin_thakkar", "team": "a"}),
        row(date(2026, 11, 10), {"portfolio": "sachin_thakkar", "team": "b"}),
        row(date(2026, 11, 13), {"portfolio": "sachin_thakkar", "team": "b"}),
        row(date(2026, 11, 14), {"portfolio": "sachin_thakkar", "team": "b"}),
    ]
    checks = checks_for(config, rows, date(2026, 11, 16))
    assert [c.name for c in checks] == ["Day", "Week"]
    day, week = checks
    assert day.count == 0
    assert set(zip(week.detail["Label key"], week.detail["Label value"])) == {("team", "b")}
    assert week.current.label == "Week 08-14 Nov 2026"


def test_biu_labels_counted(config):
    rows = [row(date(2026, 11, 20), {"app_name": "biu", "env": "prod"}, project="il-gcp-prj-biu-prod")]
    day = checks_for(config, rows, date(2026, 11, 22))[0]
    assert set(day.detail["Label key"]) == {"application", "env"}


def test_monthly_check_compares_months(config):
    rows = [
        row(date(2026, 10, 5), {"portfolio": "sachin_thakkar", "team": "old_team"}),
        row(date(2026, 11, 30), {"portfolio": "sachin_thakkar", "team": "new_team"}),
    ]
    checks = checks_for(config, rows, date(2026, 12, 2))
    assert [c.name for c in checks] == ["Month"]
    month = checks[0]
    assert set(zip(month.detail["Label key"], month.detail["Label value"])) == {("team", "new_team")}
    assert set(zip(month.missing["Label key"], month.missing["Label value"])) == {("team", "old_team")}


def test_missing_labels_against_previous_day(config):
    rows = [
        row(date(2026, 11, 19), {"portfolio": "ratan_saxena", "team": "motor_ai", "env": "prod", "data_type": "pii"}),
        row(date(2026, 11, 19), {"portfolio": "yatish_bhatia", "team": "muse"}),
        row(date(2026, 11, 20), {"portfolio": "ratan_saxena", "team": "motor_ai", "env": "uat"}),
    ]
    day = checks_for(config, rows, date(2026, 11, 22))[0]
    missing = day.missing.set_index(["Label key", "Label value"])
    assert set(missing.index) == {("env", "prod"), ("data_type", "pii"), ("portfolio", "yatish_bhatia"), ("team", "muse")}
    assert missing.loc[("env", "prod"), "Key still used"] == "Yes, with other values"
    assert missing.loc[("data_type", "pii"), "Key still used"] == "No, key missing"
    assert str(missing.loc[("team", "muse"), "Last date seen"]) == "2026-11-19"
    assert day.missing_count == 4
    assert "4 missing label(s)" in day.headline


def test_owner_added_to_config_leaves_unmapped(tmp_path):
    import shutil

    target = tmp_path / "config"
    shutil.copytree(CONFIG_DIR, target)
    project = "il-gcp-prj-unit-test-only"
    rows = [row(date(2026, 11, 20), {}, project=project)]
    before, _ = prepare_facts(pd.DataFrame(rows), load_config(str(target)))
    assert before["bucket"].iloc[0] == BUCKET_UNMAPPED
    with (target / "project_owners.yaml").open("a", encoding="utf-8") as handle:
        handle.write(f"\n{project}: Steve Dsouza\nsys-unit-test: \"\"\n")
    config = load_config(str(target))
    after, _ = prepare_facts(pd.DataFrame(rows), config)
    assert after["bucket"].iloc[0] == BUCKET_PORTFOLIO
    assert after["owner"].iloc[0] == "Steve Dsouza"
    assert "sys-unit-test" in config.unassigned_projects


def test_draft_owners_missing_from_config_are_flagged(config, tmp_path):
    (tmp_path / "project_owners.draft.yaml").write_text(
        'il-gcp-prj-transit-hub-net: Prakash Choudhary\nil-gcp-prj-unit-test-only: Steve Dsouza\nsys-1: ""\n', encoding="utf-8"
    )
    warnings = [w for w in owner_mapping_warnings(config, tmp_path) if "draft" in w]
    assert len(warnings) == 1
    assert "il-gcp-prj-unit-test-only" in warnings[0]
    assert "transit" not in warnings[0]
