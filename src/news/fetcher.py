"""Fetch news lists (RSS / public JSON / one official HTML list) into the news_items cache.

One plain GET per source with an honest User-Agent, a hard timeout and no retries. A source
that fails (timeout, HTTP error, format change) is recorded as failed and skipped; it never
stops the other sources. Only title, link, date and a <=200 char summary are kept.
For html/json sources the site's robots.txt is read first (decision cached per host for the
TTL); a disallowed URL fails with "robots.txt 禁止抓取". Following RFC 9309, a 4xx robots.txt
means allow-all (cached), while 5xx / timeout / connection errors skip the source this round
("robots.txt 暂时无法获取") and are not cached. RSS feeds are meant for machines and are not checked.
"""
from __future__ import annotations

import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from html import unescape
from pathlib import Path
from urllib.parse import urljoin, urlparse
from urllib.request import url2pathname
from urllib.robotparser import RobotFileParser

import feedparser
import requests

from src.logging_setup import setup_logging
from src.news.models import FetchStatus, NewsItem, NewsSource
from src.news.sources import load_settings, load_sources
from src.storage import database

log = setup_logging("src.news.fetcher")

USER_AGENT = "xhs-note-assistant/1.0 (personal use)"
MAX_BYTES = 5 * 1024 * 1024
SUMMARY_MAX = 200
TITLE_MAX = 150
STATUS_KEY = "news_status"
ROBOTS_KEY = "news_robots"
CST = timezone(timedelta(hours=8))   # zone for source timestamps that carry none

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")


class FetchError(Exception):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status   # HTTP status for HTTP errors (>= 400), else None


class RobotsUnavailable(FetchError):
    """robots.txt answered 5xx, timed out or could not be reached: skip the source this round."""


# ---------- helpers ----------

def clean_text(text: str, limit: int | None = None) -> str:
    """Strip HTML tags and entities, collapse whitespace, truncate with an ellipsis."""
    out = _WS_RE.sub(" ", unescape(_TAG_RE.sub(" ", unescape(text or "")))).strip()
    if limit and len(out) > limit:
        out = out[:limit].rstrip() + "…"
    return out


_BOILERPLATE_RE = re.compile(r"^(点击)?(查看|阅读)(原文|全文|更多)\W*$|^(read more|continue reading)\W*$", re.I)


def clean_summary(summary: str, title: str) -> str:
    """Cleaned <=200 char summary; empty when it only repeats the title or is a 'read more' stub."""
    s = clean_text(summary, SUMMARY_MAX)
    if _BOILERPLATE_RE.match(s) or s.rstrip("…") == title or title.startswith(s.rstrip("…")):
        return ""
    return s


def _local(dt: datetime, now: datetime) -> datetime:
    """Aware or naive -> naive local time, clamped to `now` (some feeds mislabel the zone)."""
    if dt.tzinfo is not None:
        dt = dt.astimezone().replace(tzinfo=None)
    return min(dt, now)


def _to_dt(value) -> datetime | None:
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)) or (isinstance(value, str) and value.strip().isdigit()):
        ts = int(value)
        if ts > 10**12:
            ts //= 1000
        return datetime.fromtimestamp(ts, tz=timezone.utc)
    if isinstance(value, str):
        v = value.strip()[:19]
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
            try:
                return datetime.strptime(v, fmt).replace(tzinfo=CST)
            except ValueError:
                pass
    return None


def _dig(obj, path: str):
    if not path:
        return obj
    for key in path.split("."):
        if not isinstance(obj, dict):
            return None
        obj = obj.get(key)
    return obj


def _truthy(v) -> bool:
    return v is True or (isinstance(v, str) and v.strip().lower() in ("true", "1"))


