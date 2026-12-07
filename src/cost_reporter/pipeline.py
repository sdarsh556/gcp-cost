from __future__ import annotations

import dataclasses
import logging
import os
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

from . import queries
from .analysis import Extras, Report, build_report
from .attribute import attribute
from .config import AppConfig, ConfigError
from .discovery import portfolio_key_aliases
from .excel import write_report
from .gsu import GsuInputs, hour_window
from .history import TRIGGER_MANUAL, TRIGGER_SCHEDULED, HistoryData, HistoryStore
from .mailer import build_message, render_email, render_failure, render_summary_email, send_message
from .normalize import LabelNormalizer
from .periods import MONTHLY, WEEKLY, ReportPlan, build_plan, month_end

EMAIL_MAIN = "main"
EMAIL_SUMMARY = "summary"
EMAIL_CHOICES = ("both", EMAIL_MAIN, EMAIL_SUMMARY)

log = logging.getLogger(__name__)

TEXT_COLUMNS = ["project_id", "project_name", "service", "sku_id", "sku", "cost_type", "labels_json", "usage_unit", "pricing_unit"]
NUMERIC_COLUMNS = ["usage_amount", "cost", "cost_eff_default", "cost_at_list", "credits", "row_count"]


@dataclass
class RunResult:
    report: Report
    workbook: Path
    email_preview: Path
    email_sent: bool
    workbook_uri: str = ""
    summary_sent: bool = False
    summary_preview: Path | None = None


def has_summary(config: AppConfig, plan: ReportPlan) -> bool:
    return config.email.summary_enabled and plan.report_type in (WEEKLY, MONTHLY)


def today_in(config: AppConfig) -> date:
    return datetime.now(ZoneInfo(config.schedule_timezone)).date()


def with_timezone(config: AppConfig, tz: str | None) -> AppConfig:
    if not tz or tz == config.timezone:
        return config
    ZoneInfo(tz)
    return dataclasses.replace(config, timezone=tz)


def plan_for(config: AppConfig, run_date: date, report_type: str | None = None) -> ReportPlan:
    return build_plan(run_date, config.lag_days, config.month_report_day, config.week_report_days, report_type)


def prepare_facts(raw: pd.DataFrame, config: AppConfig) -> tuple[pd.DataFrame, LabelNormalizer]:
    df = raw.copy()
    for column in TEXT_COLUMNS:
        if column not in df.columns:
            df[column] = ""
        df[column] = df[column].fillna("").astype(str)
    df["labels_json"] = df["labels_json"].replace("", "[]")
    df["cost_type"] = df["cost_type"].replace("", "regular")
    for column in NUMERIC_COLUMNS:
        if column not in df.columns:
            df[column] = 0.0
        df[column] = pd.to_numeric(df[column], errors="coerce").fillna(0.0).astype(float)
    df["usage_date"] = pd.to_datetime(df["usage_date"])
    if "max_export_time" in df.columns:
        df["max_export_time"] = pd.to_datetime(df["max_export_time"], utc=True, errors="coerce")
    else:
        df["max_export_time"] = pd.NaT
    df["amount"] = df[config.measure_column]
    normalizer = LabelNormalizer(config)
    df = normalizer.annotate(df)
    df = attribute(df, config)
    return df, normalizer


def expected_hours(day: date, tz: str) -> tuple[int, datetime, datetime]:
    zone = ZoneInfo(tz)
    start = datetime(day.year, day.month, day.day, tzinfo=zone).astimezone(timezone.utc)
    following = day + timedelta(days=1)
    end = datetime(following.year, following.month, following.day, tzinfo=zone).astimezone(timezone.utc)
    hour = start.replace(minute=0, second=0, microsecond=0)
    if hour < start:
        hour += timedelta(hours=1)
    count = 0
    while hour < end:
        count += 1
        hour += timedelta(hours=1)
    return count, start, end


def check_completeness(runner, config: AppConfig, plan: ReportPlan) -> dict:
    params = queries.window_params(config, plan.report_day, plan.report_day)
    frame = runner.query_df("completeness", queries.completeness(config), params)
    expected, _, day_end = expected_hours(plan.report_day, config.timezone)
    hours = int(frame.iloc[0]["hours_present"] or 0) if len(frame) else 0
    max_export = frame.iloc[0]["max_export_time"] if len(frame) else None
    stamp = None
    if max_export is not None and not pd.isna(max_export):
        stamp = pd.Timestamp(max_export)
        if stamp.tzinfo is None:
            stamp = stamp.tz_localize("UTC")
    required = pd.Timestamp(day_end + timedelta(hours=float(config.thresholds.freshness_hours)))
    fresh = stamp is not None and stamp >= required
    status = "Complete" if hours >= expected and fresh else "Provisional"
    parts = [f"{hours} of {expected} hourly windows present for {plan.report_day:%d %b %Y}"]
    if not fresh:
        parts.append("the export has not yet caught up with the end of the day")
    return {
        "status": status,
        "hours_present": hours,
        "hours_expected": expected,
        "max_export_time": stamp,
        "detail": "; ".join(parts),
    }


