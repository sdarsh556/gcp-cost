import pytest

from cost_reporter.attribute import (
    BUCKET_CENTRAL,
    BUCKET_EXCLUDED,
    BUCKET_PORTFOLIO,
    BUCKET_UNLABELLED,
    BUCKET_UNMAPPED,
    decide,
)

MAIN = "il-gcp-prj-aiagentspace-ss"


def run(config, project, service, sku, portfolio="", cost_type="regular"):
    bucket, owner_id, owner, line, method, rule = decide(config, project, service, "SKU-ID", sku, cost_type, portfolio)
    return bucket, owner_id, line, rule


def test_support_is_central(config):
    assert run(config, "", "Support", "Enhanced Support")[0::2] == (BUCKET_CENTRAL, "Support")


def test_gsu_unlabelled_is_central(config):
    bucket, _, line, rule = run(config, MAIN, "Vertex AI", "Gemini 3.5 Flash Provisioned Throughput GSU 1 Month")
    assert (bucket, line, rule) == (BUCKET_CENTRAL, "Gemini 3.5 Flash GSU", "gsu")


def test_gsu_without_model_in_sku_uses_configured_name(config):
    assert run(config, MAIN, "Vertex AI", "Provisioned Throughput commitment")[2] == "Gemini 3.5 Flash GSU"


def test_gemini_enterprise_without_project_is_central(config):
    bucket, _, line, rule = run(config, "", "Vertex AI Search", "Gemini Enterprise Standard")
    assert (bucket, line, rule) == (BUCKET_CENTRAL, "Gemini Enterprise", "gemini_enterprise")


def test_labelled_row_never_moved_to_central(config):
    bucket, owner_id, line, _ = run(config, MAIN, "Vertex AI", "Gemini 3.5 Flash Provisioned Throughput Input", portfolio="ratan_saxena")
    assert (bucket, owner_id, line) == (BUCKET_PORTFOLIO, "ratan_saxena", "Vertex AI")


def test_gemini_enterprise_is_central(config):
    assert run(config, MAIN, "Vertex AI Search", "Gemini Enterprise Standard")[2] == "Gemini Enterprise"


def test_owner_project_wins_over_labels(config):
    bucket, owner_id, line, _ = run(config, "il-gcp-prj-transit-hub-net", "Networking", "Cloud VPN", portfolio="sachin_thakkar")
    assert (bucket, owner_id, line) == (BUCKET_PORTFOLIO, "prakash_choudhary", "Transit Project")


def test_owner_project_without_display_name_uses_id(config):
    assert run(config, "il-gcp-prj-icicilombard-uat", "Compute Engine", "E2")[2] == "il-gcp-prj-icicilombard-uat"


@pytest.mark.parametrize(
    "service, sku, owner, line",
    [
        ("Vertex AI", "Vector Search Index Serving", "sachin_thakkar", "Vector Search"),
        ("Vertex AI", "Matching Engine Index Serving", "sachin_thakkar", "Vector Search"),
        ("BigQuery", "Analysis", "sachin_thakkar", "BigQuery"),
        ("Cloud Firestore", "Read Ops", "sachin_thakkar", "Cloud Firestore"),
        ("Cloud Run", "CPU Allocation Time", "sachin_thakkar", "Cloud Run"),
        ("Cloud Storage", "Standard Storage", "sachin_thakkar", "Cloud Storage"),
        ("Compute Engine", "E2 Instance Core", "sachin_thakkar", "Compute Engine"),
        ("Backup and DR Service", "BackupDR Management", "prakash_choudhary", "Backup and DR Service"),
        ("Cloud Logging", "Log Storage", "steve_dsouza", "Cloud Logging"),
        ("Cloud Pub/Sub", "Message Delivery Basic", "steve_dsouza", "Cloud Pub/Sub"),
    ],
)
def test_unlabelled_reassignments(config, service, sku, owner, line):
    bucket, owner_id, result_line, _ = run(config, MAIN, service, sku)
    assert (bucket, owner_id, result_line) == (BUCKET_PORTFOLIO, owner, line)


def test_labelled_vector_search_keeps_owner_with_own_line(config):
    bucket, owner_id, line, _ = run(config, MAIN, "Vertex AI", "Vector Search Index Serving", portfolio="ratan_saxena")
    assert (bucket, owner_id, line) == (BUCKET_PORTFOLIO, "ratan_saxena", "Vector Search")


