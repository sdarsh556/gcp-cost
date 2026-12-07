from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml

from .text import normalize_token, title_from_id

log = logging.getLogger(__name__)

CONFIG_FILES = (
    "report.yaml",
    "label_keys.yaml",
    "env_values.yaml",
    "portfolios.yaml",
    "project_owners.yaml",
    "project_display_names.yaml",
    "rules.yaml",
)
OPTIONAL_CONFIG_FILES = ("gsu_orders.yaml",)

COST_MEASURES = {
    "cost_at_effective_price_default": "cost_eff_default",
    "cost": "cost",
    "cost_at_list": "cost_at_list",
}

HIERARCHY_KEYS = ("portfolio", "application", "app_owner", "team", "env")
EMAIL_SETTINGS_ENV = "EMAIL_SETTINGS"

_TABLE_RE = re.compile(r"^[A-Za-z0-9_\-]+\.[A-Za-z0-9_]+\.[A-Za-z0-9_\-]+$")
_DATASET_RE = re.compile(r"^[A-Za-z0-9_\-]+\.[A-Za-z0-9_]+$")


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Matcher:
    projects: tuple[str, ...]
    any_project: bool
    services: tuple[str, ...]
    service_regex: re.Pattern | None
    sku_ids: tuple[str, ...]
    sku_regex: re.Pattern | None
    exclude_sku_regex: re.Pattern | None

    def matches(self, project_id: str, service: str, sku_id: str, sku: str, main_project: str) -> bool:
        if not self.any_project:
            allowed = {main_project if p == "main" else p for p in self.projects}
            if project_id not in allowed:
                return False
        if self.services and service.strip().lower() not in self.services:
            return False
        if self.service_regex is not None and not self.service_regex.search(service):
            return False
        if self.sku_ids or self.sku_regex is not None:
            by_id = bool(self.sku_ids) and sku_id in self.sku_ids
            by_text = self.sku_regex is not None and bool(self.sku_regex.search(sku))
            if not (by_id or by_text):
                return False
        if self.exclude_sku_regex is not None and self.exclude_sku_regex.search(sku):
            return False
        return True


@dataclass(frozen=True)
class CentralRule:
    id: str
    matcher: Matcher
    line_item: str
    fallback_line_item: str
    include_labelled: bool


@dataclass(frozen=True)
class ReassignRule:
    id: str
    matcher: Matcher
    owner_id: str
    line_item: str | None


@dataclass(frozen=True)
class LineItemRule:
    id: str
    matcher: Matcher
    line_item: str


@dataclass(frozen=True)
class SplitRule:
    id: str
    matcher: Matcher
    shares: tuple[tuple[str, float], ...]
    line_item: str | None


@dataclass(frozen=True)
class DefaultOwnerRule:
    owner_id: str
    exclude_services: tuple[str, ...]
    only_existing_services: bool


@dataclass
class EmailConfig:
    enabled: bool = True
    smtp_host: str = ""
    smtp_port: int = 465
    security: str = "ssl"
    verify_tls: bool = True
    ca_file: str = ""
    login: bool = True
    username: str = ""
    password: str = ""
    sender: str = ""
    to: list[str] = field(default_factory=list)
    cc: list[str] = field(default_factory=list)
    failure_to: list[str] = field(default_factory=list)
    subject_prefix: str = "GCP Cost Report"
    attach_workbook: bool = True
    max_attachment_mb: float = 5.0
    include_gsu_section: bool = False
    summary_enabled: bool = True
    summary_weekly_subject: str = "GCP Weekly Cost Report"
    summary_monthly_subject: str = "GCP Monthly Cost Report"
    summary_include_footnote: bool = True
    timeout_seconds: int = 60
    source: str = "report.yaml"

    def missing_fields(self) -> list[str]:
        missing = []
        if not self.smtp_host:
            missing.append("email.smtp_host")
        if not self.sender:
            missing.append("email.sender")
        if not self.to:
            missing.append("email.to")
        if self.login and not self.username:
            missing.append("email.username")
        return missing


@dataclass
class HistoryConfig:
    enabled: bool = True
    dataset: str = ""
    location: str = "asia-south1"


DEFAULT_TOKEN_WEIGHTS = {"input": 1.0, "cached_input": 0.1, "output": 6.0, "thinking": 6.0}