def collect_extras(runner, config: AppConfig, plan: ReportPlan, monitoring=None) -> Extras:
    extras = Extras()
    start = min(p.start for p in plan.periods)
    params = queries.window_params(config, start, plan.report_day)
    params.update({"main_project": config.main_project, "portfolio_keys": portfolio_key_aliases(config)})
    try:
        extras.unlabelled_resources = runner.query_df("unlabelled_resources", queries.unlabelled_resources(config), params)
    except Exception as exc:
        log.warning("Unlabelled resource query failed: %s", exc)
        extras.unlabelled_error = f"{type(exc).__name__}: {exc}"
    try:
        console_params = queries.window_params(config, plan.window_start, plan.window_end)
        extras.pacific_daily = runner.query_df("pacific_daily", queries.pacific_daily(config), console_params)
    except Exception as exc:
        log.warning("Console tie-out query failed: %s", exc)
        extras.pacific_error = f"{type(exc).__name__}: {exc}"
    try:
        extras.completeness = check_completeness(runner, config, plan)
    except Exception as exc:
        log.warning("Completeness check failed: %s", exc)
        extras.completeness = {"status": "Not checked", "detail": f"{type(exc).__name__}: {exc}"}
    try:
        extras.export_fields = runner.query_df("export_fields", queries.export_fields(config), {"table_name": config.billing_table.split(".")[-1]})
    except Exception as exc:
        log.warning("Billing export column check failed: %s", exc)
        extras.export_fields_error = f"{type(exc).__name__}: {exc}"
    if config.gsu.enabled:
        extras.gsu = collect_gsu(runner, config, plan, monitoring)
    return extras


def collect_gsu(runner, config: AppConfig, plan: ReportPlan, monitoring=None) -> GsuInputs:
    inputs = GsuInputs()
    start = min(p.start for p in plan.periods)
    params = queries.window_params(config, start, plan.report_day)
    params.update(
        {
            "gsu_project": config.gsu.project,
            "genai_services": config.genai_services,
            "sku_like": "%gemini%",
        }
    )
    try:
        inputs.hourly_billing = runner.query_df("hourly_model_usage", queries.hourly_model_usage(config), params)
    except Exception as exc:
        log.warning("Hourly model usage query failed: %s", exc)
        inputs.billing_error = f"{type(exc).__name__}: {exc}"
    try:
        source = monitoring
        if source is None:
            from .monitoring import MonitoringSource

            source = MonitoringSource(config)
        window_start, window_end = hour_window(config.timezone, start, plan.report_day)
        inputs.monitoring = source.fetch(window_start, window_end)
    except Exception as exc:
        log.warning("Cloud Monitoring query failed: %s", exc)
        inputs.monitoring_error = f"{type(exc).__name__}: {exc}"
    return inputs


def resolve_output_dir(config: AppConfig, output_dir: str | None) -> Path:
    return Path(output_dir or os.environ.get("OUTPUT_DIR") or config.output_dir)


def owner_mapping_warnings(config: AppConfig, output_dir: Path) -> list[str]:
    import yaml

    if config.source.startswith("gs://"):
        source = config.source.rstrip("/") + "/project_owners.yaml"
    else:
        source = str(Path(config.source) / "project_owners.yaml")
    log.info("Owner mappings: %d projects loaded from %s", len(config.project_owners), source)
    warnings = []
    if config.unassigned_projects:
        warnings.append(
            f"{len(config.unassigned_projects)} project(s) have an empty owner in project_owners.yaml: {', '.join(config.unassigned_projects[:10])}."
        )
    draft = output_dir / "project_owners.draft.yaml"
    if draft.exists():
        try:
            entries = yaml.safe_load(draft.read_text(encoding="utf-8")) or {}
        except yaml.YAMLError:
            entries = {}
        missing = [
            str(pid).strip()
            for pid, owner in entries.items()
            if owner is not None and str(owner).strip() and str(pid).strip() not in config.project_owners and str(pid).strip() != config.main_project
        ]
        if missing:
            message = (
                f"{len(missing)} project owner(s) are filled in {draft} but not in {source}; that file is the only one the report reads. "
                f"Copy them across: {', '.join(missing[:10])}{' and more' if len(missing) > 10 else ''}."
            )
            log.warning(message)
            warnings.append(message)
    return warnings


