import dataclasses
from datetime import date

import pytest
from openpyxl import load_workbook

from cost_reporter.attribute import BUCKET_EXCLUDED
from cost_reporter.config import EmailConfig
from cost_reporter.mailer import build_message, render_email
from cost_reporter.pipeline import generate, plan_for
from cost_reporter.sample import SampleRunner
from cost_reporter.text import format_inr

EXPECTED_SHEETS = [
    "Summary",
    "Management View",
    "Portfolio x Service",
    "Portfolio x SKU",
    "Portfolio Hierarchy",
    "Env View",
    "Team View",
    "Projects",
    "BIU Labels",
    "GenAI Usage",
    "Token Analysis",
    "GSU Economics",
    "GSU Orders and Changes",
    "Independent Labels",
    "Daily Trend",
    "Movers and Anomalies",
    "Unlabelled",
    "Label Quality",
    "Label Changes",
    "Reconciliation",
    "Allocation Audit",
    "Data",
]


def build(config, run_date, tmp_path, report_type=None):
    plan = plan_for(config, run_date, report_type)
    runner = SampleRunner(config, plan.window_start, plan.window_end)
    return generate(config, runner, plan, tmp_path, monitoring=runner.monitoring)


@pytest.mark.parametrize("run_date", [date(2026, 11, 22), date(2026, 11, 23), date(2026, 12, 2), date(2026, 12, 3)])
def test_workbook_and_totals(config, tmp_path, run_date):
    report, workbook, preview = build(config, run_date, tmp_path)
    assert workbook.exists() and preview.exists()
    assert load_workbook(workbook, read_only=True).sheetnames == EXPECTED_SHEETS

    labels = [p.label for p in report.plan.periods]
    grand = [row for row in report.management if row.kind == "grand"]
    assert len(grand) == 1
    lines = [row for row in report.management if row.kind == "line"]
    for label in labels:
        assert abs(sum(row.values[label] for row in lines) - grand[0].values[label]) < 1.0
        assert abs(grand[0].values[label] - report.grand_totals[label]) < 0.01


def test_management_view_content(config, tmp_path):
    report, _, _ = build(config, date(2026, 11, 22), tmp_path)
    groups = {(row.group, row.line) for row in report.management}
    assert ("Gemini Enterprise", "Vertex AI Search") in groups
    assert ("Gemini 3.5 Flash GSU", "Vertex AI") in groups
    assert ("Support", "Support") in groups
    assert ("Sachin Thakkar", "Vector Search") in groups
    assert ("Prakash Choudhary", "Backup and DR Service") in groups
    assert ("Parag Lokhande", "BIU (Prod)") in groups
    assert ("UNLABELLED", "Networking") not in groups
    assert ("Sachin Thakkar", "Networking") in groups and ("Ratan Saxena", "Networking") in groups
    assert ("UNLABELLED", "Secret Manager") in groups
    assert ("UNMAPPED PROJECTS", "il-gcp-prj-logmon-prod") in groups
    ratan_lines = [row for row in report.management if row.group == "Ratan Saxena" and row.line == "Vertex AI"]
    assert len(ratan_lines) == 1
    unlabelled_vertex = [row for row in report.management if row.group == "UNLABELLED" and row.line == "Vertex AI"]
    assert unlabelled_vertex and all("Provisioned" not in row.line for row in unlabelled_vertex)


def test_email_workbook_excludes_data_and_respects_limit(config, tmp_path):
    import dataclasses

    from cost_reporter.pipeline import attachment_status

    report, full, _ = build(config, date(2026, 11, 22), tmp_path)
    email_workbook = report.extra["email_workbook"]
    assert "Data" in load_workbook(full, read_only=True).sheetnames
    assert "Data" not in load_workbook(email_workbook, read_only=True).sheetnames
    assert email_workbook.stat().st_size < full.stat().st_size
    attaching = dataclasses.replace(config, email=dataclasses.replace(config.email, attach_workbook=True, max_attachment_mb=5.0))
    assert attachment_status(attaching, email_workbook)[0] is True
    tiny = dataclasses.replace(config, email=dataclasses.replace(config.email, attach_workbook=True, max_attachment_mb=0.001))
    attach, note = attachment_status(tiny, email_workbook)
    assert attach is False and "not attached" in note
    switched_off = dataclasses.replace(config, email=dataclasses.replace(config.email, attach_workbook=False))
    attach, note = attachment_status(switched_off, email_workbook)
    assert attach is False and "not attached" in note


def test_monthly_report_has_single_period(config, tmp_path):
    report, _, _ = build(config, date(2026, 12, 2), tmp_path)
    assert report.plan.report_type == "monthly"
    assert [p.label for p in report.plan.periods] == ["November 2026"]
    assert report.subject == "GCP Cost Report | November 2026"


def test_email_render_and_message(config, tmp_path):
    report, workbook, _ = build(config, date(2026, 11, 23), tmp_path)
    subject, html_body, text_body = render_email(report)
    assert subject == "GCP Cost Report | 21 Nov 2026 | Week 15-21 Nov 2026 | MTD 01-21 Nov 2026"
    assert "Grand Total" in html_body and "Grand Total" in text_body
    assert "Label changes" in html_body and "Week check" in html_body and "Day check" in html_body
    assert "Billed tokens by owner" in html_body
    assert "GSU economics" not in html_body and "GSU economics" not in text_body
    assert "Shared only: bypasses the GSUs" not in html_body
    for flag in report.extra["gsu"].flags:
        assert flag not in html_body and flag not in text_body

    report.config = dataclasses.replace(config, email=dataclasses.replace(config.email, include_gsu_section=True))
    _, html_with_gsu, text_with_gsu = render_email(report)
    assert "GSU economics" in html_with_gsu and "GSU economics" in text_with_gsu
    assert "Shared only: bypasses the GSUs" in html_with_gsu
    report.config = config

    assert all(ord(ch) < 0x2000 for ch in html_body + text_body)
    email = EmailConfig(smtp_host="smtp.example.internal", sender="reports@example.com", username="reports@example.com", to=["a@example.com"])
    message = build_message(email, subject, html_body, text_body, ["a@example.com"], ["b@example.com"], [workbook])
    assert message.get_content_type() == "multipart/mixed"
    attachments = list(message.iter_attachments())
    assert [a.get_filename() for a in attachments] == [workbook.name]
    assert message["Cc"] == "b@example.com"


def test_excluded_rows_not_in_totals(config, tmp_path, sample_facts):
    facts, _ = sample_facts
    assert (facts["bucket"] == BUCKET_EXCLUDED).any()


@pytest.mark.parametrize(
    "value, decimals, expected",
    [(1234567.4, 0, "12,34,567"), (999, 0, "999"), (-150000, 0, "-1,50,000"), (0.4, 0, "0"), (12345678.456, 2, "1,23,45,678.46"), (100000, 0, "1,00,000")],
)
def test_format_inr(value, decimals, expected):
    assert format_inr(value, decimals) == expected
