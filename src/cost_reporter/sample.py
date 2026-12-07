from __future__ import annotations

import hashlib
import json
import random
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone

import numpy as np
import pandas as pd

from .config import AppConfig

MAIN = "il-gcp-prj-aiagentspace-ss"

FLASH_IN = ("Vertex AI", "Gemini 3.5 Flash Regional Text Input - Predictions", "requests", 0.000025)
FLASH_OUT = ("Vertex AI", "Gemini 3.5 Flash Regional Text Output - Predictions", "requests", 0.0002)
FLASH_CACHED = ("Vertex AI", "Gemini 3.5 Flash Regional Text Input Caching", "requests", 0.0000025)
PRO_IN = ("Vertex AI", "Gemini 3.5 Pro Text Input - Predictions", "requests", 0.0001)
PRO_OUT = ("Vertex AI", "Gemini 3.5 Pro Text Output - Predictions", "requests", 0.0008)
LITE_IN_SKU = "Gemini 3.5 Flash Lite Regional Text Input - Predictions"
LITE_OUT_SKU = "Gemini 3.5 Flash Lite Regional Text Output - Predictions"
GSU_SKU = "Provisioned Throughput 3 month Non Global"
PAYG_INPUT_PRICE = 0.000157
PAYG_OUTPUT_PRICE = 0.000943
SAMPLE_GSUS = 6
SAMPLE_TPS_PER_GSU = 675.0

SACHIN = {"portfolio": "sachin_thakkar", "app_owner": "amit_shah", "team": "genai_platform", "env": "prod", "app_name": "claims_assist"}
SACHIN_UAT = {"portfolio": "Sachin Thakkar", "application_owner": "amit_shah", "team": "genai_platform", "environment": "uat", "application_name": "claims_assist"}
RATAN = {"portfolio": "ratan_saxena", "app_owner": "neha_k", "team": "motor_ai", "env": "prod", "app": "motor_inspect"}
RATAN_TITLE = {"portfolio": "Ratan Saxena", "application_owner": "vikram_r", "team": "health_ai", "env": "PROD"}
YATISH = {"portfolio": "yatish_bhatia", "app_owner": "rohit_m", "team": "underwriting_ai", "env": "prod", "data_type": "pii"}
YATISH_VARIANT = {"portfolio": "YatishBhatia", "app_owner": "rohit_m", "team": "underwriting_ai", "env": "uat", "data_type": "non_pii"}
SACHIN_NEW_TEAM = {"portfolio": "sachin_thakkar", "app_owner": "amit_shah", "team": "claims_genai_v2", "env": "prod"}
YATISH_WEEKEND = {"portfolio": "yatish_bhatia", "app_owner": "rohit_m", "team": "underwriting_ai", "env": "prod", "data_type": "batch"}
IMRAN = {"portfolio": "imran_kazi", "app_owner": "imran_kazi", "team": "fraud_ai", "env": "dev"}
TYPO = {"portfolio": "ratan_saxsena", "team": "motor_ai", "env": "prod", "app_owner": "neha_k"}
SIVA = {"portfolio": "siva_subramaniam", "team": "geo_ai", "env": "uat", "app_owner": "siva_s"}
NO_PORTFOLIO = {"team": "faq_bot_team", "app_name": "faq_bot", "env": "prod"}
CONFLICT = {"portfolio": "sachin_thakkar", "env": "prod", "environment": "uat", "team": "genai_platform", "app_owner": "amit_shah"}
KEY_TYPO = {"portfolio": "ratan_saxena", "enviroment": "prod", "team": "motor_ai", "app_owner": "neha_k"}
SACHIN_INFRA = {"portfolio": "sachin_thakkar", "app_owner": "amit_shah", "team": "genai_platform", "env": "prod", "goog-managed-by": "cloudrun"}
RATAN_INFRA = {"portfolio": "ratan_saxena", "app_owner": "neha_k", "team": "motor_ai", "env": "prod"}
BIU_PROD = {"app_name": "biu", "env": "prod", "team": "biu_core", "cost_centre": "cc_4410"}
BIU_UAT = {"app_name": "biu", "env": "uat", "team": "biu_core"}