def _http_get(url: str, timeout: int) -> tuple[bytes, str | None]:
    """GET with a hard total deadline. file: URLs read a local file (offline fixtures)."""
    if urlparse(url).scheme == "file":
        path = Path(url2pathname(urlparse(url).path))
        if not path.exists():
            raise FetchError(f"本地文件不存在: {path.name}")
        return path.read_bytes(), None
    start = time.perf_counter()
    try:
        resp = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=timeout, stream=True)
    except requests.Timeout as e:
        raise FetchError(f"超时(>{timeout}s)") from e
    except requests.ConnectionError as e:
        raise FetchError(f"连接失败（{type(e).__name__}）") from e
    except requests.RequestException as e:
        raise FetchError(f"{type(e).__name__}: {str(e)[:90]}") from e
    try:
        if resp.status_code >= 400:
            raise FetchError(f"HTTP {resp.status_code}", status=resp.status_code)
        body = bytearray()
        for chunk in resp.iter_content(65536):
            body.extend(chunk)
            if time.perf_counter() - start > timeout:
                raise FetchError(f"超时(>{timeout}s)")
            if len(body) > MAX_BYTES:
                raise FetchError("响应超过 5MB")
        enc = resp.encoding
        return bytes(body), (enc if enc and enc.lower() != "iso-8859-1" else None)
    except requests.RequestException as e:
        raise FetchError(f"{type(e).__name__}: {str(e)[:90]}") from e
    finally:
        resp.close()


def _decode(body: bytes, encoding: str | None) -> str:
    if encoding:
        return body.decode(encoding, errors="replace")
    try:
        return body.decode("utf-8")
    except UnicodeDecodeError:
        return body.decode("gb18030", errors="replace")


def _looks_html(body: bytes) -> bool:
    head = body[:600].lstrip().lower()
    return head.startswith(b"<!doctype html") or head.startswith(b"<html")


# ---------- robots.txt (html/json sources) ----------

ROBOTS_MAX_CHARS = 64 * 1024


def _robots_text(host_url: str, timeout: int) -> str:
    """robots.txt body; "" (allow-all) when it answers 4xx or is not a robots file.

    RFC 9309: 4xx means no restrictions; 5xx, a timeout or a connection error means the rules are
    unknown, so RobotsUnavailable is raised and the caller skips the source this round without
    caching anything. scripts/check_news_sources.py applies the same rule.
    """
    try:
        body, encoding = _http_get(f"{host_url}/robots.txt", timeout)
    except FetchError as e:
        if e.status is not None and 400 <= e.status < 500:
            return ""
        raise RobotsUnavailable(f"robots.txt 暂时无法获取（{e}），本轮跳过") from e
    text = _decode(body, encoding)
    if _looks_html(body) or "<html" in text[:500].lower() or text.lstrip().startswith("{"):
        return ""
    return text[:ROBOTS_MAX_CHARS]


def _robots_entry_fresh(entry, ttl_minutes: int) -> bool:
    try:
        age = datetime.now() - datetime.fromisoformat(entry["checked_at"])
    except (TypeError, KeyError, ValueError):
        return False
    return age < timedelta(minutes=ttl_minutes) and isinstance(entry.get("text"), str)


def robots_allows(url: str, timeout: int = 10, cache: dict | None = None, ttl_minutes: int = 120) -> bool:
    """Whether robots.txt lets our User-Agent fetch `url`. Non-http(s) URLs are always allowed.

    cache maps "scheme://host" -> {"checked_at", "text"}; robots.txt is requested again only after ttl_minutes.
    Raises RobotsUnavailable (5xx / timeout / unreachable); that result is not cached, so the next
    refresh asks again.
    """
    parts = urlparse(url)
    if parts.scheme not in ("http", "https"):
        return True
    host = f"{parts.scheme}://{parts.netloc}"
    entry = (cache or {}).get(host)
    if not _robots_entry_fresh(entry, ttl_minutes):
        entry = {"checked_at": database.now(), "text": _robots_text(host, timeout)}
        if cache is not None:
            cache[host] = entry
    if not entry["text"]:
        return True
    rp = RobotFileParser()
    rp.parse(entry["text"].splitlines())
    return rp.can_fetch(USER_AGENT, url)


# ---------- parsers: return (title, link, summary, published datetime|None) ----------

def parse_rss(body: bytes, src: NewsSource) -> list[tuple]:
    if _looks_html(body):
        raise FetchError("返回 HTML 而非 RSS（可能是安全检测页或改版）")
    feed = feedparser.parse(body)
    if not feed.entries:
        raise FetchError("feed 没有条目" + (f": {str(feed.bozo_exception)[:60]}" if feed.get("bozo") else ""))
    rows = []
    for e in feed.entries:
        st = e.get("published_parsed") or e.get("updated_parsed")
        dt = datetime(*st[:6], tzinfo=timezone.utc) if st else None
        rows.append((e.get("title", ""), e.get("link", ""), e.get("summary", ""), dt))
    return rows


