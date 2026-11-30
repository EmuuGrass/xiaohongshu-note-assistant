"""Pick recent cached news items for the topics prompt."""
from __future__ import annotations

from datetime import datetime, timedelta

from src.content.topic_planner import normalize_title
from src.logging_setup import setup_logging
from src.news.sources import load_sources
from src.storage import database

log = setup_logging("src.news.selection")

DEFAULT_DAYS = 3
FALLBACK_DAYS = 7
MIN_ITEMS = 8          # fewer than this within `days` -> widen the window to FALLBACK_DAYS
MAX_PROMPT_ITEMS = 20


def _round_robin(groups: list[list[dict]]) -> list[dict]:
    out: list[dict] = []
    groups = [list(g) for g in groups if g]
    while groups:
        for g in groups:
            out.append(g.pop(0))
        groups = [g for g in groups if g]
    return out


def recent_items(categories: list[str] | None = None, days: int = DEFAULT_DAYS) -> list[dict]:
    """Cached items of enabled sources published within `days`, newest first, deduped by normalized title."""
    sources = {s.id: s for s in load_sources(enabled_only=True, categories=categories)}
    if not sources:
        return []
    since = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")
    rows = database.news_items_since(list(sources), since)
    out: list[dict] = []
    seen: set[str] = set()
    for r in rows:
        norm = normalize_title(r["title"])
        if not norm or norm in seen:
            continue
        seen.add(norm)
        out.append({**r, "source": sources[r["source_id"]].name})
    return out


def items_by_ids(ids: list[int]) -> list[dict]:
    """Cached items by id with the source display name (falls back to the source id)."""
    if not ids:
        return []
    try:
        names = {s.id: s.name for s in load_sources()}
    except Exception as e:  # noqa: BLE001  a broken news_sources.yaml must not break news-based topics
        log.warning("news sources config unreadable, using source ids as names: %s: %s", type(e).__name__, e)
        names = {}
    return [{**r, "source": names.get(r["source_id"], r["source_id"])} for r in database.get_news_items(ids)]


def select_for_prompt(categories: list[str] | None = None, days: int = DEFAULT_DAYS,
                      limit: int = MAX_PROMPT_ITEMS) -> list[dict]:
    """Up to `limit` items balanced across categories, then sources, returned newest first."""
    items = recent_items(categories, days)
    if len(items) < MIN_ITEMS and days < FALLBACK_DAYS:
        items = recent_items(categories, FALLBACK_DAYS)
    by_cat: dict[str, dict[str, list[dict]]] = {}
    for it in items:   # already newest first
        by_cat.setdefault(it["category"], {}).setdefault(it["source_id"], []).append(it)
    per_cat = [_round_robin(list(srcs.values())) for srcs in by_cat.values()]
    picked = _round_robin(per_cat)[:limit]
    return sorted(picked, key=lambda i: i["published_at"], reverse=True)
