import shutil
from datetime import date
from pathlib import Path

import pytest

from cost_reporter import queries
from cost_reporter.bq import used_params
from cost_reporter.config import ConfigError, load_config
from cost_reporter.genai import classify_token_type, parse_model
from cost_reporter.pipeline import expected_hours

CONFIG_DIR = Path(__file__).resolve().parents[1] / "config"


def copy_config(tmp_path):
    target = tmp_path / "config"
    shutil.copytree(CONFIG_DIR, target)
    return target


def test_project_owner_file_is_flat(config):
    assert config.project_owners["il-gcp-prj-transit-hub-net"] == "prakash_choudhary"
    assert config.owner_display("prakash_choudhary") == "Prakash Choudhary"


def test_owner_name_any_spelling(tmp_path):
    target = copy_config(tmp_path)
    (target / "project_owners.yaml").write_text("il-gcp-prj-new: steve dsouza\nil-gcp-prj-empty:\nil-gcp-prj-biu-prod: Parag Lokhande\nil-gcp-prj-biu-uat: Parag Lokhande\n", encoding="utf-8")
    config = load_config(str(target))
    assert config.project_owners == {"il-gcp-prj-new": "steve_dsouza", "il-gcp-prj-biu-prod": "parag_lokhande", "il-gcp-prj-biu-uat": "parag_lokhande"}


def test_main_project_cannot_be_owner_mapped(tmp_path):
    target = copy_config(tmp_path)
    with (target / "project_owners.yaml").open("a", encoding="utf-8") as handle:
        handle.write("il-gcp-prj-aiagentspace-ss: Sachin Thakkar\n")
    with pytest.raises(ConfigError):
        load_config(str(target))


def test_invalid_regex_reported(tmp_path):
    target = copy_config(tmp_path)
    text = (target / "rules.yaml").read_text(encoding="utf-8").replace("'(?i)vector search|matching engine'", "'(unclosed'", 1)
    (target / "rules.yaml").write_text(text, encoding="utf-8")
    with pytest.raises(ConfigError) as error:
        load_config(str(target))
    assert "invalid regular expression" in str(error.value)


def test_queries_reference_expected_params(config):
    sql = queries.extract_costs(config)
    assert "@tz" in sql and "@start_date" in sql and "@end_date" in sql and "@partition_start" in sql
    assert config.billing_table in sql
    params = queries.window_params(config, date(2026, 10, 1), date(2026, 11, 20))
    assert params["partition_start"] == date(2026, 9, 28)
    assert set(used_params(sql, {**params, "unused": 1})) == {"start_date", "end_date", "tz", "partition_start"}
    resources = queries.unlabelled_resources(config)
    assert "@portfolio_keys" in resources and "@main_project" in resources
    assert set(queries.discovery_queries(config)) >= {"projects", "label_keys", "main_unlabelled_skus", "cost_measures", "schema"}


def test_expected_hours_ist_and_pacific():
    assert expected_hours(date(2026, 11, 20), "Asia/Kolkata")[0] == 24
    assert expected_hours(date(2026, 11, 1), "America/Los_Angeles")[0] == 25
    assert expected_hours(date(2026, 3, 8), "America/Los_Angeles")[0] == 23
    assert expected_hours(date(2026, 11, 20), "UTC")[0] == 24


@pytest.mark.parametrize(
    "sku, model, token_type",
    [
        ("Gemini 3.5 Flash Regional Text Input - Predictions", "Gemini 3.5 Flash", "Text Input"),
        ("Gemini 3.5 Flash Regional Cached Text Input - Predictions", "Gemini 3.5 Flash", "Cached Text Input"),
        ("Gemini 2.5 Flash-Lite Text Output", "Gemini 2.5 Flash Lite", "Text Output"),
        ("Gemini 3.5 Pro Thinking Output", "Gemini 3.5 Pro", "Thinking Output"),
        ("Vector Search Index Serving", None, None),
    ],
)
def test_genai_parsing(sku, model, token_type):
    assert parse_model(sku) == model
    assert classify_token_type(sku) == token_type
