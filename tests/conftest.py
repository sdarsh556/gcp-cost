from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from cost_reporter.config import load_config
from cost_reporter.pipeline import plan_for, prepare_facts
from cost_reporter.sample import SampleRunner

CONFIG_DIR = Path(__file__).resolve().parents[1] / "config"


@pytest.fixture(scope="session")
def config():
    return load_config(str(CONFIG_DIR))


@pytest.fixture(scope="session")
def daily_plan(config):
    return plan_for(config, date(2026, 11, 22))


@pytest.fixture(scope="session")
def sample_runner(config, daily_plan):
    return SampleRunner(config, daily_plan.window_start, daily_plan.window_end)


@pytest.fixture(scope="session")
def sample_facts(config, daily_plan, sample_runner):
    from cost_reporter import queries

    params = queries.window_params(config, daily_plan.window_start, daily_plan.window_end)
    raw = sample_runner.query_df("extract_costs", "", params)
    facts, normalizer = prepare_facts(raw, config)
    return facts, normalizer
