from __future__ import annotations

import argparse
import logging
import os
import sys
import traceback
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from .config import ConfigError, load_config
from .periods import REPORT_TYPES

log = logging.getLogger("cost_reporter")


def _date(value: str) -> date:
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"{value!r} is not a date in YYYY-MM-DD format") from exc


def _month(value: str) -> date:
    try:
        return datetime.strptime(value, "%Y-%m").date()
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"{value!r} is not a month in YYYY-MM format") from exc


def _parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--config", help="Configuration folder or gs:// URI (default: CONFIG_DIR or ./config)")
    common.add_argument("--log-level", default=os.environ.get("LOG_LEVEL", "INFO"), help="Logging level")

    parser = argparse.ArgumentParser(prog="cost_reporter", description="GCP cost attribution report")
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", parents=[common], help="Build the report and send it")
    run.add_argument("--run-date", type=_date, help="Run date (default: today in schedule_timezone, IST)")
    run.add_argument("--report-date", type=_date, help="Report day; the run date becomes this date plus the lag")
    run.add_argument("--type", choices=REPORT_TYPES, help="Force the report type instead of deriving it from the run date")
    run.add_argument("--no-email", action="store_true", help="Build the workbook without sending email")
    run.add_argument("--no-history", action="store_true", help="Do not read or write the BigQuery run history")
    run.add_argument("--force-email", action="store_true", help="On a scheduled run, send even if the scheduled email was already sent")
    run.add_argument(
        "--scheduled",
        action="store_true",
        help="Mark this as the Cloud Scheduler run. Only scheduled runs are protected against sending the same email twice; manual runs always send and never block the scheduled one.",
    )
    run.add_argument("--day-boundary-tz", help="Override the day boundary timezone, for example UTC, for validation runs")
    run.add_argument("--output-dir", help="Folder for the workbook (default: OUTPUT_DIR or output.local_dir)")
    run.add_argument(
        "--email",
        choices=["both", "main", "summary"],
        default="both",
        help="Which emails to send on weekly and monthly runs: the main report, the summary, or both (default)",
    )
    archive = run.add_mutually_exclusive_group()
    archive.add_argument("--archive", dest="archive", action="store_true", default=None, help="Save the run's files to the bucket even when no email is sent")
    archive.add_argument("--no-archive", dest="archive", action="store_false", help="Do not save the run's files to the bucket")

    discover = sub.add_parser("discover", parents=[common], help="Write a discovery workbook for a period")
    discover.add_argument("--month", type=_month, help="Month to analyse, YYYY-MM")
    discover.add_argument("--start", type=_date, help="First day, YYYY-MM-DD")
    discover.add_argument("--end", type=_date, help="Last day, YYYY-MM-DD")
    discover.add_argument("--day-boundary-tz", help="Override the day boundary timezone")
    discover.add_argument("--output-dir", help="Output folder")

    sub.add_parser("validate-config", parents=[common], help="Load and check the configuration files")

    test = sub.add_parser("send-test", parents=[common], help="Send a test email with the configured SMTP settings")
    test.add_argument("--to", action="append", help="Recipient (default: email.to)")

    sample = sub.add_parser("sample", parents=[common], help="Build a workbook from synthetic data, no GCP access needed")
    sample.add_argument("--run-date", type=_date, default=date(2026, 11, 22), help="Run date for the sample")
    sample.add_argument("--type", choices=REPORT_TYPES, help="Force the report type")
    sample.add_argument("--output-dir", help="Output folder")
    return parser