def parse_json(body: bytes, src: NewsSource, encoding: str | None = None) -> list[tuple]:
    spec = src.json
    try:
        data = json.loads(_decode(body, encoding))
    except ValueError as e:
        raise FetchError("返回的不是 JSON（可能是安全检测页或改版）") from e
    rows = _dig(data, spec.get("list", ""))
    if not isinstance(rows, list) or not rows:
        raise FetchError(f"JSON 中没有列表 {spec.get('list') or '(root)'}")
    require = spec.get("require") or {}
    exclude = spec.get("exclude_true") or []
    out = []
    for row in rows:
        if any(str(_dig(row, k)) != str(v) for k, v in require.items()):
            continue
        if any(_truthy(_dig(row, k)) for k in exclude):
            continue
        out.append((str(_dig(row, spec.get("title", "title")) or ""),
                    str(_dig(row, spec["link"]) or "") if spec.get("link") else "",
                    str(_dig(row, spec["summary"]) or "") if spec.get("summary") else "",
                    _to_dt(_dig(row, spec.get("time", "")))))
    return out


_STATS_LI_RE = re.compile(r"<li>(.*?)</li>", re.S | re.I)
_STATS_A_RE = re.compile(r"""<a\b[^>]*href=["']([^"']+)["'][^>]*title=["']([^"']+)["']""", re.S | re.I)
_STATS_DATE_RE = re.compile(r"<span>\s*(20\d{2}-\d{2}-\d{2})\s*</span>")


def _parse_stats_gov_list(html: str) -> list[tuple]:
    """国家统计局「最新发布」: div.list-content > ul > li > a[href][title] + <span>YYYY-MM-DD</span>."""
    start = html.find("list-content")
    if start < 0:
        raise FetchError("页面里没有 list-content 列表（可能改版）")
    rows = []
    for li in _STATS_LI_RE.findall(html[start:]):
        a = _STATS_A_RE.search(li)
        d = _STATS_DATE_RE.search(li)
        if a:
            rows.append((a.group(2), a.group(1), "", _to_dt(d.group(1)) if d else None))
    return rows


HTML_PARSERS = {"stats_gov_list": _parse_stats_gov_list}


def parse_html(body: bytes, src: NewsSource, encoding: str | None = None) -> list[tuple]:
    parser = HTML_PARSERS.get(src.html_parser)
    if parser is None:
        raise FetchError("该 HTML 源没有配置解析器（html_parser）")
    return parser(_decode(body, encoding))


# ---------- fetching ----------

def fetch_source(src: NewsSource, timeout: int = 10, max_items: int = 30, robots_cache: dict | None = None,
                 robots_ttl_minutes: int = 120) -> list[NewsItem]:
    """Fetch and parse one source. Raises FetchError with a Chinese reason on failure."""
    if src.type == "html" and src.html_parser not in HTML_PARSERS:
        raise FetchError("该 HTML 源没有配置解析器（html_parser）")
    if src.type not in ("rss", "json", "html"):
        raise FetchError(f"未知类型 {src.type}")
    if src.type in ("html", "json") and not robots_allows(src.url, timeout, robots_cache, robots_ttl_minutes):
        raise FetchError("robots.txt 禁止抓取")
    body, encoding = _http_get(src.url, timeout)
    if src.type == "rss":
        rows = parse_rss(body, src)
    elif src.type == "json":
        rows = parse_json(body, src, encoding)
    else:
        rows = parse_html(body, src, encoding)

    now = datetime.now().replace(microsecond=0)
    items: list[NewsItem] = []
    seen: set[str] = set()
    for title, link, summary, dt in rows:
        title = clean_text(title, TITLE_MAX)
        link = urljoin(src.url, (link or "").strip()) if link else ""
        if not title or not link.startswith(("http://", "https://")) or link in seen:
            continue
        seen.add(link)
        summary = clean_summary(summary, title)
        items.append(NewsItem(source_id=src.id, category=src.category, title=title, url=link, summary=summary,
                              published_at=_local(dt, now) if dt else None))
    if not items:
        raise FetchError("解析到 0 条有效条目（可能改版）")
    items.sort(key=lambda i: i.published_at or datetime.min, reverse=True)
    return items[:max_items]