@dataclass
class GsuConfig:
    enabled: bool = True
    project: str = ""
    location: str = "asia-south1"
    model_id: str = "gemini-3.5-flash"
    billing_sku_match: str = "gemini 3.5 flash"
    billing_sku_exclude_regex: str = r"(?i)flash[\s-]*lite"
    commitment_end: object = None
    scenario_max_gsus: int = 10
    gsu_cost_per_gsu_day: float | None = None
    token_weights: dict = field(default_factory=lambda: dict(DEFAULT_TOKEN_WEIGHTS))
    headroom_tolerance_units: float = 0.0
    classification_min_tokens: float = 1_000_000.0
    shared_only_share: float = 0.8
    confirmed_shared_margin: float = 0.05
    confirmed_shared_min_share: float = 0.01
    fallback_gsus: float = 6.0
    fallback_tokens_per_second_per_gsu: float = 675.0
    auto_detect: bool = True
    auto_weights: bool = True
    weight_change_flag: float = 0.2
    model_aliases: dict = field(default_factory=dict)
    change_compare_days: int = 7
    history_days: int = 120
    renewal_warning_days: int = 30
    term_prices: dict = field(default_factory=dict)
    split_fee_by_model: bool = True
    line_name: str = "{model} GSU"
    model_names: dict = field(default_factory=dict)


@dataclass(frozen=True)
class GsuOrder:
    order: str
    model: str
    region: str
    gsus: float
    term: str
    start: object
    end: object
    price_per_gsu_day: float | None = None
    start_at: object = None
    end_at: object = None

    @property
    def starts(self) -> datetime:
        return self.start_at or datetime(self.start.year, self.start.month, self.start.day)

    @property
    def ends(self) -> datetime:
        return self.end_at or datetime(self.end.year, self.end.month, self.end.day)

    def active_on(self, day) -> bool:
        day_start = datetime(day.year, day.month, day.day)
        return self.starts < day_start + timedelta(days=1) and self.ends > day_start

    def active_at(self, moment: datetime) -> bool:
        return self.starts <= moment < self.ends

    def hours_on(self, day) -> float:
        day_start = datetime(day.year, day.month, day.day)
        first = max(self.starts, day_start)
        last = min(self.ends, day_start + timedelta(days=1))
        return max(0.0, (last - first).total_seconds() / 3600.0)


@dataclass
class Thresholds:
    anomaly_ratio: float = 1.5
    anomaly_min_amount: float = 5000.0
    restatement_min_amount: float = 100.0
    freshness_hours: float = 2.0
    top_n: int = 25
    max_data_rows: int = 400000
    token_spike_min_tokens: float = 50_000_000.0
    data_check_min_ratio: float = 0.5
    data_check_days: int = 7
    tieout_max_difference: float = 1000.0


@dataclass
class ChangesConfig:
    min_amount_daily: float = 0.0
    min_amount_weekly: float = 0.0
    min_amount_monthly: float = 0.0
    top_increases: int = 5
    top_decreases: int = 3
    top_new: int = 5
    anomaly_email_max: int = 5
    anomaly_history_days: int = 28
    anomaly_min_history_days: int = 14
    anomaly_z_threshold: float = 3.5
    anomaly_scale_floor: float = 0.10
    weekday_ratio: float = 1.5
    sustained_rise_pct: float = 0.20
    unit_cost_ratio: float = 1.3

    def min_amount(self, report_type: str) -> float:
        return {"daily": self.min_amount_daily, "weekly": self.min_amount_weekly, "monthly": self.min_amount_monthly}.get(report_type, self.min_amount_daily)


