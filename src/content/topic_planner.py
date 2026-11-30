"""Topic generation."""
from __future__ import annotations

import re
from difflib import SequenceMatcher

from src.config import AccountConfig
from src.content.prompts import topics_prompt
from src.content.schemas import Topic, TopicList
from src.llm.deepseek_client import DeepSeekClient
from src.logging_setup import setup_logging

log = setup_logging("src.content.topic_planner")

# How many recent titles are sent to the LLM (and checked locally) to avoid repeats.
HISTORY_TITLES = 40
# Normalized titles at or above this difflib ratio count as duplicates.
SIMILARITY_THRESHOLD = 0.85

_NON_WORD_RE = re.compile(r"[\W_]+")


def normalize_title(title: str) -> str:
    """Lowercase and drop whitespace, punctuation and emoji (keeps CJK, letters, digits)."""
    return _NON_WORD_RE.sub("", (title or "").lower())


def _is_duplicate(norm: str, seen: list[str], threshold: float) -> bool:
    return any(norm == s or SequenceMatcher(None, norm, s).ratio() >= threshold for s in seen)


def filter_duplicates(topics: list[Topic], existing_titles: list[str] | None,
                      threshold: float = SIMILARITY_THRESHOLD) -> tuple[list[Topic], int]:
    """Drop topics whose title repeats history or an earlier topic in the batch. Returns (kept, dropped)."""
    seen = [s for s in (normalize_title(t) for t in existing_titles or []) if s]
    kept: list[Topic] = []
    for t in topics:
        norm = normalize_title(t.title)
        if not norm or _is_duplicate(norm, seen, threshold):
            continue
        seen.append(norm)
        kept.append(t)
    return kept, len(topics) - len(kept)


def clean_news_refs(topics: list[Topic], allowed_ids: set[int]) -> int:
    """Keep only news_refs that were in the provided list (deduped, in order). Returns how many were dropped."""
    dropped = 0
    for t in topics:
        refs: list[int] = []
        for r in t.news_refs:
            if r in allowed_ids and r not in refs:
                refs.append(r)
            else:
                dropped += 1
        t.news_refs = refs
    return dropped


def propose_topics(client: DeepSeekClient, account: AccountConfig, theme: str | None, n: int = 8,
                   existing_titles: list[str] | None = None,
                   news_items: list[dict] | None = None) -> list[Topic]:
    system, user = topics_prompt(account, theme, n, existing_titles, news_items)
    max_tokens = 3072 if news_items else 2048
    result = client.chat_json(system, user, schema=TopicList, kind="topics", temperature=1.0, max_tokens=max_tokens)
    kept, dropped = filter_duplicates(list(result.topics), existing_titles)
    kept = kept[:n]
    bad_refs = clean_news_refs(kept, {int(i["id"]) for i in news_items or []})
    log.info("topics proposed=%d duplicates_filtered=%d kept=%d history=%d news=%d news_based=%d "
             "invalid_refs_dropped=%d", len(result.topics), dropped, len(kept), len(existing_titles or []),
             len(news_items or []), sum(1 for t in kept if t.news_refs), bad_refs)
    return kept