def load_status() -> dict[str, dict]:
    raw = database.kv_get(STATUS_KEY)
    try:
        return json.loads(raw) if raw else {}
    except ValueError:
        return {}


def is_fresh(state: dict | None, ttl_minutes: int, now: datetime | None = None) -> bool:
    """True when the last request for this source succeeded less than ttl_minutes ago."""
    if not state or state.get("status") != "ok" or not state.get("fetched_at"):
        return False
    age = (now or datetime.now()) - datetime.fromisoformat(state["fetched_at"])
    return age < timedelta(minutes=ttl_minutes)


def _load_robots_cache() -> dict:
    raw = database.kv_get(ROBOTS_KEY)
    try:
        data = json.loads(raw) if raw else {}
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _fetch_one(src: NewsSource, timeout: int, max_items: int, robots_cache: dict,
               robots_ttl: int) -> tuple[NewsSource, list[NewsItem], str, int]:
    t0 = time.perf_counter()
    try:
        items = fetch_source(src, timeout, max_items, robots_cache, robots_ttl)
        err = ""
    except FetchError as e:
        items, err = [], str(e)
    except Exception as e:  # noqa: BLE001  a broken source must never stop the others
        items, err = [], f"{type(e).__name__}: {str(e)[:90]}"
    return src, items, err, int((time.perf_counter() - t0) * 1000)


def refresh(categories: list[str] | None = None, force: bool = False) -> list[FetchStatus]:
    """Fetch enabled sources of the given categories into news_items.

    Sources fetched successfully within their TTL are skipped (status "cached") unless force=True.
    Returns one FetchStatus per enabled source. Never raises for a source failure.
    """
    settings = load_settings()
    sources = load_sources(enabled_only=True, categories=categories)
    status = load_status()
    now = datetime.now()
    results: dict[str, FetchStatus] = {}
    todo: list[NewsSource] = []
    for src in sources:
        state = status.get(src.id)
        ttl = src.ttl_minutes or settings.cache_ttl_minutes
        if not force and is_fresh(state, ttl, now):
            results[src.id] = FetchStatus(src.id, src.name, src.category, "cached", count=state.get("count", 0),
                                          latency_ms=state.get("latency_ms"), fetched_at=state["fetched_at"])
            log.info("news fetch source=%s status=cached fetched_at=%s", src.id, state["fetched_at"])
        else:
            todo.append(src)

    if todo:
        robots_cache = _load_robots_cache()   # threads add hosts to it; saved below
        with ThreadPoolExecutor(max_workers=min(8, len(todo))) as pool:
            fetched = list(pool.map(lambda s: _fetch_one(s, settings.timeout_seconds,
                                                         settings.max_items_per_source, robots_cache,
                                                         settings.cache_ttl_minutes), todo))
        database.kv_set(ROBOTS_KEY, json.dumps(robots_cache, ensure_ascii=False))
        ts = database.now()
        for src, items, err, latency in fetched:
            if err:
                fs = FetchStatus(src.id, src.name, src.category, "failed", latency_ms=latency, error=err,
                                 fetched_at=ts)
                log.warning("news fetch source=%s status=failed latency=%dms error=%s", src.id, latency, err)
            else:
                try:
                    database.upsert_news_items(items, ts)
                except Exception as e:  # noqa: BLE001
                    fs = FetchStatus(src.id, src.name, src.category, "failed", latency_ms=latency,
                                     error=f"写入缓存失败: {type(e).__name__}", fetched_at=ts)
                    log.warning("news store source=%s failed: %s", src.id, e)
                else:
                    fs = FetchStatus(src.id, src.name, src.category, "ok", count=len(items), latency_ms=latency,
                                     fetched_at=ts)
                    log.info("news fetch source=%s status=ok count=%d latency=%dms", src.id, len(items), latency)
            results[src.id] = fs
            prev = status.get(src.id) or {}
            status[src.id] = {**fs.to_dict(), "last_ok_at": ts if fs.status == "ok" else prev.get("last_ok_at", "")}
        database.kv_set(STATUS_KEY, json.dumps(status, ensure_ascii=False))
    return [results[s.id] for s in sources]