TOKEN_STREAMS = [
    (SACHIN, FLASH_IN, 1.0e9),
    (SACHIN, FLASH_OUT, 8.0e7),
    (SACHIN, FLASH_CACHED, 6.0e8),
    (SACHIN_UAT, FLASH_IN, 9.0e7),
    (SACHIN_UAT, FLASH_OUT, 6.0e6),
    (RATAN, FLASH_IN, 4.0e8),
    (RATAN, FLASH_OUT, 3.0e7),
    (RATAN_TITLE, PRO_IN, 1.0e7),
    (RATAN_TITLE, PRO_OUT, 1.0e6),
    (YATISH, FLASH_IN, 7.0e8),
    (YATISH, FLASH_OUT, 2.0e7),
    (YATISH_VARIANT, FLASH_IN, 2.0e7),
    (TYPO, FLASH_IN, 4.0e6),
    (SIVA, FLASH_IN, 6.0e5),
    (NO_PORTFOLIO, FLASH_IN, 5.0e7),
    (CONFLICT, FLASH_IN, 2.0e6),
    (KEY_TYPO, FLASH_IN, 3.0e6),
    ({}, FLASH_IN, 1.5e8),
    ({}, FLASH_OUT, 1.2e7),
]

FIXED_STREAMS = [
    (MAIN, SACHIN_INFRA, "Cloud Run", "CPU Allocation Time (tier 2)", "seconds", 2000.0),
    (MAIN, SACHIN_INFRA, "Cloud Firestore", "Cloud Firestore Read Ops", "requests", 4500.0),
    (MAIN, SACHIN_INFRA, "Cloud Storage", "Standard Storage Mumbai", "byte-seconds", 1100.0),
    (MAIN, SACHIN_INFRA, "Compute Engine", "N2 Instance Core running in Mumbai", "seconds", 380.0),
    (MAIN, SACHIN_INFRA, "Networking", "Network Inter Zone Data Transfer Out", "bytes", 300.0),
    (MAIN, RATAN_INFRA, "Artifact Registry", "Artifact Registry Storage", "byte-seconds", 360.0),
    (MAIN, RATAN_INFRA, "Cloud Run", "CPU Allocation Time (tier 2)", "seconds", 330.0),
    (MAIN, {}, "Vertex AI", GSU_SKU, "seconds", 52000.0),
    (MAIN, {}, "Vertex AI", "Gemini 3.5 Flash Text Input Caching Storage", "seconds", 450.0),
    (MAIN, {}, "Vertex AI Search", "Gemini Enterprise Standard Edition Subscription", "count", 23600.0),
    (MAIN, {}, "Vertex AI", "Vector Search Index Serving n2-standard-16 in asia-south1", "seconds", 5900.0),
    (MAIN, {}, "BigQuery", "Analysis (asia-south1)", "bytes", 40.0),
    (MAIN, {}, "Cloud Run", "CPU Allocation Time (tier 2)", "seconds", 150.0),
    (MAIN, {}, "Backup and DR Service", "BackupDR Management - in GCP", "byte-seconds", 16.0),
    (MAIN, {}, "Cloud Logging", "Log Storage cost", "bytes", 110.0),
    (MAIN, {}, "Cloud Pub/Sub", "Message Delivery Basic", "bytes", 2.0),
    (MAIN, {}, "Networking", "Network Internet Data Transfer Out", "bytes", 600.0),
    (MAIN, {}, "Secret Manager", "Secret version replica storage", "count", 5.0),
    (MAIN, {}, "Cloud Firestore", "Cloud Firestore Storage", "byte-seconds", 80.0),
    (MAIN, {}, "Compute Engine", "E2 Instance Core running in Mumbai", "seconds", 20.0),
    ("il-gcp-prj-transit-hub-net", {}, "Networking", "Cloud VPN Tunnel", "seconds", 1500.0),
    ("il-gcp-prj-transit-hub-net", {}, "Compute Engine", "Network Load Balancing: Forwarding Rule", "seconds", 400.0),
    ("il-gcp-prj-icicilombard-uat", {}, "Compute Engine", "E2 Instance Core running in Mumbai", "seconds", 60.0),
    ("il-gcp-prj-biu-prod", BIU_PROD, "BigQuery", "Analysis (asia-south1)", "bytes", 1800.0),
    ("il-gcp-prj-biu-prod", BIU_PROD, "Cloud Run", "CPU Allocation Time (tier 2)", "seconds", 800.0),
    ("il-gcp-prj-biu-prod", {}, "Cloud Storage", "Standard Storage Mumbai", "byte-seconds", 50.0),
    ("il-gcp-prj-biu-uat", BIU_UAT, "BigQuery", "Analysis (asia-south1)", "bytes", 400.0),
    ("il-gcp-prj-logmon-prod", {}, "Cloud Logging", "Log Storage cost", "bytes", 280.0),
    ("", {}, "Support", "Enhanced Support", "count", 5200.0),
]


