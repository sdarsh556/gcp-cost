import dataclasses
import shutil
from datetime import date, datetime, timezone
from pathlib import Path

import pandas as pd
import pytest

from cost_reporter import gsu_split
from cost_reporter.attribute import BUCKET_CENTRAL, METHOD_CENTRAL_UNIT
from cost_reporter.config import ConfigError, GsuOrder, load_config
from cost_reporter.pipeline import generate, plan_for, prepare_facts
from cost_reporter.sample import GSU_SKU, LITE, MAIN, SampleGsu, SampleRunner

CONFIG_DIR = Path(__file__).resolve().parents[1] / "config"
FLASH = "gemini-3.5-flash"
FLASH_LITE = "gemini-3.5-flash-lite"
REGION = "asia-south1"
LITE_START = datetime(2026, 12, 2, 18, 30, tzinfo=timezone.utc)
FLASH_DROP = datetime(2026, 12, 3, 6, 16, tzinfo=timezone.utc)
RUN_DATE = date(2026, 12, 6)


def _fee_rows(rows):
    records = []
    for day, sku, cost, gsu_days in rows:
        records.append(
            {
                "usage_date": pd.Timestamp(day),
                "project_id": MAIN,
                "project_name": MAIN,
                "service": "Vertex AI",
                "sku_id": sku[:8],
                "sku": sku,
                "cost_type": "regular",
                "labels_json": "[]",
                "usage_unit": "seconds",
                "pricing_unit": "month",
                "usage_amount": gsu_days * 86400.0,
                "cost": cost,
                "cost_eff_default": cost,
                "cost_at_list": cost,
                "credits": 0.0,
                "row_count": 24,
            }
        )
    return pd.DataFrame(records)


def _central(report, label):
    return {row.group: row.values.get(label, 0.0) for row in report.management if row.section == "central"}


def _changeover_report(config, tmp_path):
    gsus = [SampleGsu(gsus=6, changes=[(FLASH_DROP, 3)]), SampleGsu(start=LITE_START, gsus=3, **LITE)]
    plan = plan_for(config, RUN_DATE)
    runner = SampleRunner(config, plan.window_start, plan.window_end, gsus=gsus)
    report, _, _ = generate(config, runner, plan, tmp_path, monitoring=runner.monitoring)
    raw = runner.raw
    fee = raw[raw["sku"] == GSU_SKU].copy()
    fee["usage_date"] = pd.to_datetime(fee["usage_date"])
    return report, plan, fee


def test_fee_is_split_into_one_line_per_model(config, tmp_path):
    report, plan, fee = _changeover_report(config, tmp_path)
    mtd = plan.main_period
    lines = _central(report, mtd.label)
    assert {"Gemini 3.5 Flash GSU", "Gemini 3.5 Flash Lite GSU"} <= set(lines)
    billed = float(fee[(fee["usage_date"] >= pd.Timestamp(mtd.start)) & (fee["usage_date"] <= pd.Timestamp(mtd.end))]["cost_eff_default"].sum())
    assert lines["Gemini 3.5 Flash GSU"] + lines["Gemini 3.5 Flash Lite GSU"] == pytest.approx(billed, abs=0.01)
    assert not any("could not be split" in f or "could not be assigned" in f for f in report.flags)

    split = next(b for b in report.extra["gsu"].sheets[1].blocks if b.title.startswith("GSU fee by model and day")).df
    dec1 = split[split["Date"] == date(2026, 12, 1)]
    assert list(dec1["Line in the Management View"]) == ["Gemini 3.5 Flash GSU"]
    dec2 = split[split["Date"] == date(2026, 12, 2)].set_index("Line in the Management View")
    assert dec2.loc["Gemini 3.5 Flash Lite GSU", "Share of the day's fee"] == pytest.approx(42 / 183, rel=1e-6)
    assert set(dec2["GSU-hours from"]) == {gsu_split.SOURCE_MONITORING}
    dec2_fee = float(fee[fee["usage_date"] == pd.Timestamp("2026-12-02")]["cost_eff_default"].sum())
    assert float(dec2["GSU fee"].sum()) == pytest.approx(dec2_fee, abs=0.01)

    actuals = report.extra["gsu"].actuals
    mtd_rows = actuals[actuals["Period"] == mtd.label].set_index("Model")
    assert mtd_rows.loc[FLASH_LITE, "GSU cost"] == pytest.approx(lines["Gemini 3.5 Flash Lite GSU"], abs=0.01)
    assert mtd_rows.loc[FLASH, "GSU cost"] == pytest.approx(lines["Gemini 3.5 Flash GSU"], abs=0.01)


