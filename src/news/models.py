"""Data classes for news sources, fetched items and per-source fetch status."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime

CATEGORY_LABELS = {"ai": "AI", "invest": "投资"}


@dataclass
class NewsSource:
    id: str
    name: str
    category: str                 # ai | invest
    url: str
    type: str                     # rss | json | html
    enabled: bool = True
    note: str = ""
    ttl_minutes: int | None = None
    # json: {list, title, time, summary, link, require: {key: value}, exclude_true: [key]}
    json: dict = field(default_factory=dict)
    # html: name of a parser in fetcher.HTML_PARSERS
    html_parser: str = ""


@dataclass
class NewsItem:
    source_id: str
    category: str
    title: str
    url: str
    summary: str = ""
    published_at: datetime | None = None   # naive local time


@dataclass
class FetchStatus:
    source_id: str
    name: str
    category: str
    status: str                   # ok | failed | cached
    count: int = 0
    latency_ms: int | None = None
    error: str = ""
    fetched_at: str = ""          # ISO local time of the last real request

    def to_dict(self) -> dict:
        return asdict(self)