def generate(
    config: AppConfig,
    runner,
    plan: ReportPlan,
    output_dir: Path,
    history: HistoryData | None = None,
    extras: Extras | None = None,
    monitoring=None,
) -> tuple[Report, Path, Path]:
    params = queries.window_params(config, plan.window_start, plan.window_end)
    log.info(
        "Building %s report for %s (window %s to %s, %s days)",
        plan.report_type,
        plan.describe(),
        plan.window_start,
        plan.window_end,
        config.timezone,
    )
    raw = runner.query_df("extract_costs", queries.extract_costs(config), params)
    facts, normalizer = prepare_facts(raw, config)
    extras = extras if extras is not None else collect_extras(runner, config, plan, monitoring)
    extras.config_warnings = owner_mapping_warnings(config, output_dir)
    report = build_report(facts, plan, config, extras, history, normalizer.variant_merges)
    output_dir.mkdir(parents=True, exist_ok=True)
    workbook = write_report(report, output_dir / f"{report.file_stem}_full.xlsx")
    email_workbook = write_report(report, output_dir / f"{report.file_stem}.xlsx", exclude=EMAIL_EXCLUDED_SHEETS)
    report.extra["email_workbook"] = email_workbook
    _, html_body, _ = render_email(report, attachment_status(config, email_workbook))
    preview = output_dir / f"{report.file_stem}_email.html"
    preview.write_text(html_body, encoding="utf-8")
    previews = {EMAIL_MAIN: preview}
    if has_summary(config, plan):
        _, summary_html, _ = render_summary_email(report)
        summary_preview = output_dir / f"{report.file_stem}_summary_email.html"
        summary_preview.write_text(summary_html, encoding="utf-8")
        previews[EMAIL_SUMMARY] = summary_preview
    report.extra["previews"] = previews
    log.info("Full workbook written to %s (%.1f MB)", workbook, _size_mb(workbook))
    log.info("Email workbook written to %s (%.1f MB)", email_workbook, _size_mb(email_workbook))
    return report, workbook, preview


EMAIL_EXCLUDED_SHEETS = ("Data",)


def _size_mb(path: Path) -> float:
    return path.stat().st_size / (1024 * 1024)


def attachment_status(config: AppConfig, email_workbook: Path) -> tuple[bool, str]:
    if not config.email.attach_workbook:
        return False, "The workbook is not attached; it is saved by the job."
    size = _size_mb(email_workbook)
    limit = config.email.max_attachment_mb
    if limit and size > limit:
        return False, (
            f"The workbook ({size:.1f} MB) is larger than the {limit:g} MB attachment limit, so it is not attached; "
            f"it is saved by the job as {email_workbook.name}."
        )
    return True, "The attached workbook contains the full analysis. The day-level Data sheet is only in the full workbook saved by the job."


def _check_email_settings(config: AppConfig) -> None:
    missing = config.email.missing_fields()
    if missing:
        raise ConfigError("Email is enabled but these settings are empty in report.yaml: " + ", ".join(missing))


def send_report_email(config: AppConfig, report: Report, workbook: Path) -> str:
    _check_email_settings(config)
    email_workbook = report.extra.get("email_workbook", workbook)
    attach, note = attachment_status(config, email_workbook)
    if not attach and config.email.attach_workbook:
        log.warning("Email workbook is %.1f MB, over the %g MB limit; sending without attachment", _size_mb(email_workbook), config.email.max_attachment_mb)
    subject, html_body, text_body = render_email(report, (attach, note))
    preview = report.extra.get("previews", {}).get(EMAIL_MAIN)
    if preview is not None:
        Path(preview).write_text(html_body, encoding="utf-8")
    attachments = [email_workbook] if attach else []
    message = build_message(config.email, subject, html_body, text_body, config.email.to, config.email.cc, attachments)
    send_message(config.email, message, config.email.to + config.email.cc)
    return subject


def send_summary_email(config: AppConfig, report: Report) -> str:
    _check_email_settings(config)
    subject, html_body, text_body = render_summary_email(report)
    message = build_message(config.email, subject, html_body, text_body, config.email.to, config.email.cc)
    send_message(config.email, message, config.email.to + config.email.cc)
    return subject


def send_failure_email(config: AppConfig, run_date: date, error: str) -> None:
    recipients = config.email.failure_to or config.email.to
    if not config.email.enabled or not recipients or config.email.missing_fields():
        return
    subject, html_body, text_body = render_failure(config.email.subject_prefix, run_date, error)
    message = build_message(config.email, subject, html_body, text_body, recipients)
    send_message(config.email, message, recipients)