def test_a_failed_split_keeps_one_line_and_the_report_runs(config, tmp_path, monkeypatch):
    normal, plan, _ = _changeover_report(config, tmp_path / "normal")

    def broken(*args, **kwargs):
        raise RuntimeError("simulated failure")

    monkeypatch.setattr(gsu_split, "_split_rows", broken)
    report, _, _ = _changeover_report(config, tmp_path / "broken")
    lines = _central(report, plan.main_period.label)
    assert "Gemini 3.5 Flash GSU" in lines and "Gemini 3.5 Flash Lite GSU" not in lines
    assert any("could not be split by model" in f and "total is unchanged" in f for f in report.flags)
    assert report.grand_totals == pytest.approx(normal.grand_totals)


def test_split_that_does_not_add_up_falls_back(config, monkeypatch):
    plan = plan_for(config, RUN_DATE)
    facts, _ = prepare_facts(_fee_rows([("2026-12-03", GSU_SKU, 300.0, 6.0)]), config)
    original = gsu_split._split_rows

    def lossy(*args, **kwargs):
        out, flags, summary = original(*args, **kwargs)
        out.loc[out.index[0], "amount"] -= 5.0
        return out, flags, summary

    monkeypatch.setattr(gsu_split, "_split_rows", lossy)
    out, flags, _ = gsu_split.split_gsu_fee(facts, plan, config)
    assert float(out["amount"].sum()) == pytest.approx(300.0)
    assert any("could not be split by model" in f for f in flags)


def test_renamed_fee_sku_is_found_by_its_unit(config):
    plan = plan_for(config, RUN_DATE)
    sku = "Agent Platform Models: Reserved model capacity 3 month"
    facts, _ = prepare_facts(_fee_rows([("2026-12-03", sku, 300.0, 6.0)]), config)
    row = facts.iloc[0]
    assert (row["bucket"], row["rule_id"], row["method"]) == (BUCKET_CENTRAL, "gsu", METHOD_CENTRAL_UNIT)
    _, flags, _ = gsu_split.split_gsu_fee(facts, plan, config)
    assert any("identified by its billing unit" in f and sku in f for f in flags)


def test_unknown_model_days_get_their_own_line(config):
    plan = plan_for(config, RUN_DATE)
    cfg = dataclasses.replace(config, gsu_orders=[], gsu_orders_loaded=False)
    facts, _ = prepare_facts(_fee_rows([("2026-12-03", GSU_SKU, 300.0, 6.0)]), cfg)
    out, flags, _ = gsu_split.split_gsu_fee(facts, plan, cfg)
    assert list(out["line_item"]) == [gsu_split.UNIDENTIFIED]
    assert float(out["amount"].sum()) == pytest.approx(300.0)
    assert any("could not be assigned to a model" in f for f in flags)


def _orders_config(config, orders):
    return dataclasses.replace(config, gsu_orders=orders, gsu_orders_loaded=True)


