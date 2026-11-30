import dataclasses
import json
from datetime import date, datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest

from cost_reporter import gsu
from cost_reporter.analysis import enrich
from cost_reporter.attribute import BUCKET_EXCLUDED
from cost_reporter.genai import classify_token_type, is_cache_storage, parse_model, parse_tier, token_category
from cost_reporter.pipeline import plan_for, prepare_facts
from cost_reporter.tokens import league

MAIN = "il-gcp-prj-aiagentspace-ss"


@pytest.mark.parametrize(
    "sku, category",
    [
        ("Gemini 3.5 Flash Regional Text Input - Predictions", "input"),
        ("Gemini 3.5 Flash Regional Text Output - Predictions", "output"),
        ("Gemini 3.5 Flash Regional Text Input Caching", "cached_input"),
        ("Gemini 3.5 Flash Regional Image Input Caching", "cached_input"),
        ("Gemini 3.5 Flash Regional Image Input - Predictions", "input"),
        ("Gemini 3.5 Pro Thinking Output", "thinking"),
        ("Gemini 3.5 Flash Text Input Caching Storage", ""),
    ],
)
def test_token_categories(sku, category):
    assert token_category(classify_token_type(sku)) == category


def test_storage_and_model_and_tier():
    assert is_cache_storage("Gemini 3.5 Flash Image Input Caching Storage")
    assert parse_model("Gemini 3.5 Flash Regional Image Input - Predictions") == "Gemini 3.5 Flash"
    assert parse_model("Gemini 3.5 Flash Lite Regional Text Input") == "Gemini 3.5 Flash Lite"
    assert parse_tier("Gemini 3.5 Flash Regional Text Input - Predictions") == "Regional"
    assert parse_tier("Gemini 3.5 Flash Batch Text Input") == "Batch"


def billing_row(day, sku, unit, pricing_unit, amount, cost, labels=None):
    return {
        "usage_date": day,
        "project_id": MAIN,
        "project_name": MAIN,
        "service": "Vertex AI",
        "sku_id": sku[:8],
        "sku": sku,
        "cost_type": "regular",
        "labels_json": json.dumps([{"key": k, "value": v} for k, v in (labels or {"portfolio": "ratan_saxena"}).items()]),
        "usage_unit": unit,
        "pricing_unit": pricing_unit,
        "usage_amount": amount,
        "cost": cost,
        "cost_eff_default": cost,
        "cost_at_list": cost,
        "credits": 0.0,
        "row_count": 1,
    }


def test_requests_unit_counts_as_tokens_and_storage_does_not(config):
    day = date(2026, 11, 20)
    rows = [
        billing_row(day, "Gemini 3.5 Flash Regional Text Input - Predictions", "requests", "count", 1_000_000, 157.0),
        billing_row(day, "Gemini 3.5 Flash Regional Text Output - Predictions", "requests", "count", 100_000, 94.3),
        billing_row(day, "Gemini 3.5 Flash Regional Text Input Caching", "requests", "count", 500_000, 7.8),
        billing_row(day, "Gemini 3.5 Flash Text Input Caching Storage", "seconds", "hour", 9_999_999, 50.0),
        billing_row(day, "Gemini 3.5 Flash Regional Video Input", "minutes", "minute", 10, 5.0),
    ]
    facts, _ = prepare_facts(pd.DataFrame(rows), config)
    facts = enrich(facts, config)
    assert facts["tokens"].sum() == 1_600_000
    assert facts["is_cache_storage"].sum() == 1
    assert facts["token_unrecognised"].sum() == 1
    included = facts[facts["bucket"] != BUCKET_EXCLUDED]
    table = league(included[included["is_token"]], ["owner_label"], plan_for(config, date(2026, 11, 22)).period("day"))
    ratan = table[table["owner_label"] == "Ratan Saxena"].iloc[0]
    assert ratan["Input tokens"] == 1_000_000
    assert ratan["Cached input tokens"] == 500_000
    assert ratan["Output tokens"] == 100_000
    assert ratan["Cost per 1M output tokens"] == pytest.approx(943.0)
    assert ratan["Cache ratio"] == pytest.approx(500_000 / 1_500_000)


def minutes_frame(start, values):
    index = pd.date_range(pd.Timestamp(start), periods=len(values), freq="min")
    dedicated, spillover, shared = zip(*values)
    return pd.DataFrame({"minute": index, "dedicated": dedicated, "spillover": spillover, "shared": shared})


def test_scenarios_and_marginal_values():
    per_gsu = 100.0
    rows = [(200.0, 100.0, 0.0)] * 30 + [(50.0, 0.0, 0.0)] * 30
    m = minutes_frame("2026-11-20T00:00:00Z", rows)
    m["per_gsu_capacity"] = per_gsu
    m["gsu_limit"] = 2.0
    price = 1.0
    gsu_cost = 2 * 60 * 1.5
    table, marginal, meta = gsu._scenarios(m, price, gsu_cost, 4)
    assert meta["current"] == 2
    row0 = table[table["GSUs"] == 0].iloc[0]
    assert row0["Total cost"] == pytest.approx((300 * 30 + 50 * 30) * price)
    row3 = table[table["GSUs"] == 3].iloc[0]
    assert row3["Spillover (units)"] == pytest.approx(0.0)
    assert row3["GSU cost"] == pytest.approx(3 * 60 * 1.5)
    first = marginal[marginal["GSU number"] == 1].iloc[0]
    assert first["Units served"] == pytest.approx(100 * 30 + 50 * 30)
    third = marginal[marginal["GSU number"] == 3].iloc[0]
    assert third["Units served"] == pytest.approx(100 * 30)
    assert third["Minutes with work"] == 30
    assert meta["best"] == 3
    assert table.loc[table["GSUs"] == 3, "Total cost"].iloc[0] == pytest.approx(270.0)
    assert table.loc[table["GSUs"] == 2, "Difference from current"].iloc[0] == pytest.approx(0.0)


