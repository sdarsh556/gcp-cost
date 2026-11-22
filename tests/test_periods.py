from datetime import date, timedelta

import pytest

from cost_reporter.periods import DAILY, MONTHLY, WEEKLY, build_plan


def test_daily_plan():
    plan = build_plan(date(2026, 11, 22))
    assert plan.report_type == DAILY
    assert plan.report_day == date(2026, 11, 20)
    assert [p.key for p in plan.periods] == ["day", "mtd"]
    assert plan.period("day").start == plan.period("day").end == date(2026, 11, 20)
    assert (plan.period("mtd").start, plan.period("mtd").end) == (date(2026, 11, 1), date(2026, 11, 20))
    assert plan.period("prev_day").start == date(2026, 11, 19)
    assert plan.period("same_day_last_week").start == date(2026, 11, 13)
    assert (plan.period("mtd_prev_month").start, plan.period("mtd_prev_month").end) == (date(2026, 10, 1), date(2026, 10, 20))
    assert plan.window_start == date(2026, 10, 1)
    assert plan.window_end == date(2026, 11, 20)
    assert plan.main_period.key == "mtd"


@pytest.mark.parametrize(
    "run_day, week",
    [(9, (1, 7)), (16, (8, 14)), (23, (15, 21))],
)
def test_weekly_plans(run_day, week):
    plan = build_plan(date(2026, 11, run_day))
    assert plan.report_type == WEEKLY
    assert [p.key for p in plan.periods] == ["day", "week", "mtd"]
    period = plan.period("week")
    assert (period.start.day, period.end.day) == week
    assert period.end == plan.report_day
    previous = plan.period("prev_week")
    assert previous.end == period.start - timedelta(days=1)
    assert previous.days == 7


def test_monthly_plan_full_month():
    plan = build_plan(date(2026, 12, 2))
    assert plan.report_type == MONTHLY
    assert [p.key for p in plan.periods] == ["month"]
    month = plan.period("month")
    assert (month.start, month.end) == (date(2026, 11, 1), date(2026, 11, 30))
    assert month.label == "November 2026"
    previous = plan.period("prev_month")
    assert (previous.start, previous.end) == (date(2026, 10, 1), date(2026, 10, 31))


def test_monthly_plan_leap_february():
    plan = build_plan(date(2028, 3, 2))
    month = plan.period("month")
    assert (month.start, month.end) == (date(2028, 2, 1), date(2028, 2, 29))
    assert plan.period("prev_month").end == date(2028, 1, 31)


def test_monthly_plan_year_end():
    plan = build_plan(date(2027, 1, 2))
    assert plan.period("month").label == "December 2026"
    assert plan.period("prev_month").label == "November 2026"


def test_first_day_of_month_report():
    plan = build_plan(date(2026, 12, 3))
    assert plan.report_type == DAILY
    assert plan.period("mtd").start == plan.period("mtd").end == date(2026, 12, 1)
    assert plan.period("mtd_prev_month").start == date(2026, 11, 1)
    assert plan.period("prev_day").start == date(2026, 11, 30)
    assert plan.window_start == date(2026, 11, 1)


def test_run_on_first_reports_previous_month_to_date():
    plan = build_plan(date(2026, 12, 1))
    assert plan.report_type == DAILY
    assert plan.period("mtd").end == date(2026, 11, 29)


def test_mtd_comparison_clamps_to_shorter_month():
    plan = build_plan(date(2027, 3, 31))
    assert plan.period("mtd_prev_month").end == date(2027, 2, 28)


def test_labels_unique_every_day():
    day = date(2026, 1, 1)
    while day <= date(2028, 12, 31):
        plan = build_plan(day)
        labels = [p.label for p in plan.all_periods]
        assert len(labels) == len(set(labels)), (day, labels)
        assert plan.window_start <= min(p.start for p in plan.all_periods)
        day += timedelta(days=1)


def test_forced_type():
    plan = build_plan(date(2026, 11, 22), report_type=WEEKLY)
    assert plan.period("week").days == 7
    assert plan.period("week").end == date(2026, 11, 20)
