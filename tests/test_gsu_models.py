import dataclasses
import shutil
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from cost_reporter import gsu
from cost_reporter.analysis import Extras, build_report
from cost_reporter.config import ConfigError, GsuOrder, load_config
from cost_reporter.pipeline import generate, plan_for, prepare_facts
from cost_reporter.sample import LITE, SampleGsu, SampleRunner

CONFIG_DIR = Path(__file__).resolve().parents[1] / "config"
FLASH = "gemini-3.5-flash"
FLASH_LITE = "gemini-3.5-flash-lite"
REGION = "asia-south1"
SWITCH = datetime(2026, 11, 15, 8, 0, tzinfo=timezone.utc)


def test_model_keys_match_monitoring_ids_to_billing_skus():
    assert gsu.model_key("gemini-3.5-flash-lite-preview-09-2025") == FLASH_LITE
    assert gsu.model_key("gemini-2.0-flash-001") == "gemini-2.0-flash"
    assert gsu.billing_model_key("Gemini 3.5 Flash Lite Regional Text Input - Predictions") == FLASH_LITE
    assert gsu.billing_model_key("Gemini 3.5 Flash-Lite Text Output") == FLASH_LITE
    assert gsu.billing_model_key("Gemini 3.5 Flash Regional Text Output - Predictions") == FLASH
    assert gsu.billing_model_key("Vector Search Index Serving") == ""


@pytest.mark.parametrize(
    "sku, term",
    [
        ("Provisioned Throughput 1 Year", "1 year"),
        ("Provisioned Throughput 3 month Non Global", "3 months"),
        ("Gemini Provisioned Throughput 1-Month commitment", "1 month"),
        ("Provisioned Throughput 1 week", "1 week"),
        ("Provisioned Throughput", ""),
    ],
)
def test_term_is_read_from_the_fee_sku(sku, term):
    assert gsu.parse_term(sku) == term


def _orders_config(config, orders):
    return dataclasses.replace(config, gsu_orders=orders, gsu_orders_loaded=True)


def test_orders_file_is_loaded_and_optional(tmp_path):
    target = tmp_path / "config"
    shutil.copytree(CONFIG_DIR, target)
    config = load_config(str(target))
    assert config.gsu_orders_loaded
    assert {o.order for o in config.gsu_orders} >= {"1792058087844"}
    periods = [o for o in config.gsu_orders if o.order == "1792058087844"]
    assert [(o.gsus, o.end) for o in periods] == [(6, date(2026, 12, 2)), (3, date(2027, 1, 26))]
    lite = next(o for o in config.gsu_orders if o.model == "gemini-3.5-flash-lite")
    assert lite.start_at == datetime(2026, 12, 2, 10, 30)

    (target / "gsu_orders.yaml").unlink()
    config = load_config(str(target))
    assert not config.gsu_orders_loaded and config.gsu_orders == []


@pytest.mark.parametrize(
    "body, message",
    [
        ("orders:\n  - order: '1'\n    model: gemini-3.5-flash\n    gsus: 2\n    start: 2026-01-01\n    end: 2026-04-01\n", "missing region"),
        ("orders:\n  - order: '1'\n    model: m\n    region: r\n    gsus: 2\n    start: '2026-13-01'\n    end: 2026-04-01\n", "YYYY-MM-DD"),
        ("orders:\n  - order: '1'\n    model: m\n    region: r\n    gsus: 2\n    start: 2026-13-01\n    end: 2026-04-01\n", "gsu_orders.yaml is not valid YAML"),
        ("orders:\n  - order: '1'\n    model: m\n    region: r\n    gsus: 2\n    start: 2026-04-01\n    end: 2026-01-01\n", "end must be after start"),
        ("orders:\n  - order: '1'\n    model: m\n    region: r\n    gsus: two\n    start: 2026-01-01\n    end: 2026-04-01\n", "gsus must be a number"),
        ("orders: 5\n", "expected a list"),
    ],
)
def test_orders_file_errors(tmp_path, body, message):
    target = tmp_path / "config"
    shutil.copytree(CONFIG_DIR, target)
    (target / "gsu_orders.yaml").write_text(body, encoding="utf-8")
    with pytest.raises(ConfigError) as error:
        load_config(str(target))
    assert message in str(error.value)


def _run(config, run_date, gsus=None, tmp_path=None):
    plan = plan_for(config, run_date)
    runner = SampleRunner(config, plan.window_start, plan.window_end, gsus=gsus)
    report, _, _ = generate(config, runner, plan, tmp_path, monitoring=runner.monitoring)
    return report, plan


