from __future__ import annotations

import difflib
import json
from dataclasses import dataclass, field

import pandas as pd

from .config import AppConfig
from .text import compact, normalize_token

IGNORED = "ignored"
INDEPENDENT = "independent"

LABEL_COLUMNS = [
    "lp_portfolio",
    "lp_portfolio_raw",
    "lp_application",
    "lp_app_owner",
    "lp_team",
    "lp_env",
    "lp_env_known",
    "lp_has_any",
    "lp_conflicts",
    "lp_independent",
    "lp_all",
    "lp_raw_keys",
]


@dataclass
class LabelInfo:
    portfolio: str | None = None
    portfolio_raw: str | None = None
    application: str | None = None
    app_owner: str | None = None
    team: str | None = None
    env: str | None = None
    env_known: bool = True
    has_any: bool = False
    conflicts: list[str] = field(default_factory=list)
    independent: dict[str, str] = field(default_factory=dict)
    all_labels: dict[str, str] = field(default_factory=dict)
    raw_keys: list[list[str]] = field(default_factory=list)


def parse_labels_json(labels_json: object) -> list[tuple[str, str]]:
    if labels_json is None or labels_json == "" or (isinstance(labels_json, float) and pd.isna(labels_json)):
        return []
    if isinstance(labels_json, (list, tuple)):
        items = labels_json
    else:
        try:
            items = json.loads(str(labels_json))
        except json.JSONDecodeError:
            return []
    pairs = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        key = item.get("key")
        if key is None:
            continue
        value = item.get("value")
        pairs.append((str(key), "" if value is None else str(value)))
    return pairs