@dataclass
class AppConfig:
    billing_table: str
    query_project: str | None
    main_project: str
    label_detail_projects: list[str]
    timezone: str
    cost_measure: str
    lag_days: int
    month_report_day: int
    week_report_days: dict[int, tuple[int, int]]
    partition_filter: bool
    partition_buffer_days: int
    unlabelled_resource_limit: int
    mandatory_labels: list[str]
    genai_services: list[str]
    token_units: list[str]
    thresholds: Thresholds
    management_footnote: str
    email: EmailConfig
    history: HistoryConfig
    output_dir: str
    output_gcs_uri: str
    key_aliases: dict[str, str]
    ignored_prefixes: list[str]
    ignored_keys: list[str]
    env_aliases: dict[str, str]
    env_values: list[str]
    portfolio_display: dict[str, str]
    portfolio_aliases: dict[str, str]
    project_owners: dict[str, str]
    project_display: dict[str, str]
    central_rules: list[CentralRule]
    reassign_rules: list[ReassignRule]
    line_item_rules: list[LineItemRule]
    source: str = ""
    fingerprint: str = ""
    unassigned_projects: list[str] = field(default_factory=list)
    gsu: GsuConfig = field(default_factory=GsuConfig)
    changes: ChangesConfig = field(default_factory=ChangesConfig)
    split_rules: list[SplitRule] = field(default_factory=list)
    default_owner: DefaultOwnerRule | None = None
    schedule_timezone: str = "Asia/Kolkata"
    gsu_orders: list[GsuOrder] = field(default_factory=list)
    gsu_orders_loaded: bool = False

    @property
    def time_basis(self) -> str:
        if self.timezone == "America/Los_Angeles":
            return "Pacific time (the billing console's days)"
        if self.timezone == "Asia/Kolkata":
            return "IST days"
        return f"{self.timezone} days"

    @property
    def label_projects(self) -> list[str]:
        return [self.main_project] + [p for p in self.label_detail_projects if p != self.main_project]

    @property
    def measure_column(self) -> str:
        return COST_MEASURES[self.cost_measure]

    @property
    def tzinfo(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    def owner_display(self, owner_id: str | None) -> str:
        if not owner_id:
            return ""
        return self.portfolio_display.get(owner_id) or title_from_id(owner_id)

    def known_portfolio_ids(self) -> set[str]:
        ids = set(self.portfolio_display)
        ids.update(self.portfolio_aliases.values())
        ids.update(self.project_owners.values())
        ids.update(rule.owner_id for rule in self.reassign_rules)
        ids.update(owner for rule in self.split_rules for owner, _ in rule.shares)
        if self.default_owner is not None:
            ids.add(self.default_owner.owner_id)
        return ids

    def project_mode(self, project_id: str) -> str:
        if not project_id:
            return "Account level"
        if project_id == self.main_project:
            return "Label-driven"
        if project_id in self.project_owners:
            if project_id in self.label_detail_projects:
                return "Owner (with label sheet)"
            return "Owner"
        return "Unmapped"


def _read_yaml(path: Path) -> Any:
    if not path.exists():
        raise ConfigError(f"Missing configuration file: {path}")
    with path.open("r", encoding="utf-8") as handle:
        try:
            return yaml.safe_load(handle)
        except (yaml.YAMLError, ValueError) as exc:
            raise ConfigError(f"{path.name} is not valid YAML: {exc}") from exc


def _as_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [str(v) for v in value if v is not None and str(v).strip() != ""]
    return [str(value)]


def _compile(pattern: Any, where: str, errors: list[str]) -> re.Pattern | None:
    if pattern in (None, ""):
        return None
    try:
        return re.compile(str(pattern))
    except re.error as exc:
        errors.append(f"{where}: invalid regular expression {pattern!r} ({exc})")
        return None


def _matcher(spec: dict, where: str, errors: list[str], default_projects: str = "main") -> Matcher:
    raw_projects = spec.get("projects", default_projects)
    projects = _as_list(raw_projects)
    any_project = any(p.strip().lower() == "any" for p in projects)
    if not any_project and not projects:
        projects = ["main"]
    return Matcher(
        projects=tuple(p.strip() for p in projects if p.strip().lower() != "any"),
        any_project=any_project,
        services=tuple(s.strip().lower() for s in _as_list(spec.get("services"))),
        service_regex=_compile(spec.get("service_regex"), where, errors),
        sku_ids=tuple(s.strip() for s in _as_list(spec.get("sku_ids"))),
        sku_regex=_compile(spec.get("sku_regex"), where, errors),
        exclude_sku_regex=_compile(spec.get("exclude_sku_regex"), where, errors),
    )


def _portfolio_id(value: Any, aliases: dict[str, str]) -> str:
    token = normalize_token(value)
    return aliases.get(token, token)


SECRET_KEYS = {
    "EMAIL_ENABLED": "enabled",
    "SMTP_HOST": "smtp_host",
    "SMTP_PORT": "smtp_port",
    "SMTP_SECURITY": "security",
    "SMTP_VERIFY_TLS": "verify_tls",
    "SMTP_CA_FILE": "ca_file",
    "SMTP_LOGIN": "login",
    "SMTP_USERNAME": "username",
    "SMTP_PASSWORD": "password",
    "SMTP_TIMEOUT_SECONDS": "timeout_seconds",
    "SENDER_EMAIL": "sender",
    "EMAIL_TO": "to",
    "EMAIL_CC": "cc",
    "EMAIL_FAILURE_TO": "failure_to",
    "EMAIL_SUBJECT_PREFIX": "subject_prefix",
}
_SECRET_BOOLEANS = {"enabled", "verify_tls", "login"}
_SECRET_INTEGERS = {"smtp_port", "timeout_seconds"}
_SECRET_LISTS = {"to", "cc", "failure_to"}


def _secret_value(name: str, value: str, errors: list[str]):
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        value = value[1:-1]
    if name in _SECRET_BOOLEANS:
        lowered = value.lower()
        if lowered in ("true", "yes", "1", "on"):
            return True
        if lowered in ("false", "no", "0", "off", ""):
            return False
        errors.append(f"{EMAIL_SETTINGS_ENV}: {name} must be true or false, got {value!r}")
        return None
    if name in _SECRET_INTEGERS:
        try:
            return int(value)
        except ValueError:
            errors.append(f"{EMAIL_SETTINGS_ENV}: {name} must be a whole number, got {value!r}")
            return None
    if name in _SECRET_LISTS:
        return [part.strip() for part in re.split(r"[,;]", value) if part.strip()]
    return value


def parse_email_secret(payload: str, errors: list[str]) -> dict | None:
    text = payload.strip()
    if text.startswith("{"):
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            errors.append(f"{EMAIL_SETTINGS_ENV}: not valid JSON ({exc.msg} at position {exc.pos})")
            return None
        if not isinstance(data, dict):
            errors.append(f"{EMAIL_SETTINGS_ENV}: must be a JSON object")
            return None
        unknown = sorted(k for k in data if k not in EmailConfig.__dataclass_fields__)
        if unknown:
            errors.append(f"{EMAIL_SETTINGS_ENV}: unknown keys {unknown}")
        return {k: v for k, v in data.items() if k in EmailConfig.__dataclass_fields__}
    result: dict = {}
    unknown: list[str] = []
    for number, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.lower().startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            errors.append(f"{EMAIL_SETTINGS_ENV}: line {number} is not in KEY=VALUE form")
            continue
        key, _, value = line.partition("=")
        key = key.strip().upper()
        name = SECRET_KEYS.get(key)
        if name is None:
            unknown.append(key)
            continue
        parsed = _secret_value(name, value, errors)
        if parsed is not None:
            result[name] = parsed
    if unknown:
        errors.append(f"{EMAIL_SETTINGS_ENV}: unknown keys {sorted(unknown)}; allowed keys are {sorted(SECRET_KEYS)}")
    return result


def resolve_config_dir(explicit: str | None = None) -> str:
    if explicit:
        return explicit
    env_value = os.environ.get("CONFIG_DIR")
    if env_value:
        return env_value
    return str(Path.cwd() / "config")


def _download_gcs_dir(uri: str) -> Path:
    from google.cloud import storage

    without_scheme = uri[len("gs://"):]
    bucket_name, _, prefix = without_scheme.partition("/")
    prefix = prefix.rstrip("/")
    target = Path(tempfile.mkdtemp(prefix="cost-reporter-config-"))
    client = storage.Client()
    bucket = client.bucket(bucket_name)
    for name in CONFIG_FILES:
        blob_name = f"{prefix}/{name}" if prefix else name
        blob = bucket.blob(blob_name)
        blob.download_to_filename(str(target / name))
    for name in OPTIONAL_CONFIG_FILES:
        blob_name = f"{prefix}/{name}" if prefix else name
        blob = bucket.blob(blob_name)
        if blob.exists():
            blob.download_to_filename(str(target / name))
        else:
            log.info("Optional configuration file %s is not in %s", name, uri)
    log.info("Configuration downloaded from %s", uri)
    return target


def _parse_date(value: Any):
    if hasattr(value, "year") and not isinstance(value, datetime):
        return value
    if isinstance(value, datetime):
        return value.date()
    return datetime.strptime(str(value).strip(), "%Y-%m-%d").date()


def _parse_moment(value: Any) -> tuple[Any, datetime | None]:
    if isinstance(value, datetime):
        moment = value.replace(tzinfo=None)
        return moment.date(), (moment if (moment.hour, moment.minute, moment.second) != (0, 0, 0) else None)
    if hasattr(value, "year"):
        return value, None
    text = str(value).strip().replace("T", " ")
    for pattern in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            moment = datetime.strptime(text, pattern)
            return moment.date(), (moment if (moment.hour, moment.minute, moment.second) != (0, 0, 0) else None)
        except ValueError:
            continue
    return datetime.strptime(text, "%Y-%m-%d").date(), None


def parse_gsu_orders(raw: Any, errors: list[str]) -> list[GsuOrder]:
    if raw is None:
        return []
    entries = raw.get("orders") if isinstance(raw, dict) else raw
    if entries is None:
        return []
    if not isinstance(entries, list):
        errors.append("gsu_orders.yaml: expected a list of orders under 'orders:'")
        return []
    orders: list[GsuOrder] = []
    for index, spec in enumerate(entries, start=1):
        where = f"gsu_orders.yaml order {index}"
        if not isinstance(spec, dict):
            errors.append(f"{where}: each order must be a mapping")
            continue
        missing = [key for key in ("order", "model", "region", "gsus", "start", "end") if spec.get(key) in (None, "")]
        if missing:
            errors.append(f"{where}: missing {', '.join(missing)}")
            continue
        try:
            start, start_at = _parse_moment(spec["start"])
            end, end_at = _parse_moment(spec["end"])
        except ValueError:
            errors.append(f"{where}: start and end must be dates in YYYY-MM-DD format, optionally with a time as YYYY-MM-DD HH:MM")
            continue
        starts = start_at or datetime(start.year, start.month, start.day)
        ends = end_at or datetime(end.year, end.month, end.day)
        if ends <= starts:
            errors.append(f"{where}: end must be after start")
            continue
        try:
            gsus = float(spec["gsus"])
        except (TypeError, ValueError):
            errors.append(f"{where}: gsus must be a number")
            continue
        price = spec.get("price_per_gsu_day")
        try:
            price = float(price) if price not in (None, "") else None
        except (TypeError, ValueError):
            errors.append(f"{where}: price_per_gsu_day must be a number")
            continue
        orders.append(
            GsuOrder(
                order=str(spec["order"]).strip(),
                model=str(spec["model"]).strip(),
                region=str(spec["region"]).strip(),
                gsus=gsus,
                term=str(spec.get("term") or "").strip(),
                start=start,
                end=end,
                price_per_gsu_day=price,
                start_at=start_at,
                end_at=end_at,
            )
        )
    by_order: dict[str, list[GsuOrder]] = {}
    for order in orders:
        by_order.setdefault(order.order, []).append(order)
    for order_id, periods in by_order.items():
        periods.sort(key=lambda o: o.starts)
        for previous, current in zip(periods, periods[1:]):
            if current.starts < previous.ends:
                errors.append(
                    f"gsu_orders.yaml: order {order_id} has overlapping periods ({previous.starts:%Y-%m-%d %H:%M} to {previous.ends:%Y-%m-%d %H:%M} "
                    f"and {current.starts:%Y-%m-%d %H:%M} to {current.ends:%Y-%m-%d %H:%M}); each period must end where the next starts"
                )
    return orders


def load_config(location: str | None = None) -> AppConfig:
    source = resolve_config_dir(location)
    directory = _download_gcs_dir(source) if source.startswith("gs://") else Path(source)
    if not directory.is_dir():
        raise ConfigError(f"Configuration directory not found: {directory}")

    raw_files = {name: _read_yaml(directory / name) for name in CONFIG_FILES}
    optional_present = [name for name in OPTIONAL_CONFIG_FILES if (directory / name).exists()]
    for name in optional_present:
        raw_files[name] = _read_yaml(directory / name)
    digest = hashlib.sha256()
    for name in (*CONFIG_FILES, *optional_present):
        digest.update((directory / name).read_bytes())

    errors: list[str] = []
    report = raw_files["report.yaml"] or {}
    labels = raw_files["label_keys.yaml"] or {}
    env_values_raw = raw_files["env_values.yaml"] or {}
    portfolios = raw_files["portfolios.yaml"] or {}
    owners_raw = raw_files["project_owners.yaml"] or {}
    display_raw = raw_files["project_display_names.yaml"] or {}
    rules = raw_files["rules.yaml"] or {}

    table = str(report.get("billing_export_table", "")).strip()
    if not _TABLE_RE.match(table):
        errors.append("report.yaml: billing_export_table must look like project.dataset.table")
    main_project = str(report.get("main_project", "")).strip()
    if not main_project:
        errors.append("report.yaml: main_project is required")

    timezone = str(report.get("timezone", "America/Los_Angeles"))
    schedule_timezone = str(report.get("schedule_timezone", "Asia/Kolkata"))
    for name, value in (("timezone", timezone), ("schedule_timezone", schedule_timezone)):
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            errors.append(f"report.yaml: unknown {name} {value!r} (install the tzdata package on Windows)")

    cost_measure = str(report.get("cost_measure", "cost_at_effective_price_default"))
    if cost_measure not in COST_MEASURES:
        errors.append(f"report.yaml: cost_measure must be one of {sorted(COST_MEASURES)}")

    schedule = report.get("schedule") or {}
    week_days: dict[int, tuple[int, int]] = {}
    for run_day, span in (schedule.get("week_report_days") or {9: [1, 7], 16: [8, 14], 23: [15, 21]}).items():
        try:
            start, end = int(span[0]), int(span[1])
            week_days[int(run_day)] = (start, end)
        except (TypeError, ValueError, IndexError):
            errors.append(f"report.yaml: schedule.week_report_days entry {run_day!r} must be [start, end]")

    query = report.get("query") or {}
    genai = report.get("genai") or {}
    thresholds = Thresholds(**{k: v for k, v in (report.get("thresholds") or {}).items() if k in Thresholds.__dataclass_fields__})

    changes_raw = report.get("changes") or {}
    changes = ChangesConfig()
    for name, value in changes_raw.items():
        if name == "min_amount" and isinstance(value, dict):
            for kind, amount in value.items():
                attribute = f"min_amount_{kind}"
                if attribute in ChangesConfig.__dataclass_fields__:
                    setattr(changes, attribute, float(amount))
        elif name in ChangesConfig.__dataclass_fields__:
            setattr(changes, name, type(getattr(changes, name))(value))
        else:
            errors.append(f"report.yaml: unknown setting changes.{name}")

    email_raw = dict(report.get("email") or {})
    email_source = "report.yaml"
    secret_payload = os.environ.get(EMAIL_SETTINGS_ENV, "").strip()
    if secret_payload:
        overlay = parse_email_secret(secret_payload, errors)
        if overlay is not None:
            email_raw.update(overlay)
            email_source = f"{EMAIL_SETTINGS_ENV} (Secret Manager)"
    email = EmailConfig(**{k: v for k, v in email_raw.items() if k in EmailConfig.__dataclass_fields__})
    email.source = email_source
    email.to = _as_list(email.to)
    email.cc = _as_list(email.cc)
    email.failure_to = _as_list(email.failure_to)
    if email.security not in ("ssl", "starttls", "none"):
        errors.append("report.yaml: email.security must be ssl, starttls or none")

    history_raw = report.get("history") or {}
    history = HistoryConfig(**{k: v for k, v in history_raw.items() if k in HistoryConfig.__dataclass_fields__})
    if history.enabled and not _DATASET_RE.match(history.dataset or ""):
        errors.append("report.yaml: history.dataset must look like project.dataset")

    output = report.get("output") or {}

    key_aliases: dict[str, str] = {}
    hierarchy = labels.get("hierarchy") or {}
    for canonical in HIERARCHY_KEYS:
        if canonical not in hierarchy:
            errors.append(f"label_keys.yaml: hierarchy.{canonical} is required")
    for canonical, aliases in hierarchy.items():
        if canonical not in HIERARCHY_KEYS:
            errors.append(f"label_keys.yaml: unknown hierarchy key {canonical!r}; allowed {list(HIERARCHY_KEYS)}")
            continue
        for alias in [canonical, *_as_list(aliases)]:
            token = normalize_token(alias)
            if token in key_aliases and key_aliases[token] != canonical:
                errors.append(f"label_keys.yaml: alias {alias!r} is listed under both {key_aliases[token]} and {canonical}")
            key_aliases[token] = canonical

    env_aliases: dict[str, str] = {}
    for canonical, aliases in env_values_raw.items():
        canonical_token = normalize_token(canonical)
        for alias in [canonical, *_as_list(aliases)]:
            env_aliases[normalize_token(alias)] = canonical_token

    portfolio_aliases: dict[str, str] = {}
    for alias, target in (portfolios.get("aliases") or {}).items():
        portfolio_aliases[normalize_token(alias)] = normalize_token(target)
    portfolio_display = {
        normalize_token(pid): str(name).strip()
        for pid, name in (portfolios.get("display_names") or {}).items()
        if name is not None and str(name).strip()
    }

    project_owners: dict[str, str] = {}
    unassigned_projects: list[str] = []
    for project_id, owner in owners_raw.items():
        if owner is None or str(owner).strip() == "":
            unassigned_projects.append(str(project_id).strip())
            continue
        project_id = str(project_id).strip()
        if project_id == main_project:
            errors.append(f"project_owners.yaml: {main_project} is the label-driven project and must not be listed")
            continue
        project_owners[project_id] = _portfolio_id(owner, portfolio_aliases)
    project_display = {
        str(pid).strip(): str(name).strip()
        for pid, name in display_raw.items()
        if name is not None and str(name).strip()
    }

    label_detail = [p.strip() for p in _as_list(report.get("label_detail_projects"))]
    for project_id in label_detail:
        if project_id not in project_owners:
            errors.append(f"report.yaml: label_detail_projects entry {project_id} has no owner in project_owners.yaml")

    central_rules: list[CentralRule] = []
    seen_ids: set[str] = set()
    for index, spec in enumerate(rules.get("central_lines") or []):
        rule_id = str(spec.get("id") or f"central_{index + 1}")
        where = f"rules.yaml central_lines[{rule_id}]"
        if rule_id in seen_ids:
            errors.append(f"{where}: duplicate rule id")
        seen_ids.add(rule_id)
        line_item = str(spec.get("line_item") or "").strip()
        if not line_item:
            errors.append(f"{where}: line_item is required")
        central_rules.append(
            CentralRule(
                id=rule_id,
                matcher=_matcher(spec, where, errors),
                line_item=line_item,
                fallback_line_item=str(spec.get("fallback_line_item") or line_item.replace("{model}", "").strip()),
                include_labelled=bool(spec.get("include_labelled", False)),
            )
        )

    reassign_rules: list[ReassignRule] = []
    for index, spec in enumerate(rules.get("unlabelled_reassignments") or []):
        rule_id = str(spec.get("id") or f"reassign_{index + 1}")
        where = f"rules.yaml unlabelled_reassignments[{rule_id}]"
        owner = spec.get("owner")
        if not owner:
            errors.append(f"{where}: owner is required")
            continue
        reassign_rules.append(
            ReassignRule(
                id=rule_id,
                matcher=_matcher(spec, where, errors),
                owner_id=_portfolio_id(owner, portfolio_aliases),
                line_item=(str(spec["line_item"]).strip() if spec.get("line_item") else None),
            )
        )

    line_item_rules: list[LineItemRule] = []
    for index, spec in enumerate(rules.get("labelled_line_items") or []):
        rule_id = str(spec.get("id") or f"line_{index + 1}")
        where = f"rules.yaml labelled_line_items[{rule_id}]"
        if not spec.get("line_item"):
            errors.append(f"{where}: line_item is required")
            continue
        line_item_rules.append(LineItemRule(rule_id, _matcher(spec, where, errors), str(spec["line_item"]).strip()))

    split_rules: list[SplitRule] = []
    for index, spec in enumerate(rules.get("unlabelled_splits") or []):
        rule_id = str(spec.get("id") or f"split_{index + 1}")
        where = f"rules.yaml unlabelled_splits[{rule_id}]"
        owners = [_portfolio_id(owner, portfolio_aliases) for owner in _as_list(spec.get("owners"))]
        owners = [owner for owner in owners if owner]
        if not owners:
            errors.append(f"{where}: owners must list at least one portfolio")
            continue
        if len(set(owners)) != len(owners):
            errors.append(f"{where}: an owner is listed twice")
            continue
        raw_weights = spec.get("weights")
        if raw_weights in (None, "", []):
            weights_list = [1.0] * len(owners)
        else:
            try:
                weights_list = [float(w) for w in (raw_weights if isinstance(raw_weights, (list, tuple)) else [raw_weights])]
            except (TypeError, ValueError):
                errors.append(f"{where}: weights must be numbers")
                continue
            if len(weights_list) != len(owners) or any(w < 0 for w in weights_list) or sum(weights_list) <= 0:
                errors.append(f"{where}: weights must be one non-negative number per owner, with a positive total")
                continue
        total = sum(weights_list)
        split_rules.append(
            SplitRule(
                id=rule_id,
                matcher=_matcher(spec, where, errors),
                shares=tuple((owner, weight / total) for owner, weight in zip(owners, weights_list)),
                line_item=(str(spec["line_item"]).strip() if spec.get("line_item") else None),
            )
        )

    default_owner = None
    default_spec = rules.get("unlabelled_default_owner")
    if default_spec:
        owner = _portfolio_id(default_spec.get("owner"), portfolio_aliases) if default_spec.get("owner") else ""
        if not owner:
            errors.append("rules.yaml unlabelled_default_owner: owner is required")
        else:
            default_owner = DefaultOwnerRule(
                owner_id=owner,
                exclude_services=tuple(s.strip().lower() for s in _as_list(default_spec.get("exclude_services"))),
                only_existing_services=bool(default_spec.get("only_existing_services", True)),
            )

    gsu_raw = report.get("gsu") or {}
    unknown_gsu = sorted(k for k in gsu_raw if k not in GsuConfig.__dataclass_fields__)
    if unknown_gsu:
        errors.append(f"report.yaml: unknown gsu settings {unknown_gsu}")
    gsu = GsuConfig(**{k: v for k, v in gsu_raw.items() if k in GsuConfig.__dataclass_fields__ and k != "token_weights"})
    if not isinstance(gsu.model_aliases, dict):
        errors.append("report.yaml: gsu.model_aliases must map a Cloud Monitoring model id to a billing model name")
        gsu.model_aliases = {}
    gsu.model_aliases = {str(k).strip(): str(v).strip() for k, v in gsu.model_aliases.items()}
    term_prices: dict[str, float] = {}
    for term, price in (gsu.term_prices or {}).items() if isinstance(gsu.term_prices, dict) else []:
        try:
            term_prices[str(term).strip()] = float(price)
        except (TypeError, ValueError):
            errors.append(f"report.yaml: gsu.term_prices.{term} must be a number (INR per GSU per day)")
    if not isinstance(gsu.term_prices, dict):
        errors.append("report.yaml: gsu.term_prices must map a term, for example '1 year', to INR per GSU per day")
    gsu.term_prices = term_prices
    if not isinstance(gsu.model_names, dict):
        errors.append("report.yaml: gsu.model_names must map a model id, for example gemini-3.5-flash-lite, to the name shown in the report")
        gsu.model_names = {}
    gsu.model_names = {str(k).strip(): str(v).strip() for k, v in gsu.model_names.items() if v is not None and str(v).strip()}
    gsu.line_name = str(gsu.line_name or "{model} GSU").strip()
    if "{model}" not in gsu.line_name:
        errors.append("report.yaml: gsu.line_name must contain {model}, for example '{model} GSU'")
    gsu_orders = parse_gsu_orders(raw_files.get("gsu_orders.yaml"), errors)
    weights = dict(DEFAULT_TOKEN_WEIGHTS)
    for key, value in (gsu_raw.get("token_weights") or {}).items():
        if key not in DEFAULT_TOKEN_WEIGHTS:
            errors.append(f"report.yaml: gsu.token_weights key {key!r} must be one of {list(DEFAULT_TOKEN_WEIGHTS)}")
            continue
        try:
            weights[key] = float(value)
        except (TypeError, ValueError):
            errors.append(f"report.yaml: gsu.token_weights.{key} must be a number")
    gsu.token_weights = weights
    gsu.project = str(gsu.project or main_project).strip()
    if gsu.billing_sku_exclude_regex:
        _compile(gsu.billing_sku_exclude_regex, "report.yaml gsu.billing_sku_exclude_regex", errors)
    if gsu.commitment_end is not None and not hasattr(gsu.commitment_end, "year"):
        try:
            gsu.commitment_end = datetime.strptime(str(gsu.commitment_end), "%Y-%m-%d").date()
        except ValueError:
            errors.append("report.yaml: gsu.commitment_end must be a date in YYYY-MM-DD format")

    if errors:
        raise ConfigError("Configuration errors:\n  - " + "\n  - ".join(errors))

    return AppConfig(
        billing_table=table,
        query_project=(str(report.get("query_project")).strip() or None) if report.get("query_project") else None,
        main_project=main_project,
        label_detail_projects=label_detail,
        timezone=timezone,
        schedule_timezone=schedule_timezone,
        cost_measure=cost_measure,
        lag_days=int(schedule.get("lag_days", 2)),
        month_report_day=int(schedule.get("month_report_day", 2)),
        week_report_days=week_days,
        partition_filter=bool(query.get("partition_filter", True)),
        partition_buffer_days=int(query.get("partition_buffer_days", 3)),
        unlabelled_resource_limit=int(query.get("unlabelled_resource_limit", 500)),
        mandatory_labels=[normalize_token(k) for k in _as_list(report.get("mandatory_labels") or ["portfolio", "app_owner", "team", "env"])],
        genai_services=[s.strip().lower() for s in _as_list(genai.get("services") or ["Vertex AI"])],
        token_units=[s.strip().lower() for s in _as_list(genai.get("token_units") or ["count", "token", "tokens", "requests"])],
        thresholds=thresholds,
        management_footnote=str(report.get("management_footnote") or ""),
        email=email,
        history=history,
        output_dir=str(output.get("local_dir") or "output"),
        output_gcs_uri=str(output.get("gcs_uri") or ""),
        key_aliases=key_aliases,
        ignored_prefixes=[normalize_token(p) + "_" if not normalize_token(p).endswith("_") else normalize_token(p) for p in _as_list(labels.get("ignored_prefixes"))],
        ignored_keys=[normalize_token(k) for k in _as_list(labels.get("ignored_keys"))],
        env_aliases=env_aliases,
        env_values=sorted(set(env_aliases.values())),
        portfolio_display=portfolio_display,
        portfolio_aliases=portfolio_aliases,
        project_owners=project_owners,
        project_display=project_display,
        central_rules=central_rules,
        reassign_rules=reassign_rules,
        line_item_rules=line_item_rules,
        source=source,
        fingerprint=digest.hexdigest()[:12],
        unassigned_projects=unassigned_projects,
        changes=changes,
        split_rules=split_rules,
        default_owner=default_owner,
        gsu=gsu,
        gsu_orders=gsu_orders,
        gsu_orders_loaded="gsu_orders.yaml" in optional_present,
    )