def test_changeover_to_a_second_model_is_analysed_per_model(config, tmp_path):
    orders = [
        GsuOrder("A1", FLASH, REGION, 6, "3 months", date(2026, 8, 15), date(2026, 11, 15)),
        GsuOrder("B2", FLASH_LITE, REGION, 4, "1 year", date(2026, 11, 15), date(2027, 11, 15), 6276.0),
    ]
    cfg = _orders_config(config, orders)
    report, plan = _run(cfg, date(2026, 11, 22), [SampleGsu(end=SWITCH), SampleGsu(start=SWITCH, gsus=4, **LITE)], tmp_path)
    result = report.extra["gsu"]
    assert result.models == [f"{FLASH} ({REGION})", f"{FLASH_LITE} ({REGION})"]

    mtd = result.actuals[result.actuals["Period"] == plan.main_period.label].set_index("Model")
    assert mtd.loc[FLASH, "Pay-as-you-go price per 1M units"] == pytest.approx(157.1, rel=0.01)
    assert mtd.loc[FLASH_LITE, "Pay-as-you-go price per 1M units"] == pytest.approx(78.55, rel=0.01)
    gsu_lines = {row.group: row.values[plan.main_period.label] for row in report.management if row.section == "central" and row.group.endswith("GSU")}
    assert set(gsu_lines) == {"Gemini 3.5 Flash GSU", "Gemini 3.5 Flash Lite GSU"}
    assert mtd.loc[FLASH, "GSU cost"] == pytest.approx(gsu_lines["Gemini 3.5 Flash GSU"])
    assert mtd.loc[FLASH_LITE, "GSU cost"] == pytest.approx(gsu_lines["Gemini 3.5 Flash Lite GSU"])

    lite_summary = dict(item for item in result.summary if item[0].startswith(FLASH_LITE))
    assert lite_summary[f"{FLASH_LITE} ({REGION}): GSUs (average while held)"].startswith("4.0 on")
    assert lite_summary[f"{FLASH_LITE} ({REGION}): Term"] == "1 year"
    assert lite_summary[f"{FLASH_LITE} ({REGION}): Commitment ends"] == "15 Nov 2027"
    assert f"{FLASH_LITE} ({REGION}): Break-even utilisation at the 3 months price" in lite_summary

    change = result.changes[0]
    assert change["date"] == pd.Timestamp("2026-11-15")
    assert change["old"] == ((FLASH, REGION, 6),) and change["new"] == ((FLASH_LITE, REGION, 4),)
    assert "replay_saving_per_day" not in change
    orders_sheet = result.sheets[1]
    assert orders_sheet.name == "GSU Orders and Changes"
    assert any(block.title.startswith("Change on 15 Nov 2026") for block in orders_sheet.blocks)

    assert not any("Billing shows GSU fees" in flag for flag in result.flags)


def test_gsu_count_change_is_replayed(config, tmp_path):
    cfg = dataclasses.replace(config, gsu_orders=[], gsu_orders_loaded=False)
    report, _ = _run(cfg, date(2026, 11, 22), [SampleGsu(gsus=7, changes=[(datetime(2026, 11, 7, 8, 0, tzinfo=timezone.utc), 6)])], tmp_path)
    result = report.extra["gsu"]
    change = result.changes[0]
    assert change["old"] == ((FLASH, REGION, 7),) and change["new"] == ((FLASH, REGION, 6),)
    assert len(change["before"]) == 6 and len(change["after"]) == 7
    assert change["replay_saving_per_day"] > 0
    block = next(b for b in result.sheets[1].blocks if b.title.startswith("Change on 07 Nov 2026"))
    assert "Saving per day from the change (replayed)" in set(block.df["Measure"])


def test_history_extends_the_change_analysis(config, tmp_path):
    cfg = dataclasses.replace(config, gsu_orders=[], gsu_orders_loaded=False)
    plan = plan_for(cfg, date(2026, 11, 22))
    runner = SampleRunner(cfg, plan.window_start, plan.window_end)
    raw = runner.query_df("extract_costs", "", {"start_date": plan.window_start, "end_date": plan.window_end})
    facts, _ = prepare_facts(raw, cfg)
    from cost_reporter.history import HistoryData
    from cost_reporter.pipeline import collect_extras

    days = pd.date_range("2026-10-20", "2026-10-31")
    history = pd.DataFrame(
        {
            "usage_date": days,
            "model": FLASH,
            "location": REGION,
            "gsus": 7.0,
            "capacity_units": 7 * 675 * 86400.0,
            "dedicated_units": 2.0e8,
            "spillover_units": 3.0e7,
            "shared_units": 5.0e7,
            "gsu_cost": 60000.0,
            "payg_cost": 12000.0,
            "tokens": 1.8e8,
            "term": "3 months",
        }
    )
    extras = collect_extras(runner, cfg, plan, runner.monitoring)
    report = build_report(facts, plan, cfg, extras, HistoryData(gsu_daily=history))
    change = report.extra["gsu"].changes[0]
    assert change["date"] == pd.Timestamp("2026-11-01")
    assert change["old"] == ((FLASH, REGION, 7),) and change["new"] == ((FLASH, REGION, 6),)


