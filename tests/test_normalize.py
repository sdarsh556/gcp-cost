import json

import pandas as pd

from cost_reporter.normalize import IGNORED, INDEPENDENT, LabelNormalizer, suggest_key_alias, suggest_portfolio_aliases


def labels(**pairs):
    return json.dumps([{"key": k, "value": v} for k, v in pairs.items()])


def test_key_aliases(config):
    normalizer = LabelNormalizer(config)
    assert normalizer.key_info("Environment")[0] == "env"
    assert normalizer.key_info("APP-NAME")[0] == "application"
    assert normalizer.key_info("application_owner")[0] == "app_owner"
    assert normalizer.key_info("goog-managed-by")[0] == IGNORED
    assert normalizer.key_info("data_type")[0] == INDEPENDENT


def test_portfolio_variants_merge(config):
    normalizer = LabelNormalizer(config)
    for value in ("Ratan Saxena", "ratan_saxena", "RATAN-SAXENA", "ratansaxena", " ratan saxena "):
        assert normalizer.portfolio_id(value) == "ratan_saxena"
    assert normalizer.portfolio_id("") is None


def test_parse_full_label_set(config):
    info = LabelNormalizer(config).parse(
        labels(portfolio="Sachin Thakkar", environment="Production", team="GenAI Platform", app_name="Claims-Assist", application_owner="amit", data_type="PII")
    )
    assert info.portfolio == "sachin_thakkar"
    assert info.portfolio_raw == "Sachin Thakkar"
    assert info.env == "prod" and info.env_known
    assert info.team == "genai_platform"
    assert info.application == "claims_assist"
    assert info.app_owner == "amit"
    assert info.independent == {"data_type": "pii"}
    assert not info.conflicts


def test_conflicting_env_keys(config):
    info = LabelNormalizer(config).parse(labels(portfolio="x", env="prod", environment="uat"))
    assert info.env == "prod"
    assert info.conflicts and info.conflicts[0].startswith("env")


def test_unknown_env_value_flagged(config):
    info = LabelNormalizer(config).parse(labels(portfolio="x", env="qa"))
    assert info.env == "qa"
    assert info.env_known is False


def test_labels_without_portfolio(config):
    info = LabelNormalizer(config).parse(labels(team="bots", app="faq"))
    assert info.portfolio is None
    assert info.has_any


def test_only_ignored_labels_count_as_unlabelled(config):
    info = LabelNormalizer(config).parse(labels(**{"goog-managed-by": "cloudrun"}))
    assert info.has_any is False


def test_unknown_variants_merged_by_separators(config):
    normalizer = LabelNormalizer(config)
    frame = pd.DataFrame(
        {
            "labels_json": [labels(portfolio="new_owner"), labels(portfolio="NewOwner"), labels(portfolio="other")],
            "amount": [100.0, 5.0, 1.0],
        }
    )
    out = normalizer.annotate(frame)
    assert list(out["lp_portfolio"]) == ["new_owner", "new_owner", "other"]
    assert normalizer.variant_merges == {"newowner": "new_owner"}


def test_suggestions(config):
    suggestions = suggest_portfolio_aliases({"ratan_saxsena": 10.0, "ratan_saxena": 1000.0}, config.known_portfolio_ids())
    assert suggestions == [("ratan_saxsena", "ratan_saxena", 10.0)]
    assert suggest_key_alias("enviroment", config.key_aliases) == "env"
    assert suggest_key_alias("data_type", config.key_aliases) is None