def _sku_id(description: str) -> str:
    digest = hashlib.md5(description.encode("utf-8")).hexdigest().upper()
    return f"{digest[0:4]}-{digest[4:8]}-{digest[8:12]}"


def _labels(labels: dict) -> str:
    return json.dumps([{"key": k, "value": v} for k, v in sorted(labels.items())], separators=(",", ":"))


def generate_sample_raw(start: date, end: date, seed: int = 7, gsu_days=None) -> pd.DataFrame:
    rng = random.Random(seed)
    rows = []
    origin = date(2026, 10, 1)
    day = start
    while day <= end:
        index = (day - origin).days
        growth = 1.0 + 0.004 * index
        weekend = 0.85 if day.weekday() >= 5 else 1.0
        export_time = datetime(day.year, day.month, day.day, tzinfo=timezone.utc) + timedelta(hours=30)

        def add(project, labels, service, sku, unit, usage, cost, cost_type="regular", credits=0.0, eff_factor=1.0, list_factor=1.0):
            rows.append(
                {
                    "usage_date": day,
                    "project_id": project,
                    "project_name": project,
                    "service": service,
                    "sku_id": _sku_id(sku),
                    "sku": sku,
                    "cost_type": cost_type,
                    "labels_json": _labels(labels),
                    "usage_unit": unit,
                    "pricing_unit": "count" if unit == "requests" else ("month" if sku == GSU_SKU else ("hour" if "Storage" in sku and unit == "seconds" else "")),
                    "usage_amount": usage,
                    "cost": cost,
                    "cost_eff_default": cost * eff_factor,
                    "cost_at_list": cost * list_factor,
                    "credits": credits,
                    "row_count": 24,
                    "max_export_time": export_time,
                }
            )

        for labels, (service, sku, unit, price), tokens in TOKEN_STREAMS:
            volume = tokens * growth * weekend * rng.uniform(0.9, 1.1)
            add(MAIN, labels, service, sku, unit, volume, volume * price)
        if day >= date(2026, 11, 10):
            volume = 3.0e7 * rng.uniform(0.8, 1.2)
            add(MAIN, IMRAN, FLASH_IN[0], FLASH_IN[1], FLASH_IN[2], volume, volume * FLASH_IN[3])
        if day >= date(2026, 11, 20):
            volume = 2.0e7 * rng.uniform(0.8, 1.2)
            add(MAIN, SACHIN_NEW_TEAM, FLASH_IN[0], FLASH_IN[1], FLASH_IN[2], volume, volume * FLASH_IN[3])
        if day.weekday() >= 5:
            volume = 1.0e7 * rng.uniform(0.8, 1.2)
            add(MAIN, YATISH_WEEKEND, FLASH_IN[0], FLASH_IN[1], FLASH_IN[2], volume, volume * FLASH_IN[3])

        for project, labels, service, sku, unit, base in FIXED_STREAMS:
            factor = 1.0 if service in ("Vertex AI Search", "Support") or "Provisioned Throughput" in sku else growth * rng.uniform(0.92, 1.08)
            cost = base * factor
            credits = -0.012 * cost if service == "Cloud Firestore" else 0.0
            list_factor = 1.22 if service == "Vertex AI Search" else 1.0
            eff_factor = 1.18 if sku.startswith("N2 Instance Core") else 1.0
            usage = SAMPLE_GSUS * 86400.0 if sku == GSU_SKU else cost * 10.0
            if sku == GSU_SKU and gsu_days is not None:
                billed = float(gsu_days(day))
                cost = base * billed / SAMPLE_GSUS
                usage = billed * 86400.0
            add(project, labels, service, sku, unit, usage, cost, credits=credits, eff_factor=eff_factor, list_factor=list_factor)

        add("", {}, "Invoice", "Tax", "", 0.0, 9500.0, cost_type="tax")
        if day.day == 15:
            add(MAIN, {}, "Vertex AI", FLASH_IN[1], "count", 0.0, -120.0, cost_type="adjustment")
        day += timedelta(days=1)
    return pd.DataFrame(rows)