def test_fee_is_split_by_gsu_hours():
    day = pd.Timestamp("2026-11-15")

    def frame(gsus):
        return pd.DataFrame({"usage_date": [day] * 1440, "gsu_limit": [float(gsus)] * 1440})

    fees = pd.DataFrame({"usage_date": [day], "term": ["3 months"], "amount": [1000.0], "gsu_days": [4.0]})
    split, flags = gsu.split_fee(fees, {(FLASH, REGION): frame(3), (FLASH_LITE, REGION): frame(1)}, None)
    assert float(split[(FLASH, REGION)]["amount"].sum()) == pytest.approx(750.0)
    assert float(split[(FLASH_LITE, REGION)]["amount"].sum()) == pytest.approx(250.0)
    assert flags == []
    split, flags = gsu.split_fee(fees, {(FLASH, REGION): frame(0), (FLASH_LITE, REGION): frame(0)}, None)
    assert float(split[(FLASH, REGION)]["amount"].sum()) == pytest.approx(500.0)
    assert "no GSUs in Cloud Monitoring" in flags[0]


def _hours(count):
    return pd.date_range("2026-11-20T00:00:00Z", periods=count, freq="h")


def test_weights_are_fitted_from_monitoring(config):
    hours = _hours(48)
    rng = np.random.default_rng(3)
    inputs = rng.uniform(1e6, 5e6, len(hours))
    outputs = rng.uniform(1e5, 9e5, len(hours))
    tokens = pd.DataFrame(
        [{"hour": h, "request_type": "dedicated", "type": "input", "tokens": i} for h, i in zip(hours, inputs)]
        + [{"hour": h, "request_type": "dedicated", "type": "output", "tokens": o} for h, o in zip(hours, outputs)]
    )
    tokens = gsu._prepare_tokens(tokens, config)
    minutes = pd.DataFrame({"hour": hours, "dedicated": inputs * 1.0 + outputs * 8.0, "spillover": 0.0, "shared": 0.0})
    weights, source, _ = gsu.calibrate_weights(tokens, None, minutes, config)
    assert source == gsu.WEIGHTS_FITTED
    assert weights["input"] == pytest.approx(1.0, rel=1e-6)
    assert weights["output"] == pytest.approx(8.0, rel=1e-6)
    assert weights["cached_input"] == pytest.approx(0.1, rel=1e-6)


def test_weights_fall_back_when_the_mix_never_changes(config):
    hours = _hours(48)
    volume = np.linspace(1e6, 5e6, len(hours))
    tokens = pd.DataFrame(
        [{"hour": h, "request_type": "dedicated", "type": "input", "tokens": v * 0.8} for h, v in zip(hours, volume)]
        + [{"hour": h, "request_type": "dedicated", "type": "output", "tokens": v * 0.2} for h, v in zip(hours, volume)]
    )
    tokens = gsu._prepare_tokens(tokens, config)
    minutes = pd.DataFrame({"hour": hours, "dedicated": volume * 2.0, "spillover": 0.0, "shared": 0.0})
    weights, source, notes = gsu.calibrate_weights(tokens, None, minutes, config)
    assert source == gsu.WEIGHTS_CONFIGURED and weights == config.gsu.token_weights
    assert "did not vary enough" in notes[0]


def test_weights_from_character_counts(config):
    hours = _hours(3)
    tokens = pd.DataFrame(
        [{"hour": h, "request_type": "dedicated", "type": "input", "tokens": 1e6} for h in hours]
        + [{"hour": h, "request_type": "dedicated", "type": "output", "tokens": 1e6} for h in hours]
    )
    characters = pd.DataFrame(
        [{"hour": h, "request_type": "dedicated", "type": "input", "characters": 4e6} for h in hours]
        + [{"hour": h, "request_type": "dedicated", "type": "output", "characters": 4e6 * 4} for h in hours]
    )
    tokens = gsu._prepare_tokens(tokens, config)
    minutes = pd.DataFrame({"hour": hours, "dedicated": 0.0, "spillover": 0.0, "shared": 0.0})
    weights, source, _ = gsu.calibrate_weights(tokens, characters, minutes, config)
    assert source == gsu.WEIGHTS_CHARACTERS
    assert weights["input"] == pytest.approx(1.0)
    assert weights["output"] == pytest.approx(4.0)