def execute_run(
    config: AppConfig,
    run_date: date,
    report_type: str | None = None,
    send_email: bool = True,
    use_history: bool = True,
    force_email: bool = False,
    output_dir: str | None = None,
    runner=None,
    email_kinds: str = "both",
    archive: bool | None = None,
    monitoring=None,
    scheduled: bool = False,
) -> RunResult:
    if email_kinds not in EMAIL_CHOICES:
        raise ValueError(f"email_kinds must be one of {EMAIL_CHOICES}")
    if runner is None:
        from .bq import BigQueryRunner

        runner = BigQueryRunner(config.query_project)
    plan = plan_for(config, run_date, report_type)
    started = datetime.now(timezone.utc)
    run_id = f"{run_date:%Y%m%d}-{plan.report_type}-{uuid.uuid4().hex[:8]}"

    store = None
    history = None
    if use_history and config.history.enabled:
        try:
            store = HistoryStore(runner, config)
            store.ensure()
            history = store.load(run_date, month_end(plan.window_start))
        except Exception as exc:
            log.warning("Run history unavailable, continuing without it: %s", exc)
            store, history = None, None

    out_dir = resolve_output_dir(config, output_dir)
    report, workbook, preview = generate(config, runner, plan, out_dir, history, monitoring=monitoring)

    sent = {EMAIL_MAIN: False}
    wanted = [EMAIL_MAIN, EMAIL_SUMMARY] if email_kinds == "both" else [email_kinds]
    if has_summary(config, plan):
        sent[EMAIL_SUMMARY] = False
    else:
        wanted = [kind for kind in wanted if kind != EMAIL_SUMMARY]
    trigger = TRIGGER_SCHEDULED if scheduled else TRIGGER_MANUAL
    log.info("Trigger: %s run", trigger)
    if send_email and config.email.enabled:
        for kind in wanted:
            if scheduled and store is not None and not force_email and store.already_sent(run_date, plan.report_type, kind):
                log.info(
                    "The scheduled %s email of the %s report for %s was already sent; skipping it (use --force-email to resend)",
                    kind,
                    plan.report_type,
                    run_date,
                )
                continue
            subject = send_report_email(config, report, workbook) if kind == EMAIL_MAIN else send_summary_email(config, report)
            sent[kind] = True
            if store is not None:
                try:
                    store.record_email(
                        run_id,
                        run_date,
                        plan.report_type,
                        kind,
                        subject,
                        len(config.email.to) + len(config.email.cc),
                        datetime.now(timezone.utc),
                        trigger,
                    )
                except Exception as exc:
                    log.warning("Recording the %s email failed: %s", kind, exc)
    elif not send_email:
        log.info("Email skipped (--no-email)")
    email_sent = sent[EMAIL_MAIN]

    workbook_uri = ""
    should_archive = archive if archive is not None else any(sent.values())
    if config.output_gcs_uri and should_archive:
        try:
            from . import archive as archiver

            files = archiver.prepare_files(report, workbook, out_dir, sent)
            workbook_uri = archiver.upload(files, config.output_gcs_uri, plan.report_day)
        except Exception as exc:
            log.warning("Archive to GCS failed: %s", exc)
    elif should_archive and not config.output_gcs_uri:
        log.info("Archive skipped: output.gcs_uri is not set in report.yaml")

    if store is not None:
        try:
            store.record(
                {
                    "run_id": run_id,
                    "run_date": run_date,
                    "report_type": plan.report_type,
                    "report_day": plan.report_day,
                    "status": "success",
                    "grand_total": report.grand_totals.get(plan.main_period.label, 0.0),
                    "email_sent": email_sent,
                    "workbook_uri": workbook_uri or str(workbook),
                    "config_fingerprint": config.fingerprint,
                    "started_at": started,
                    "finished_at": datetime.now(timezone.utc),
                    "message": report.subject,
                    "trigger": trigger,
                },
                report.daily_totals,
            )
        except Exception as exc:
            log.warning("Recording run history failed: %s", exc)
        gsu_result = report.extra.get("gsu")
        if gsu_result is not None and gsu_result.available and len(gsu_result.hourly):
            try:
                store.record_gsu_hours(run_id, run_date, gsu_result.hourly)
            except Exception as exc:
                log.warning("Recording GSU history failed: %s", exc)
        field_check = report.extra.get("export_fields")
        if field_check is not None and len(field_check.new_fields):
            try:
                store.record_export_fields(run_id, run_date, field_check.new_fields)
            except Exception as exc:
                log.warning("Recording billing export columns failed: %s", exc)
        if gsu_result is not None and gsu_result.available and len(gsu_result.daily):
            try:
                store.record_gsu_daily(run_id, run_date, gsu_result.daily)
            except Exception as exc:
                log.warning("Recording GSU daily history failed: %s", exc)

    return RunResult(
        report=report,
        workbook=workbook,
        email_preview=preview,
        email_sent=email_sent,
        workbook_uri=workbook_uri,
        summary_sent=sent.get(EMAIL_SUMMARY, False),
        summary_preview=report.extra.get("previews", {}).get(EMAIL_SUMMARY),
    )