def test_orders_with_times_split_the_change_day(config):
    plan = plan_for(config, RUN_DATE)
    orders = [
        GsuOrder("F1", FLASH, REGION, 6, "3 months", date(2026, 10, 26), date(2026, 12, 2), end_at=datetime(2026, 12, 2, 22, 16)),
        GsuOrder("F1", FLASH, REGION, 3, "3 months", date(2026, 12, 2), date(2027, 1, 26), start_at=datetime(2026, 12, 2, 22, 16)),
        GsuOrder("L1", FLASH_LITE, REGION, 3, "3 months", date(2026, 12, 2), date(2027, 3, 2), start_at=datetime(2026, 12, 2, 10, 30)),
    ]
    cfg = _orders_config(config, orders)
    facts, _ = prepare_facts(_fee_rows([("2026-12-01", GSU_SKU, 300.0, 6.0), ("2026-12-02", GSU_SKU, 400.0, 7.47)]), cfg)
    out, flags, summary = gsu_split.split_gsu_fee(facts, plan, cfg)
    assert flags == []
    day2 = out[out["usage_date"] == pd.Timestamp("2026-12-02")].set_index("line_item")["amount"]
    flash_hours = 6 * (22 + 16 / 60) + 3 * (1 + 44 / 60)
    lite_hours = 3 * 13.5
    assert day2["Gemini 3.5 Flash Lite GSU"] == pytest.approx(400.0 * lite_hours / (flash_hours + lite_hours))
    assert float(day2.sum()) == pytest.approx(400.0)
    day1 = out[out["usage_date"] == pd.Timestamp("2026-12-01")]
    assert list(day1["line_item"]) == ["Gemini 3.5 Flash GSU"]
    assert set(summary["source"]) == {gsu_split.SOURCE_ORDERS}


def test_each_term_is_split_only_among_its_models(config):
    plan = plan_for(config, RUN_DATE)
    orders = [
        GsuOrder("F1", FLASH, REGION, 3, "3 months", date(2026, 12, 1), date(2027, 3, 1)),
        GsuOrder("L1", FLASH_LITE, REGION, 3, "1 year", date(2026, 12, 1), date(2027, 12, 1)),
    ]
    cfg = _orders_config(config, orders)
    rows = [("2026-12-03", "Provisioned Throughput 3 month Non Global", 300.0, 3.0), ("2026-12-03", "Provisioned Throughput 1 Year", 200.0, 3.0)]
    facts, _ = prepare_facts(_fee_rows(rows), cfg)
    out, flags, _ = gsu_split.split_gsu_fee(facts, plan, cfg)
    by_line = out.groupby("line_item")["amount"].sum()
    assert by_line["Gemini 3.5 Flash GSU"] == pytest.approx(300.0)
    assert by_line["Gemini 3.5 Flash Lite GSU"] == pytest.approx(200.0)
    assert flags == []


def test_history_is_used_before_the_orders_file(config):
    plan = plan_for(config, RUN_DATE)
    cfg = _orders_config(config, [GsuOrder("F1", FLASH, REGION, 6, "3 months", date(2026, 11, 1), date(2027, 1, 1))])
    history = pd.DataFrame({"usage_date": [pd.Timestamp("2026-11-20")] * 2, "model": [FLASH, FLASH_LITE], "gsus": [4.0, 2.0]})
    facts, _ = prepare_facts(_fee_rows([("2026-11-20", GSU_SKU, 600.0, 6.0)]), cfg)
    out, _, summary = gsu_split.split_gsu_fee(facts, plan, cfg, history=history)
    by_line = out.set_index("line_item")["amount"]
    assert by_line["Gemini 3.5 Flash Lite GSU"] == pytest.approx(200.0)
    assert set(summary["source"]) == {gsu_split.SOURCE_HISTORY}


def test_line_names_follow_the_model(config):
    assert gsu_split.line_name(FLASH_LITE, config) == "Gemini 3.5 Flash Lite GSU"
    assert gsu_split.line_name("gemini-4-pro-preview-05-2027", config) == "Gemini 4 Pro GSU"
    named = dataclasses.replace(config, gsu=dataclasses.replace(config.gsu, model_names={FLASH_LITE: "Flash-Lite"}, line_name="GSU: {model}"))
    assert gsu_split.line_name(FLASH_LITE, named) == "GSU: Flash-Lite"