class LabelNormalizer:
    def __init__(self, config: AppConfig):
        self.config = config
        self._key_cache: dict[str, tuple[str, str]] = {}
        self.known_ids = config.known_portfolio_ids()
        self._known_compact = {compact(i): i for i in self.known_ids}
        self.variant_merges: dict[str, str] = {}

    def key_info(self, raw_key: str) -> tuple[str, str]:
        cached = self._key_cache.get(raw_key)
        if cached is not None:
            return cached
        token = normalize_token(raw_key)
        if not token or token in self.config.ignored_keys or any(token.startswith(p) for p in self.config.ignored_prefixes):
            result = (IGNORED, token)
        elif token in self.config.key_aliases:
            result = (self.config.key_aliases[token], token)
        else:
            result = (INDEPENDENT, token)
        self._key_cache[raw_key] = result
        return result

    def portfolio_id(self, raw_value: str) -> str | None:
        token = normalize_token(raw_value)
        if not token:
            return None
        token = self.config.portfolio_aliases.get(token, token)
        if token not in self.known_ids:
            token = self._known_compact.get(compact(token), token)
        return token

    def env_value(self, raw_value: str) -> tuple[str | None, bool]:
        token = normalize_token(raw_value)
        if not token:
            return None, True
        if token in self.config.env_aliases:
            return self.config.env_aliases[token], True
        return token, False

    def parse(self, labels_json: object) -> LabelInfo:
        info = LabelInfo()
        hierarchy: dict[str, list[tuple[str, str]]] = {}
        for raw_key, raw_value in parse_labels_json(labels_json):
            category, token = self.key_info(raw_key)
            info.raw_keys.append([raw_key, token, category])
            if category == IGNORED:
                continue
            info.has_any = True
            value = raw_value.strip()
            if category == INDEPENDENT:
                normalized_value = value.lower()
                if token in info.independent and info.independent[token] != normalized_value:
                    info.conflicts.append(f"{token}: {info.independent[token]} / {normalized_value}")
                    continue
                info.independent[token] = normalized_value
                continue
            hierarchy.setdefault(category, []).append((token, value))

        for canonical, items in hierarchy.items():
            non_empty = [(token, value) for token, value in items if value]
            if not non_empty:
                continue
            preferred = [value for token, value in non_empty if token == canonical] or [value for _, value in non_empty]
            chosen = preferred[0]
            normalized = {self._normalize_value(canonical, value) for _, value in non_empty}
            if len(normalized) > 1:
                info.conflicts.append(f"{canonical}: " + " / ".join(sorted(v for v in normalized if v)))
            if canonical == "portfolio":
                info.portfolio_raw = chosen
                info.portfolio = self.portfolio_id(chosen)
            elif canonical == "env":
                info.env, info.env_known = self.env_value(chosen)
            elif canonical == "application":
                info.application = normalize_token(chosen) or None
            elif canonical == "app_owner":
                info.app_owner = normalize_token(chosen) or None
            elif canonical == "team":
                info.team = normalize_token(chosen) or None

        for canonical in ("portfolio", "application", "app_owner", "team", "env"):
            value = getattr(info, canonical)
            if value:
                info.all_labels[canonical] = value
        for token, value in info.independent.items():
            info.all_labels[token] = value
        return info

    def _normalize_value(self, canonical: str, value: str) -> str:
        if canonical == "portfolio":
            return self.portfolio_id(value) or ""
        if canonical == "env":
            return self.env_value(value)[0] or ""
        return normalize_token(value)

    def annotate(self, df: pd.DataFrame) -> pd.DataFrame:
        unique = pd.Series(df["labels_json"].unique(), dtype=object)
        parsed = [self.parse(value) for value in unique]
        table = pd.DataFrame(
            {
                "labels_json": unique,
                "lp_portfolio": [p.portfolio for p in parsed],
                "lp_portfolio_raw": [p.portfolio_raw for p in parsed],
                "lp_application": [p.application for p in parsed],
                "lp_app_owner": [p.app_owner for p in parsed],
                "lp_team": [p.team for p in parsed],
                "lp_env": [p.env for p in parsed],
                "lp_env_known": [p.env_known for p in parsed],
                "lp_has_any": [p.has_any for p in parsed],
                "lp_conflicts": ["; ".join(p.conflicts) for p in parsed],
                "lp_independent": [json.dumps(p.independent, sort_keys=True) for p in parsed],
                "lp_all": [json.dumps(p.all_labels, sort_keys=True) for p in parsed],
                "lp_raw_keys": [json.dumps(p.raw_keys) for p in parsed],
            }
        )
        out = df.drop(columns=[c for c in LABEL_COLUMNS if c in df.columns]).merge(table, on="labels_json", how="left")
        self._merge_unknown_variants(out)
        return out

    def _merge_unknown_variants(self, df: pd.DataFrame) -> None:
        portfolios = df["lp_portfolio"].dropna()
        if portfolios.empty:
            return
        amount_column = "amount" if "amount" in df.columns else None
        unknown = sorted({p for p in portfolios.unique() if p not in self.known_ids})
        groups: dict[str, list[str]] = {}
        for pid in unknown:
            groups.setdefault(compact(pid), []).append(pid)
        mapping: dict[str, str] = {}
        for variants in groups.values():
            if len(variants) < 2:
                continue
            if amount_column:
                totals = df[df["lp_portfolio"].isin(variants)].groupby("lp_portfolio")[amount_column].sum()
            else:
                totals = pd.Series(0.0, index=variants)
            chosen = sorted(variants, key=lambda v: ("_" not in v, -float(totals.get(v, 0.0)), v))[0]
            for variant in variants:
                if variant != chosen:
                    mapping[variant] = chosen
        if mapping:
            self.variant_merges.update(mapping)
            df["lp_portfolio"] = df["lp_portfolio"].replace(mapping)


def suggest_portfolio_aliases(candidates: dict[str, float], known: set[str], cutoff: float = 0.85) -> list[tuple[str, str, float]]:
    suggestions = []
    pool = sorted(set(known) | set(candidates))
    for pid, amount in sorted(candidates.items(), key=lambda item: -item[1]):
        if pid in known:
            continue
        others = [p for p in pool if p != pid and (p in known or candidates.get(p, 0.0) > amount)]
        match = difflib.get_close_matches(pid, others, n=1, cutoff=cutoff)
        if match:
            suggestions.append((pid, match[0], amount))
    return suggestions


def suggest_key_alias(token: str, key_aliases: dict[str, str], cutoff: float = 0.8) -> str | None:
    match = difflib.get_close_matches(token, list(key_aliases), n=1, cutoff=cutoff)
    return key_aliases[match[0]] if match else None
