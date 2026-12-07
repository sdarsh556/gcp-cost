from datetime import date

import pandas as pd

from cost_reporter import export_fields, queries
from cost_reporter.export_fields import KNOWN_TOP_LEVEL

RUN = date(2026, 12, 10)


def _fields(*extra):
    paths = sorted(KNOWN_TOP_LEVEL | {"service.id", "subscription.instance_id", "labels.key"} | set(extra))
    return pd.DataFrame({"field_path": paths, "data_type": "STRING"})


def _known(paths, seen):
    return pd.DataFrame({"field_path": list(paths), "first_seen": [pd.Timestamp(seen)] * len(paths)})


def test_no_flags_for_the_current_export():
    result = export_fields.check(_fields(), None, RUN)
    assert result.flags == [] and result.identity_fields == []
    assert "No new columns" in result.block.df.iloc[0, 0]


def test_identity_columns_are_flagged_on_every_run():
    current = _fields("principal", "principal.service_account_id", "api_key", "api_key.uid")
    result = export_fields.check(current, _known(current["field_path"], "2026-11-01"), RUN)
    assert result.identity_fields == ["api_key", "api_key.uid", "principal", "principal.service_account_id"]
    assert any("service account or API key attribution" in f for f in result.flags)
    assert not any(f.startswith("New column") for f in result.flags)
    assert set(result.block.df["Column"]) == set(result.identity_fields)


def test_first_run_with_history_records_without_flagging():
    current = _fields()
    result = export_fields.check(current, _known([], RUN), RUN)
    assert result.flags == []
    assert len(result.new_fields) == len(current)


def test_new_column_is_flagged_for_a_week():
    base = _fields()
    current = _fields("carbon_footprint")
    first = export_fields.check(current, _known(base["field_path"], "2026-11-01"), RUN)
    assert list(first.new_fields["field_path"]) == ["carbon_footprint"]
    assert any("New column(s) in the billing export" in f and "carbon_footprint" in f for f in first.flags)

    known = pd.concat([_known(base["field_path"], "2026-11-01"), _known(["carbon_footprint"], RUN)], ignore_index=True)
    later = export_fields.check(current, known, date(2026, 12, 14))
    assert first.new_fields.shape[0] == 1 and later.new_fields.empty
    assert any("carbon_footprint" in f for f in later.flags)
    expired = export_fields.check(current, known, date(2026, 12, 20))
    assert not any("carbon_footprint" in f for f in expired.flags)


def test_without_history_only_unknown_top_level_columns_are_flagged():
    result = export_fields.check(_fields("subscription.plan", "consumer"), None, RUN)
    assert list(result.new_fields["field_path"]) == ["consumer"]
    assert any("consumer" in f for f in result.flags)


def test_failed_column_read_is_reported_without_flags():
    result = export_fields.check(None, None, RUN, "Forbidden: 403")
    assert result.flags == []
    assert "Forbidden: 403" in result.block.df.iloc[0, 0]


def test_query_reads_the_dataset_information_schema(config):
    sql = queries.export_fields(config)
    project, dataset, _ = config.billing_table.split(".")
    assert f"`{project}.{dataset}.INFORMATION_SCHEMA.COLUMN_FIELD_PATHS`" in sql
    assert "@table_name" in sql


def test_report_shows_the_column_check(config, tmp_path):
    from cost_reporter.pipeline import generate, plan_for
    from cost_reporter.sample import SampleRunner

    plan = plan_for(config, date(2026, 11, 22))
    runner = SampleRunner(config, plan.window_start, plan.window_end)
    report, _, _ = generate(config, runner, plan, tmp_path, monitoring=runner.monitoring)
    reconciliation = next(s for s in report.sheets if s.name == "Reconciliation")
    assert reconciliation.blocks[-1].title == "Billing export columns"
    assert report.extra["export_fields"].flags == []