@pytest.mark.parametrize("service, sku", [("Vertex AI", "Gemini 3.5 Flash Text Input"), ("Secret Manager", "Secret versions")])
def test_stays_unlabelled(config, service, sku):
    bucket, owner_id, line, _ = run(config, MAIN, service, sku)
    assert (bucket, line) == (BUCKET_UNLABELLED, service)


def _frame(rows):
    import json

    import pandas as pd

    records = []
    for service, labels, amount in rows:
        records.append(
            {
                "usage_date": "2026-11-20",
                "project_id": MAIN,
                "project_name": MAIN,
                "service": service,
                "sku_id": "S",
                "sku": f"{service} usage",
                "cost_type": "regular",
                "labels_json": json.dumps([{"key": k, "value": v} for k, v in labels.items()]),
                "usage_unit": "seconds",
                "usage_amount": 10.0,
                "cost": amount,
                "cost_eff_default": amount,
                "cost_at_list": amount,
                "credits": 0.0,
                "row_count": 1,
            }
        )
    return pd.DataFrame(records)


def test_networking_split_equally(config):
    from cost_reporter.pipeline import prepare_facts

    facts, _ = prepare_facts(_frame([("Networking", {}, 100.0)]), config)
    split = facts.groupby("owner")["amount"].sum().to_dict()
    assert split == {"Sachin Thakkar": 50.0, "Ratan Saxena": 50.0}
    assert set(facts["line_item"]) == {"Networking"}
    assert facts["usage_amount"].sum() == 10.0


def test_split_weights_and_extra_portfolio(tmp_path):
    import shutil
    from pathlib import Path

    from cost_reporter.config import load_config
    from cost_reporter.pipeline import prepare_facts

    target = tmp_path / "config"
    shutil.copytree(Path(__file__).resolve().parents[1] / "config", target)
    text = (target / "rules.yaml").read_text(encoding="utf-8").replace(
        "owners: [Sachin Thakkar, Ratan Saxena]", "owners: [Sachin Thakkar, Ratan Saxena, Yatish Bhatia]\n    weights: [50, 30, 20]"
    )
    (target / "rules.yaml").write_text(text, encoding="utf-8")
    config = load_config(str(target))
    facts, _ = prepare_facts(_frame([("Networking", {}, 200.0)]), config)
    split = facts.groupby("owner")["amount"].sum().round(6).to_dict()
    assert split == {"Sachin Thakkar": 100.0, "Ratan Saxena": 60.0, "Yatish Bhatia": 40.0}


def test_default_owner_only_for_existing_services(config):
    from cost_reporter.pipeline import prepare_facts

    sachin = {"portfolio": "sachin_thakkar", "team": "t", "env": "prod", "app_owner": "a"}
    facts, _ = prepare_facts(
        _frame(
            [
                ("Secret Manager", sachin, 20.0),
                ("Secret Manager", {}, 5.0),
                ("AlloyDB", {}, 7.0),
                ("Vertex AI", {}, 9.0),
            ]
        ),
        config,
    )
    secret = facts[facts["service"] == "Secret Manager"]
    assert set(secret["owner"]) == {"Sachin Thakkar"}
    assert secret["amount"].sum() == 25.0
    assert set(secret["line_item"]) == {"Secret Manager"}
    assert facts.loc[facts["service"] == "AlloyDB", "bucket"].iloc[0] == BUCKET_UNLABELLED
    assert facts.loc[facts["service"] == "Vertex AI", "bucket"].iloc[0] == BUCKET_UNLABELLED


def test_unmapped_project(config):
    bucket, _, line, _ = run(config, "il-gcp-prj-logmon-prod", "Cloud Logging", "Log Storage")
    assert (bucket, line) == (BUCKET_UNMAPPED, "il-gcp-prj-logmon-prod")


def test_tax_excluded(config):
    assert run(config, "", "Invoice", "Tax", cost_type="tax")[0] == BUCKET_EXCLUDED


def test_attribution_totals(sample_facts):
    facts, _ = sample_facts
    regular = facts[facts["cost_type"] == "regular"]["amount"].sum()
    included = facts[facts["bucket"] != BUCKET_EXCLUDED]["amount"].sum()
    assert abs(regular - included) < 0.01
    assert facts["bucket"].notna().all()
    main = facts[(facts["project_id"] == MAIN) & (facts["bucket"] != BUCKET_EXCLUDED)]
    assert set(main["bucket"]) <= {BUCKET_CENTRAL, BUCKET_PORTFOLIO, BUCKET_UNLABELLED}