def test_shared_attribution_confirms_and_estimates(config):
    start = datetime(2026, 11, 19, 19, 0, tzinfo=timezone.utc)
    idle_hour = [(1000.0, 0.0, 200.0)] * 60
    busy_hour = [(4000.0, 3000.0, 600.0)] * 60
    m = minutes_frame(start, idle_hour + busy_hour)
    m["hour"] = m["minute"].dt.floor("h")
    m["capacity"] = 4000.0
    m["avoidable_shared"] = np.minimum(m["shared"], (m["capacity"] - m["dedicated"]).clip(lower=0))
    m["usage_date"] = gsu._local_date(m["hour"], config.timezone)

    def team(hour, portfolio, team_name, units):
        return {
            "usage_hour": hour,
            "usage_date": gsu._local_date(pd.Series([hour]), config.timezone).iloc[0],
            "portfolio": portfolio,
            "team": team_name,
            "tokens": units,
            "units_raw": units,
            "amount": units * 0.001,
            "in_region": True,
            "region": "asia-south1",
        }

    h0 = pd.Timestamp(start)
    h1 = pd.Timestamp(start + timedelta(hours=1))
    billing = pd.DataFrame(
        [
            team(h0, "Ratan Saxena", "health_ai", 12000.0),
            team(h1, "Ratan Saxena", "health_ai", 36000.0),
            team(h1, "Sachin Thakkar", "genai_platform", 180000.0),
        ]
    )
    period = plan_for(config, date(2026, 11, 22)).period("day")
    config = dataclasses.replace(config, gsu=dataclasses.replace(config.gsu, classification_min_tokens=0))
    teams, outside, info = gsu.attribute_shared(m, billing, period, config)
    assert info["headroom_hours"] == 1
    by_team = teams.set_index("Team")
    assert by_team.loc["health_ai", "Classification"] == gsu.CLASS_SHARED_ONLY
    assert by_team.loc["health_ai", "Confirmed shared tokens"] == pytest.approx(12000.0)
    assert by_team.loc["health_ai", "Estimated shared tokens"] == pytest.approx(48000.0)
    assert by_team.loc["genai_platform", "Classification"] == gsu.CLASS_SPILLOVER
    assert by_team.loc["genai_platform", "Estimated shared tokens"] == pytest.approx(0.0)


def test_report_without_monitoring_still_builds(config, tmp_path):
    from cost_reporter.analysis import build_report
    from cost_reporter.pipeline import collect_extras
    from cost_reporter.sample import SampleRunner

    plan = plan_for(config, date(2026, 11, 22))
    runner = SampleRunner(config, plan.window_start, plan.window_end)

    class Broken:
        def fetch(self, start, end):
            raise RuntimeError("permission denied")

    extras = collect_extras(runner, config, plan, Broken())
    assert extras.gsu.monitoring is None and "permission denied" in extras.gsu.monitoring_error
    raw = runner.query_df("extract_costs", "", {"start_date": plan.window_start, "end_date": plan.window_end})
    facts, _ = prepare_facts(raw, config)
    report = build_report(facts, plan, config, extras)
    sheet = next(s for s in report.sheets if s.name == "GSU Economics")
    assert "permission denied" in sheet.blocks[0].df.iloc[0, 0]
    assert any("GSU economics not produced" in f for f in report.flags)


def test_sample_gsu_economics(config, tmp_path):
    from cost_reporter.pipeline import generate
    from cost_reporter.sample import SampleRunner

    plan = plan_for(config, date(2026, 11, 22))
    runner = SampleRunner(config, plan.window_start, plan.window_end)
    report, _, _ = generate(config, runner, plan, tmp_path, monitoring=runner.monitoring)
    result = report.extra["gsu"]
    assert result.available
    mtd = result.actuals.iloc[-1]
    assert 0.6 < mtd["Utilisation"] < 0.75
    assert mtd["Pay-as-you-go price per 1M units"] == pytest.approx(157.1, rel=0.01)
    classes = dict(zip(result.teams["Team"], result.teams["Classification"]))
    assert classes["health_ai"] == gsu.CLASS_SHARED_ONLY
    assert classes["faq_bot_team"] == gsu.CLASS_SHARED_ONLY
    assert classes["genai_platform"] == gsu.CLASS_SPILLOVER
    assert classes["underwriting_ai"] == gsu.CLASS_SPILLOVER
    assert classes["geo_ai"] == gsu.CLASS_OUTSIDE
    calibration = result.sheet.blocks[-1].df.set_index("Item")
    factor = float(calibration.loc["Calibration factor (Monitoring pay-as-you-go units / weighted billed tokens)", "Detail"])
    assert factor == pytest.approx(1.0, abs=0.01)
    tokens = report.extra["tokens_email"]
    assert tokens["Owner"].iloc[0] == "Sachin Thakkar"
    assert (tokens[[c for c in tokens.columns if c.startswith("Tokens (M)")]] > 0).any(axis=1).all()


def test_hour_window_matches_ist_days():
    start, end = gsu.hour_window("Asia/Kolkata", date(2026, 11, 20), date(2026, 11, 20))
    assert start == datetime(2026, 11, 19, 19, 0, tzinfo=timezone.utc)
    assert end == datetime(2026, 11, 20, 19, 0, tzinfo=timezone.utc)
    assert (end - start) == timedelta(hours=24)