def test_orders_file_accepts_times_and_rejects_overlaps(tmp_path):
    target = tmp_path / "config"
    shutil.copytree(CONFIG_DIR, target)
    body = (
        "orders:\n"
        "  - order: '1'\n    model: gemini-3.5-flash\n    region: asia-south1\n    gsus: 6\n    term: 3 months\n    start: 2026-10-26\n    end: '2026-12-02 22:16'\n"
        "  - order: '1'\n    model: gemini-3.5-flash\n    region: asia-south1\n    gsus: 3\n    term: 3 months\n    start: '2026-12-02 22:16'\n    end: 2027-01-26\n"
    )
    (target / "gsu_orders.yaml").write_text(body, encoding="utf-8")
    config = load_config(str(target))
    first, second = config.gsu_orders
    assert first.end_at == datetime(2026, 12, 2, 22, 16) and second.start_at == datetime(2026, 12, 2, 22, 16)
    assert first.hours_on(date(2026, 12, 2)) == pytest.approx(22 + 16 / 60)
    assert first.active_on(date(2026, 12, 2)) and second.active_on(date(2026, 12, 2))
    assert not first.active_on(date(2026, 12, 3))

    (target / "gsu_orders.yaml").write_text(body.replace("start: '2026-12-02 22:16'", "start: '2026-12-01 00:00'"), encoding="utf-8")
    with pytest.raises(ConfigError) as error:
        load_config(str(target))
    assert "overlapping periods" in str(error.value)


def test_missing_fee_is_flagged_when_monitoring_shows_gsus(config, tmp_path):
    plan = plan_for(config, date(2026, 11, 22))
    runner = SampleRunner(config, plan.window_start, plan.window_end)
    runner.raw = runner.raw[~((runner.raw["sku"] == GSU_SKU) & (pd.to_datetime(runner.raw["usage_date"]) == pd.Timestamp("2026-11-18")))]
    report, _, _ = generate(config, runner, plan, tmp_path, monitoring=runner.monitoring)
    assert any("no GSU fee was found in billing" in f and "18 Nov" in f for f in report.extra["gsu"].flags)


def test_a_failing_gsu_step_only_affects_that_step(config, tmp_path, monkeypatch):
    from pandas.errors import IndexingError

    from cost_reporter import gsu

    def broken(*args, **kwargs):
        raise IndexingError("Too many indexers")

    monkeypatch.setattr(gsu, "attribute_shared", broken)
    report, plan, _ = _changeover_report(config, tmp_path)
    result = report.extra["gsu"]
    assert result.available
    titles = [block.title for block in result.sheet.blocks]
    assert any(t.startswith("GSU verdict") for t in titles) and any("Scenarios" in t for t in titles)
    problem = [f for f in result.flags if "Part of the GSU analysis" in f and "shared traffic by team" in f]
    assert problem and "IndexingError: Too many indexers at gsu.py line" in problem[0]


def test_a_failing_model_section_keeps_the_other_model(config, tmp_path, monkeypatch):
    from cost_reporter import gsu

    original = gsu._section

    def lite_breaks(model, *args, **kwargs):
        if model == FLASH_LITE:
            raise KeyError("simulated")
        return original(model, *args, **kwargs)

    monkeypatch.setattr(gsu, "_section", lite_breaks)
    report, _, _ = _changeover_report(config, tmp_path)
    result = report.extra["gsu"]
    assert result.available
    titles = [block.title for block in result.sheet.blocks]
    assert any(t.startswith(f"{FLASH_LITE}, {REGION}: GSU analysis not available") for t in titles)
    assert any(t.startswith("GSU verdict") and FLASH in t for t in titles)
    assert any(f"GSU analysis for {FLASH_LITE}" in f and "KeyError" in f for f in result.flags)
