from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import date, timedelta

DAILY = "daily"
WEEKLY = "weekly"
MONTHLY = "monthly"
REPORT_TYPES = (DAILY, WEEKLY, MONTHLY)

DEFAULT_WEEK_DAYS = {9: (1, 7), 16: (8, 14), 23: (15, 21)}


@dataclass(frozen=True)
class Period:
    key: str
    label: str
    start: date
    end: date

    @property
    def days(self) -> int:
        return (self.end - self.start).days + 1

    def contains(self, day: date) -> bool:
        return self.start <= day <= self.end


@dataclass(frozen=True)
class Comparison:
    target_key: str
    period: Period
    description: str


@dataclass(frozen=True)
class ReportPlan:
    run_date: date
    report_type: str
    report_day: date
    periods: tuple[Period, ...]
    comparisons: tuple[Comparison, ...]
    window_start: date
    window_end: date

    @property
    def main_period(self) -> Period:
        return self.periods[-1]

    @property
    def month_period(self) -> Period:
        start = month_start(self.report_day)
        return Period("trend", f"{start:%B %Y}", start, self.report_day)

    def period(self, key: str) -> Period:
        for item in self.periods:
            if item.key == key:
                return item
        for comparison in self.comparisons:
            if comparison.period.key == key:
                return comparison.period
        raise KeyError(key)

    def comparisons_for(self, key: str) -> list[Comparison]:
        return [c for c in self.comparisons if c.target_key == key]

    @property
    def all_periods(self) -> list[Period]:
        return list(self.periods) + [c.period for c in self.comparisons]

    def describe(self) -> str:
        return ", ".join(p.label for p in self.periods)


def month_start(day: date) -> date:
    return day.replace(day=1)


def month_end(day: date) -> date:
    return day.replace(day=calendar.monthrange(day.year, day.month)[1])


def previous_month_start(day: date) -> date:
    return month_start(month_start(day) - timedelta(days=1))


def _day_label(day: date) -> str:
    return f"{day:%d %b %Y}"


def _range_label(start: date, end: date) -> str:
    if start == end:
        return _day_label(start)
    if start.year == end.year and start.month == end.month:
        return f"{start:%d}-{end:%d %b %Y}"
    if start.year == end.year:
        return f"{start:%d %b}-{end:%d %b %Y}"
    return f"{start:%d %b %Y}-{end:%d %b %Y}"


def detect_report_type(run_date: date, month_report_day: int = 2, week_report_days: dict[int, tuple[int, int]] | None = None) -> str:
    week_report_days = week_report_days if week_report_days is not None else DEFAULT_WEEK_DAYS
    if run_date.day == month_report_day:
        return MONTHLY
    if run_date.day in week_report_days:
        return WEEKLY
    return DAILY


def build_plan(
    run_date: date,
    lag_days: int = 2,
    month_report_day: int = 2,
    week_report_days: dict[int, tuple[int, int]] | None = None,
    report_type: str | None = None,
) -> ReportPlan:
    week_report_days = week_report_days if week_report_days is not None else DEFAULT_WEEK_DAYS
    report_type = report_type or detect_report_type(run_date, month_report_day, week_report_days)
    if report_type not in REPORT_TYPES:
        raise ValueError(f"Unknown report type {report_type!r}")

    report_day = run_date - timedelta(days=lag_days)
    first = month_start(report_day)
    prev_first = previous_month_start(report_day)
    prev_last = month_end(prev_first)

    periods: list[Period] = []
    comparisons: list[Comparison] = []

    if report_type == MONTHLY:
        full_month = report_day == month_end(report_day)
        label = f"{first:%B %Y}" if full_month else f"{first:%B %Y} ({_range_label(first, report_day)})"
        periods.append(Period("month", label, first, report_day))
        if full_month:
            previous = Period("prev_month", f"{prev_first:%B %Y}", prev_first, prev_last)
        else:
            end = prev_first.replace(day=min(report_day.day, prev_last.day))
            previous = Period("prev_month", _range_label(prev_first, end), prev_first, end)
        comparisons.append(Comparison("month", previous, "previous month"))
    else:
        periods.append(Period("day", _day_label(report_day), report_day, report_day))
        previous_day = report_day - timedelta(days=1)
        same_day_last_week = report_day - timedelta(days=7)
        comparisons.append(Comparison("day", Period("prev_day", _day_label(previous_day), previous_day, previous_day), "previous day"))
        comparisons.append(
            Comparison("day", Period("same_day_last_week", _day_label(same_day_last_week), same_day_last_week, same_day_last_week), "same day last week")
        )

        if report_type == WEEKLY:
            span = week_report_days.get(run_date.day)
            if span is not None:
                week_start = report_day.replace(day=min(span[0], report_day.day))
                week_end = report_day.replace(day=min(span[1], report_day.day))
            else:
                week_start, week_end = report_day - timedelta(days=6), report_day
            periods.append(Period("week", f"Week {_range_label(week_start, week_end)}", week_start, week_end))
            length = (week_end - week_start).days + 1
            prev_end = week_start - timedelta(days=1)
            prev_start = prev_end - timedelta(days=length - 1)
            comparisons.append(Comparison("week", Period("prev_week", _range_label(prev_start, prev_end), prev_start, prev_end), "previous block of equal length"))

        periods.append(Period("mtd", f"MTD {_range_label(first, report_day)}", first, report_day))
        mtd_prev_end = prev_first.replace(day=min(report_day.day, prev_last.day))
        comparisons.append(Comparison("mtd", Period("mtd_prev_month", _range_label(prev_first, mtd_prev_end), prev_first, mtd_prev_end), "same days last month"))

    used = {p.label for p in periods}
    unique_comparisons = []
    for comparison in comparisons:
        period = comparison.period
        if period.label in used:
            period = Period(period.key, f"{period.label} ({comparison.description})", period.start, period.end)
        used.add(period.label)
        unique_comparisons.append(Comparison(comparison.target_key, period, comparison.description))
    comparisons = unique_comparisons

    window_start = min([prev_first] + [p.start for p in periods] + [c.period.start for c in comparisons])
    return ReportPlan(
        run_date=run_date,
        report_type=report_type,
        report_day=report_day,
        periods=tuple(periods),
        comparisons=tuple(comparisons),
        window_start=window_start,
        window_end=report_day,
    )
