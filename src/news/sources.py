"""Load config/news_sources.yaml."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

import yaml

from src.config import ROOT
from src.news.models import CATEGORY_LABELS, NewsSource

NEWS_SOURCES_PATH = ROOT / "config" / "news_sources.yaml"


@dataclass
class NewsSettings:
    cache_ttl_minutes: int = 120
    timeout_seconds: int = 10
    max_items_per_source: int = 30


def sources_path() -> Path:
    # XHS_NEWS_SOURCES lets verify scripts point at a fixture config.
    env = os.environ.get("XHS_NEWS_SOURCES", "").strip()
    return Path(env) if env else NEWS_SOURCES_PATH


def _load() -> dict:
    with open(sources_path(), encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def load_settings() -> NewsSettings:
    raw = _load().get("settings") or {}
    known = {k: int(v) for k, v in raw.items() if k in NewsSettings.__dataclass_fields__}
    return NewsSettings(**known)


def load_sources(enabled_only: bool = False, categories: list[str] | None = None) -> list[NewsSource]:
    out: list[NewsSource] = []
    for raw in _load().get("sources") or []:
        src = NewsSource(
            id=str(raw["id"]), name=str(raw["name"]), category=str(raw["category"]), url=str(raw["url"]),
            type=str(raw["type"]), enabled=bool(raw.get("enabled", True)), note=str(raw.get("note") or ""),
            ttl_minutes=raw.get("ttl_minutes"), json=raw.get("json") or {},
            html_parser=str(raw.get("html_parser") or ""),
        )
        if src.category not in CATEGORY_LABELS:
            raise ValueError(f"news source {src.id}: unknown category {src.category!r}")
        if enabled_only and not src.enabled:
            continue
        if categories is not None and src.category not in categories:
            continue
        out.append(src)
    return out