def _setup_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, str(level).upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stdout,
    )
    for noisy in ("google", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def _cmd_run(args, config) -> int:
    from .pipeline import execute_run, send_failure_email, today_in, with_timezone

    config = with_timezone(config, args.day_boundary_tz)
    if args.report_date:
        run_date = args.report_date + timedelta(days=config.lag_days)
    else:
        run_date = args.run_date or today_in(config)
    log.info("Configuration: %s (version %s)", config.source, config.fingerprint)
    log.info(
        "Email settings from %s: sender %s, %d recipient(s)",
        config.email.source,
        config.email.sender or "(empty)",
        len(config.email.to) + len(config.email.cc),
    )
    if not os.environ.get("EMAIL_SETTINGS") and any(name in os.environ for name in ("CONFIG_SECRET", "EMAIL_SECRET", "SMTP_SETTINGS")):
        log.warning("A secret is mounted under another variable name; the email settings secret must be mounted as EMAIL_SETTINGS")
    try:
        result = execute_run(
            config,
            run_date,
            report_type=args.type,
            send_email=not args.no_email,
            use_history=not args.no_history,
            force_email=args.force_email,
            output_dir=args.output_dir,
            email_kinds=args.email,
            archive=args.archive,
            scheduled=args.scheduled,
        )
    except Exception as exc:
        log.error("Run for %s failed: %s", run_date, exc)
        log.debug(traceback.format_exc())
        if not args.no_email:
            try:
                send_failure_email(config, run_date, "".join(traceback.format_exception_only(type(exc), exc)).strip())
            except Exception as mail_exc:
                log.error("Failure email could not be sent: %s", mail_exc)
        raise
    log.info("Report: %s", result.report.subject)
    log.info("Workbook: %s", result.workbook)
    log.info("Email preview: %s", result.email_preview)
    log.info("Email sent: %s", "yes" if result.email_sent else "no")
    if result.summary_preview is not None:
        log.info("Summary email preview: %s", result.summary_preview)
        log.info("Summary email sent: %s", "yes" if result.summary_sent else "no")
    if result.workbook_uri:
        log.info("Archived to: %s", result.workbook_uri)
    return 0


def _cmd_discover(args, config) -> int:
    from .bq import BigQueryRunner
    from .discovery import run_discovery
    from .periods import month_end
    from .pipeline import resolve_output_dir, with_timezone

    config = with_timezone(config, args.day_boundary_tz)
    if args.month:
        start, end = args.month, month_end(args.month)
    elif args.start and args.end:
        start, end = args.start, args.end
    else:
        raise SystemExit("Provide --month YYYY-MM or both --start and --end")
    runner = BigQueryRunner(config.query_project)
    workbook, draft = run_discovery(config, runner, start, end, resolve_output_dir(config, args.output_dir))
    log.info("Discovery workbook: %s", workbook)
    log.info("Draft project owners: %s", draft)
    return 0


def _cmd_validate(config) -> int:
    print(f"Configuration loaded from {config.source} (version {config.fingerprint})")
    print(f"  Billing table:            {config.billing_table}")
    print(f"  Label-driven project:     {config.main_project}")
    print(f"  Owner-attached projects:  {len(config.project_owners)} (read from project_owners.yaml in that folder)")
    if config.unassigned_projects:
        print(f"  Projects with no owner:   {', '.join(config.unassigned_projects)}")
    print(f"  Label sheet projects:     {', '.join(config.label_detail_projects) or 'none'}")
    print(f"  Central rules:            {', '.join(r.id for r in config.central_rules)}")
    print(f"  Reassignment rules:       {', '.join(r.id for r in config.reassign_rules)}")
    print(f"  Day boundary:             {config.timezone} ({config.time_basis})")
    print(f"  Run date calendar:        {config.schedule_timezone}")
    print(f"  Cost measure:             {config.cost_measure}")
    missing = config.email.missing_fields()
    if config.email.enabled and missing:
        print(f"  Email:                    enabled but incomplete, fill {', '.join(missing)} (settings from {config.email.source})")
    else:
        recipients = len(config.email.to) + len(config.email.cc)
        status = "enabled" if config.email.enabled else "disabled"
        print(f"  Email:                    {status}, {recipients} recipient(s), settings from {config.email.source}")
    print(f"  Run history:              {config.history.dataset if config.history.enabled else 'disabled'}")
    gsu = config.gsu
    if gsu.enabled:
        detection = "detected from Cloud Monitoring" if gsu.auto_detect else f"fixed to {gsu.model_id} in {gsu.location}"
        print(f"  GSU models:               {detection}")
        if config.gsu_orders_loaded:
            today = datetime.now(ZoneInfo(config.schedule_timezone)).date()
            active = [o for o in config.gsu_orders if o.active_on(today)]
            described = "; ".join(f"{o.order}: {o.gsus:g} x {o.model} ({o.region}), {o.term or 'term not given'}, ends {o.end:%d %b %Y}" for o in active)
            print(f"  GSU orders:               {len(config.gsu_orders)} in gsu_orders.yaml, {len(active)} active today")
            if described:
                print(f"                            {described}")
        else:
            print("  GSU orders:               gsu_orders.yaml not found (optional; terms and end dates will not be shown)")
    return 0


def _cmd_send_test(args, config) -> int:
    from .mailer import build_message, send_message

    recipients = args.to or config.email.to
    missing = [m for m in config.email.missing_fields() if not (m == "email.to" and recipients)]
    if missing:
        raise ConfigError("Fill these settings in report.yaml first: " + ", ".join(missing))
    subject = f"{config.email.subject_prefix} | Test message"
    text = "This is a test message from gcp-cost-reporter. SMTP settings are working."
    html = f"<html><body><p>{text}</p></body></html>"
    message = build_message(config.email, subject, html, text, recipients)
    send_message(config.email, message, recipients)
    log.info("Test email sent to %s", ", ".join(recipients))
    return 0


def _cmd_sample(args, config) -> int:
    from .pipeline import generate, plan_for, resolve_output_dir
    from .sample import SampleRunner

    plan = plan_for(config, args.run_date, args.type)
    runner = SampleRunner(config, plan.window_start, plan.window_end)
    report, workbook, preview = generate(config, runner, plan, resolve_output_dir(config, args.output_dir), monitoring=runner.monitoring)
    log.info("Sample report: %s", report.subject)
    log.info("Workbook: %s", workbook)
    log.info("Email preview: %s", preview)
    summary = report.extra.get("previews", {}).get("summary")
    if summary is not None:
        log.info("Summary email preview: %s", summary)
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    _setup_logging(args.log_level)
    try:
        config = load_config(args.config)
    except ConfigError as exc:
        log.error("%s", exc)
        return 2
    try:
        if args.command == "run":
            return _cmd_run(args, config)
        if args.command == "discover":
            return _cmd_discover(args, config)
        if args.command == "validate-config":
            return _cmd_validate(config)
        if args.command == "send-test":
            return _cmd_send_test(args, config)
        if args.command == "sample":
            return _cmd_sample(args, config)
    except ConfigError as exc:
        log.error("%s", exc)
        return 2
    except Exception:
        log.exception("Command %s failed", args.command)
        return 1
    return 1


if __name__ == "__main__":
    sys.exit(main())
