from __future__ import annotations

import hashlib
import json
import random
from datetime import date, datetime, timedelta, timezone

import pandas as pd

from .config import AppConfig

MAIN = "il-gcp-prj-aiagentspace-ss"

FLASH_IN = ("Vertex AI", "Gemini 3.5 Flash Regional Text Input - Predictions", "count", 0.000025)
FLASH_OUT = ("Vertex AI", "Gemini 3.5 Flash Regional Text Output - Predictions", "count", 0.0002)
FLASH_CACHED = ("Vertex AI", "Gemini 3.5 Flash Regional Cached Text Input - Predictions", "count", 0.0000025)
PRO_IN = ("Vertex AI", "Gemini 3.5 Pro Text Input - Predictions", "count", 0.0001)
PRO_OUT = ("Vertex AI", "Gemini 3.5 Pro Text Output - Predictions", "count", 0.0008)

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
    (MAIN, {}, "Vertex AI", "Gemini 3.5 Flash Provisioned Throughput GSU 1 Month Commitment", "unit-hours", 26000.0),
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


def generate_sample_raw(start: date, end: date, seed: int = 7) -> pd.DataFrame:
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
            add(project, labels, service, sku, unit, cost * 10.0, cost, credits=credits, eff_factor=eff_factor, list_factor=list_factor)

        add("", {}, "Invoice", "Tax", "", 0.0, 9500.0, cost_type="tax")
        if day.day == 15:
            add(MAIN, {}, "Vertex AI", FLASH_IN[1], "count", 0.0, -120.0, cost_type="adjustment")
        day += timedelta(days=1)
    return pd.DataFrame(rows)


class SampleRunner:
    def __init__(self, config: AppConfig, start: date, end: date, seed: int = 7):
        self.config = config
        self.raw = generate_sample_raw(start, end, seed)
        self.client = None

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
        if name == "completeness":
            day = params["start_date"]
            stamp = datetime(day.year, day.month, day.day, tzinfo=timezone.utc) + timedelta(hours=30)
            return pd.DataFrame([{"hours_present": 24, "max_export_time": stamp, "cost_eff_default": 0.0}])
        raise RuntimeError(f"Sample runner does not support query {name}")