def test_no_gsus_and_no_fee_gives_no_analysis(config):
    plan = plan_for(config, date(2026, 11, 22))
    empty = gsu.GsuMonitoring(
        minutes=pd.DataFrame(columns=gsu.MINUTE_COLUMNS),
        limits=pd.DataFrame(columns=gsu.LIMIT_COLUMNS),
        tokens=pd.DataFrame(columns=gsu.TOKEN_COLUMNS),
        pairs=[(FLASH, REGION)],
        fallback=True,
    )
    included = pd.DataFrame(columns=["usage_date", "bucket", "rule_id", "amount", "sku", "usage_unit", "usage_amount"])
    result = gsu.analyse(gsu.GsuInputs(monitoring=empty), included, plan, dataclasses.replace(config, gsu_orders=[], gsu_orders_loaded=True))
    assert not result.available
    assert result.flags == ["No GSUs were active in this period, so there is no GSU analysis."]


def test_orders_renewal_and_mismatch_flags(config, tmp_path):
    orders = [GsuOrder("C3", FLASH, REGION, 7, "3 months", date(2026, 10, 1), date(2026, 12, 10))]
    report, _ = _run(_orders_config(config, orders), date(2026, 11, 22), None, tmp_path)
    flags = report.extra["gsu"].flags
    assert any("GSU order C3" in f and "ends on 10 Dec 2026, in 20 day(s)" in f for f in flags)
    assert any("Cloud Monitoring shows 6 GSUs of gemini-3.5-flash in asia-south1 but gsu_orders.yaml lists 7" in f for f in flags)
    check = next(b for b in report.extra["gsu"].sheets[1].blocks if b.title.startswith("Daily cross-check")).df.set_index("Date")
    assert check.loc[date(2026, 11, 1), "GSUs in Cloud Monitoring"] == pytest.approx(6.25)
    assert (check.drop(index=date(2026, 11, 1))["GSUs in Cloud Monitoring"] == 6).all()


def test_consistent_orders_raise_no_cross_check_flags(config, tmp_path):
    orders = [GsuOrder("D4", FLASH, REGION, 6, "3 months", date(2026, 10, 1), date(2027, 1, 1))]
    report, _ = _run(_orders_config(config, orders), date(2026, 11, 22), None, tmp_path)
    flags = report.extra["gsu"].flags
    assert not any("gsu_orders.yaml lists" in f or "Billing shows" in f for f in flags)
    check = next(b for b in report.extra["gsu"].sheets[1].blocks if b.title.startswith("Daily cross-check")).df
    assert set(check["Check"]) == {"Consistent"}


def test_data_check_marks_the_subject(config, sample_facts, daily_plan):
    facts, _ = sample_facts
    facts = facts.copy()
    report_day = pd.Timestamp(daily_plan.report_day)
    facts.loc[facts["usage_date"] == report_day, "amount"] *= 0.2
    cfg = dataclasses.replace(config, gsu=dataclasses.replace(config.gsu, enabled=False))
    report = build_report(facts, daily_plan, cfg, Extras())
    assert report.subject.endswith("| Data check failed")
    assert report.flags[0].startswith("Data check failed: the total for 20 Nov 2026")

    normal = build_report(sample_facts[0], daily_plan, cfg, Extras())
    assert "Data check failed" not in normal.subject
    assert normal.extra["data_check"]["ratio"] == pytest.approx(1.0, abs=0.15)


def test_tieout_drift_is_flagged(config, sample_facts, daily_plan):
    facts, _ = sample_facts
    console = pd.DataFrame(
        {
            "usage_date": [pd.Timestamp(daily_plan.report_day)],
            "cost_type": ["regular"],
            "cost": [100.0],
            "cost_eff_default": [100.0],
            "cost_at_list": [100.0],
            "credits": [0.0],
        }
    )
    cfg = dataclasses.replace(config, gsu=dataclasses.replace(config.gsu, enabled=False))
    report = build_report(facts, daily_plan, cfg, Extras(pacific_daily=console))
    assert any("differs from the billing console basis" in f for f in report.flags)


def test_history_adds_missing_columns(config):
    bigquery = pytest.importorskip("google.cloud.bigquery")
    from cost_reporter.history import GSU_HOURS_SCHEMA, HistoryStore

    class Table:
        def __init__(self, schema):
            self.schema = schema

    class Client:
        def __init__(self):
            self.updated = []

        def get_dataset(self, name):
            return object()

        def create_table(self, table, exists_ok=False):
            return table

        def get_table(self, table_id):
            if table_id.endswith("gsu_hours"):
                return Table([bigquery.SchemaField(n, k) for n, k in GSU_HOURS_SCHEMA if n not in ("model", "location")])
            return Table([])

        def update_table(self, table, fields):
            self.updated.append([f.name for f in table.schema])

    class Runner:
        client = Client()

    store = HistoryStore(Runner(), config)
    store.ensure()
    gsu_update = next(names for names in Runner.client.updated if "hour" in names and "capacity_units" in names and "gsus" not in names)
    assert gsu_update[-2:] == ["model", "location"]