SPILLOVER_TEAMS = [(SACHIN, 0.6), (YATISH, 0.4)]
SHARED_TEAMS = [(RATAN_TITLE, 0.7), (NO_PORTFOLIO, 0.3)]
OUTSIDE_TEAM = SIVA


def _eligible_demand(local_hour: int) -> float:
    if 9 <= local_hour <= 21:
        return 330_000.0
    if 7 <= local_hour < 9 or local_hour >= 22:
        return 150_000.0
    return 30_000.0


def _shared_demand(local_hour: int) -> float:
    return 60_000.0 if 9 <= local_hour <= 21 else 15_000.0


@dataclass
class SampleGsu:
    model: str = "gemini-3.5-flash"
    location: str = "asia-south1"
    gsus: float = SAMPLE_GSUS
    start: datetime | None = None
    end: datetime | None = None
    tps_per_gsu: float = SAMPLE_TPS_PER_GSU
    changes: list = field(default_factory=list)
    input_sku: str = FLASH_IN[1]
    output_sku: str = FLASH_OUT[1]
    input_price: float = PAYG_INPUT_PRICE
    output_price: float = PAYG_OUTPUT_PRICE

    def active(self, index: pd.DatetimeIndex) -> np.ndarray:
        mask = np.ones(len(index), dtype=bool)
        if self.start is not None:
            mask &= np.asarray(index >= pd.Timestamp(self.start))
        if self.end is not None:
            mask &= np.asarray(index < pd.Timestamp(self.end))
        return mask

    def count(self, index: pd.DatetimeIndex) -> np.ndarray:
        values = np.full(len(index), float(self.gsus))
        for moment, gsus in sorted(self.changes):
            values[np.asarray(index >= pd.Timestamp(moment))] = float(gsus)
        return values


LITE = dict(model="gemini-3.5-flash-lite", input_sku=LITE_IN_SKU, output_sku=LITE_OUT_SKU, input_price=PAYG_INPUT_PRICE * 0.5, output_price=PAYG_OUTPUT_PRICE * 0.5)


