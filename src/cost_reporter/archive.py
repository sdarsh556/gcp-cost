from __future__ import annotations

import json
import logging
from datetime import date, datetime, timezone
from pathlib import Path

from .changes import management_frame

log = logging.getLogger(__name__)


def folder_uri(base_uri: str, report_day: date) -> str:
    return f"{base_uri.rstrip('/')}/{report_day:%Y}/{report_day:%m}/{report_day:%d}"


def prepare_files(report, workbook: Path, output_dir: Path, sent: dict[str, bool]) -> dict[str, Path]:
    from .excel import write_sheets

    plan = report.plan
    day = plan.report_day
    staging = output_dir / "archive" / f"{day:%Y-%m-%d}_{plan.report_type}"
    staging.mkdir(parents=True, exist_ok=True)
    files: dict[str, Path] = {}

    email_workbook = report.extra.get("email_workbook")
    if email_workbook is not None and Path(email_workbook).exists():
        files[Path(email_workbook).name] = Path(email_workbook)
    if workbook.exists():
        files[workbook.name] = workbook

    gsu_result = report.extra.get("gsu")
    if gsu_result is not None and getattr(gsu_result, "sheet", None) is not None:
        gsu_path = write_sheets(staging / f"GSU_Economics_{day:%Y-%m-%d}.xlsx", [gsu_result.sheet])
        files[gsu_path.name] = gsu_path
        hourly = getattr(gsu_result, "hourly", None)
        if getattr(gsu_result, "available", False) and hourly is not None and len(hourly):
            csv_path = staging / f"gsu_hourly_{day:%Y-%m-%d}.csv"
            hourly.to_csv(csv_path, index=False, encoding="utf-8-sig")
            files[csv_path.name] = csv_path

    view_path = staging / "management_view.csv"
    management_frame(report.management, plan).to_csv(view_path, index=False, encoding="utf-8-sig")
    files[view_path.name] = view_path

    previews = report.extra.get("previews", {})
    for kind, name in (("main", "email_main.html"), ("summary", "email_summary.html")):
        path = previews.get(kind)
        if path is not None and Path(path).exists():
            files[name] = Path(path)

    manifest = {
        "report_type": plan.report_type,
        "run_date": plan.run_date.isoformat(),
        "report_day": day.isoformat(),
        "periods": [{"label": p.label, "start": p.start.isoformat(), "end": p.end.isoformat()} for p in plan.periods],
        "grand_totals": {label: round(value, 2) for label, value in report.grand_totals.items()},
        "subject": report.subject,
        "provisional": bool(report.provisional),
        "config_version": report.config.fingerprint,
        "emails_sent": sent,
        "generated_at": report.generated_at.isoformat(),
        "archived_at": datetime.now(timezone.utc).isoformat(),
        "files": sorted(list(files) + ["manifest.json"]),
    }
    manifest_path = staging / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    files["manifest.json"] = manifest_path
    return files


def upload(files: dict[str, Path], base_uri: str, report_day: date) -> str:
    from google.cloud import storage

    target = folder_uri(base_uri, report_day)
    without_scheme = target[len("gs://"):]
    bucket_name, _, prefix = without_scheme.partition("/")
    bucket = storage.Client().bucket(bucket_name)
    for name, path in files.items():
        blob_name = f"{prefix}/{name}" if prefix else name
        bucket.blob(blob_name).upload_from_filename(str(path))
    log.info("Archived %d files to %s", len(files), target)
    return target