class SampleMonitoringSource:
    def __init__(self, config: AppConfig, gsus: list[SampleGsu] | None = None):
        self.config = config
        self.gsus = gsus or [SampleGsu()]

    def _base(self, index: pd.DatetimeIndex) -> tuple[np.ndarray, np.ndarray]:
        local = index.tz_convert(self.config.timezone)
        position = (index.asi8 // 60_000_000_000) % 1000
        wobble = 1.0 + 0.1 * np.sin(position / 37.0)
        demand = np.array([_eligible_demand(h) for h in local.hour]) * wobble
        shared = np.array([_shared_demand(h) for h in local.hour]) * wobble
        return demand, shared

    def minutes(self, start: datetime, end: datetime) -> pd.DataFrame:
        index = pd.date_range(pd.Timestamp(start), pd.Timestamp(end), freq="min", inclusive="left")
        demand, shared = self._base(index)
        taken = np.zeros(len(index), dtype=bool)
        frames = []
        for spec in self.gsus:
            active = spec.active(index)
            mine = active & ~taken
            taken |= mine
            count = spec.count(index)
            capacity = np.where(active, count, 0.0) * spec.tps_per_gsu * 60.0
            own_demand = np.where(mine, demand, 0.0)
            dedicated = np.minimum(own_demand, capacity)
            frames.append(
                pd.DataFrame(
                    {
                        "minute": index,
                        "model": spec.model,
                        "location": spec.location,
                        "dedicated": dedicated,
                        "spillover": own_demand - dedicated,
                        "shared": np.where(mine, shared, 0.0),
                        "gsu_limit": np.where(active, count, 0.0),
                        "tps_per_gsu": spec.tps_per_gsu,
                    }
                )
            )
        return pd.concat(frames, ignore_index=True)

    def fetch(self, start: datetime, end: datetime):
        from .gsu import GsuMonitoring

        minutes = self.minutes(start, end)
        minutes["hour"] = minutes["minute"].dt.floor("h")
        active = minutes[minutes["gsu_limit"] > 0]
        limits = active.groupby(["hour", "model", "location"], as_index=False).agg(gsu_limit=("gsu_limit", "max"), tps=("tps_per_gsu", "max"))
        limits["token_limit"] = limits["gsu_limit"] * limits["tps"]
        limits = limits[["hour", "model", "location", "token_limit", "gsu_limit"]]
        hourly = minutes.groupby(["hour", "model", "location"])[["dedicated", "spillover", "shared"]].sum()
        records = []
        for (hour, model, location), row in hourly.iterrows():
            for request_type in ("dedicated", "spillover", "shared"):
                if row[request_type] <= 0:
                    continue
                base = {"hour": hour, "model": model, "location": location, "request_type": request_type}
                records.append({**base, "type": "input", "tokens": row[request_type] * 0.4})
                records.append({**base, "type": "output", "tokens": row[request_type] * 0.1})
        pairs = [(spec.model, spec.location) for spec in self.gsus]
        return GsuMonitoring(
            minutes=minutes[["minute", "model", "location", "dedicated", "spillover", "shared"]],
            limits=limits,
            tokens=pd.DataFrame(records, columns=["hour", "model", "location", "request_type", "type", "tokens"]),
            characters=None,
            pairs=pairs,
        )


class SampleRunner:
    def __init__(self, config: AppConfig, start: date, end: date, seed: int = 7, gsus: list[SampleGsu] | None = None):
        self.config = config
        self.client = None
        self.monitoring = SampleMonitoringSource(config, gsus)
        self.raw = generate_sample_raw(start, end, seed, self._gsu_days if gsus else None)

    def _gsu_days(self, day: date) -> float:
        from .gsu import hour_window

        first, last = hour_window(self.config.timezone, day, day)
        minutes = self.monitoring.minutes(first, last)
        return float(minutes.groupby("minute")["gsu_limit"].sum().sum()) / 1440.0

    def _hourly_model_usage(self, params: dict) -> pd.DataFrame:
        from .gsu import hour_window

        start, end = hour_window(self.config.timezone, params["start_date"], params["end_date"])
        minutes = self.monitoring.minutes(start, end)
        hourly = minutes.assign(hour=minutes["minute"].dt.floor("h")).groupby(["hour", "model"])[["spillover", "shared"]].sum()
        specs = {spec.model: spec for spec in self.monitoring.gsus}
        rows = []

        def add(hour, labels, units, spec, region="asia-south1"):
            if units <= 0:
                return
            for sku, tokens, price in ((spec.input_sku, units * 0.4, spec.input_price), (spec.output_sku, units * 0.1, spec.output_price)):
                cost = tokens * price
                rows.append(
                    {
                        "usage_hour": hour,
                        "region": region,
                        "sku_id": _sku_id(sku),
                        "sku": sku,
                        "usage_unit": "requests",
                        "pricing_unit": "count",
                        "labels_json": _labels(labels),
                        "usage_amount": tokens,
                        "cost": cost,
                        "cost_eff_default": cost,
                        "cost_at_list": cost,
                    }
                )

        flash = specs.get("gemini-3.5-flash") or SampleGsu()
        for (hour, model), row in hourly.iterrows():
            spec = specs[model]
            for labels, share in SPILLOVER_TEAMS:
                add(hour, labels, row["spillover"] * share, spec)
            for labels, share in SHARED_TEAMS:
                add(hour, labels, row["shared"] * share, spec)
        for hour in sorted(hourly.index.get_level_values(0).unique()):
            local_hour = hour.tz_convert(self.config.timezone).hour
            if 9 <= local_hour <= 21:
                add(hour, OUTSIDE_TEAM, 400_000.0, flash, region="asia-southeast1")
            if "gemini-3.5-flash-lite" not in specs:
                rows.append(
                    {
                        "usage_hour": hour,
                        "region": "asia-south1",
                        "sku_id": _sku_id(LITE_IN_SKU),
                        "sku": LITE_IN_SKU,
                        "usage_unit": "requests",
                        "pricing_unit": "count",
                        "labels_json": _labels(SACHIN),
                        "usage_amount": 1000.0,
                        "cost": 0.01,
                        "cost_eff_default": 0.01,
                        "cost_at_list": 0.01,
                    }
                )
        return pd.DataFrame(rows)

    def _window(self, params: dict) -> pd.DataFrame:
        start = pd.Timestamp(params["start_date"])
        end = pd.Timestamp(params["end_date"])
        dates = pd.to_datetime(self.raw["usage_date"])
        return self.raw[(dates >= start) & (dates <= end)]

    def query_df(self, name: str, sql: str, params: dict | None = None) -> pd.DataFrame:
        params = params or {}
        if name == "extract_costs":
            return self._window(params).copy()
        if name == "unlabelled_resources":
            frame = self._window(params)
            frame = frame[(frame["project_id"] == self.config.main_project) & (frame["cost_type"] == "regular")]
            frame = frame[~frame["labels_json"].str.contains('"key":"portfolio"')]
            grouped = frame.groupby(["service", "sku_id", "sku", "labels_json"], as_index=False)[["cost", "cost_eff_default", "cost_at_list"]].sum()
            grouped.insert(0, "resource_name", [f"projects/{self.config.main_project}/resources/{i:03d}" for i in range(len(grouped))])
            grouped.insert(1, "resource_global_name", "")
            return grouped
        if name == "pacific_daily":
            frame = self._window(params)
            grouped = frame.groupby(["usage_date", "cost_type"], as_index=False)[["cost", "cost_eff_default", "cost_at_list", "credits"]].sum()
            for column in ("cost", "cost_eff_default", "cost_at_list", "credits"):
                grouped[column] = grouped[column] * 0.997
            return grouped
        if name == "export_fields":
            from .export_fields import KNOWN_TOP_LEVEL

            paths = sorted(KNOWN_TOP_LEVEL | {"service.id", "service.description", "sku.id", "sku.description", "labels.key", "labels.value", "usage.amount", "usage.unit"})
            return pd.DataFrame({"field_path": paths, "data_type": "STRING"})
        if name == "hourly_model_usage":
            return self._hourly_model_usage(params)
        if name == "completeness":
            from .pipeline import expected_hours

            hours, _, day_end = expected_hours(params["start_date"], self.config.timezone)
            stamp = day_end + timedelta(hours=12)
            return pd.DataFrame([{"hours_present": hours, "max_export_time": stamp, "cost_eff_default": 0.0}])
        raise RuntimeError(f"Sample runner does not support query {name}")
