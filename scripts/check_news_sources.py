"""Health check for candidate news sources used by the "参考最近资讯" feature.

Sends one plain HTTP GET per source (no retries, no login, no anti-bot tricks)
and reports status, latency, parse result, item count, newest item date,
language and whether the source is usable right now.

The candidates are every entry in config/news_sources.yaml (enabled and
disabled), so a source added or re-pointed there is probed too; `official:
true` in the YAML raises the freshness limit to 45 days.

Only public RSS/Atom feeds, public JSON list endpoints that browsers load
without login, and official HTML list pages are probed. For HTML pages and
JSON endpoints the site's robots.txt is read first; a disallowed URL is
skipped, and a robots.txt that answers 5xx or times out makes the source not
usable right now (same RFC 9309 rule as src/news/fetcher.py). HTML pages are
parsed with the app's own parsers (src/news/fetcher.py HTML_PARSERS); an html
source without a known html_parser is reported as 没有配置解析器 without a request. A page that answers with a security check / captcha is reported as
blocked and never worked around.

Usage:
    .venv/Scripts/python scripts/check_news_sources.py            # all candidates
    .venv/Scripts/python scripts/check_news_sources.py --only qbitai,csrc_news
    .venv/Scripts/python scripts/check_news_sources.py --enabled-only
    .venv/Scripts/python scripts/check_news_sources.py --json out.json --samples
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from html import unescape
from pathlib import Path
from urllib.parse import urlparse
from urllib.robotparser import RobotFileParser

import feedparser
import requests
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# The app's own HTML parsers: an html source is only usable when the fetcher can parse it.
from src.news.fetcher import HTML_PARSERS, FetchError  # noqa: E402
# Same file the app reads (XHS_NEWS_SOURCES overrides it, as in src/news/sources.py).
DEFAULT_CONFIG = Path(os.environ.get("XHS_NEWS_SOURCES", "").strip() or ROOT / "config" / "news_sources.yaml")

USER_AGENT = "xhs-note-assistant/1.0 (personal use)"
TIMEOUT = 10  # seconds, total per request (connect + download)
MAX_BYTES = 5 * 1024 * 1024
CST = timezone(timedelta(hours=8))

# Freshness limit (days) for "usable". Official sites publish less often.
FRESH_DAYS = 7
OFFICIAL_FRESH_DAYS = 45
MIN_ITEMS = 5


@dataclass
class Source:
    id: str
    name: str
    category: str  # ai | invest
    url: str
    type: str  # rss | json | html
    note: str = ""
    official: bool = False
    enabled: bool = True
    # json only: dotted path to the item list ("" = root), then per-item keys
    json_list: str = ""
    json_title: str = "title"
    json_time: str = ""
    json_summary: str = ""
    html_parser: str = ""  # html only: name of a parser in src.news.fetcher.HTML_PARSERS


def load_candidates(path: Path) -> list[Source]:
    """Every entry of news_sources.yaml (enabled and disabled), so added or re-pointed sources get probed."""
    with open(path, encoding="utf-8") as fh:
        raw = yaml.safe_load(fh) or {}
    out: list[Source] = []
    for s in raw.get("sources") or []:
        spec = s.get("json") or {}
        out.append(Source(
            id=str(s["id"]), name=str(s["name"]), category=str(s["category"]), url=str(s["url"]),
            type=str(s["type"]), note=str(s.get("note") or ""), official=bool(s.get("official", False)),
            enabled=bool(s.get("enabled", True)), json_list=str(spec.get("list") or ""),
            json_title=str(spec.get("title") or "title"), json_time=str(spec.get("time") or ""),
            json_summary=str(spec.get("summary") or ""), html_parser=str(s.get("html_parser") or ""),
        ))
    return out


@dataclass
class Result:
    id: str
    name: str
    category: str
    type: str
    url: str
    enabled: bool = True
    status: str = ""
    latency_ms: int | None = None
    parsed: bool = False
    items: int = 0
    newest: str = ""
    age_days: float | None = None
    lang: str = ""
    has_summary: bool = False
    usable: bool = False
    reason: str = ""
    sample: list[str] = field(default_factory=list)


_CJK = re.compile(r"[\u4e00-\u9fff]")
_LATIN = re.compile(r"[A-Za-z]")
_TAG = re.compile(r"<[^>]+>")
_DATE = re.compile(r"(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})")
_TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.S | re.I)
_CHALLENGE = ("安全检测", "安全验证", "访问验证", "人机验证", "captcha", "verify you are human", "just a moment")


class TooSlow(Exception):
    pass


def _lang(texts: list[str]) -> str:
    joined = "".join(texts)
    cjk, latin = len(_CJK.findall(joined)), len(_LATIN.findall(joined))
    if cjk + latin == 0:
        return "?"
    return "zh" if cjk / (cjk + latin) > 0.3 else "en"


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", unescape(_TAG.sub(" ", text or ""))).strip()


def _dig(obj, path: str):
    if not path:
        return obj
    for key in path.split("."):
        if not isinstance(obj, dict):
            return None
        obj = obj.get(key)
    return obj


def _to_dt(value) -> datetime | None:
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)) or (isinstance(value, str) and value.isdigit()):
        ts = int(value)
        if ts > 10**12:
            ts //= 1000
        return datetime.fromtimestamp(ts, tz=CST)
    if isinstance(value, str):
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
            try:
                return datetime.strptime(value[:19], fmt).replace(tzinfo=CST)
            except ValueError:
                pass
        m = _DATE.search(value)
        if m:
            return datetime(int(m[1]), int(m[2]), int(m[3]), tzinfo=CST)
    return None


def _get(url: str) -> tuple[requests.Response, bytes]:
    """One GET with a hard total deadline (requests' timeout is per socket read)."""
    start = time.perf_counter()
    resp = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=TIMEOUT, stream=True)
    body = bytearray()
    try:
        for chunk in resp.iter_content(65536):
            body.extend(chunk)
            if time.perf_counter() - start > TIMEOUT:
                raise TooSlow()
            if len(body) > MAX_BYTES:
                break
    finally:
        resp.close()
    return resp, bytes(body)


def _decode(resp: requests.Response, body: bytes) -> str:
    enc = resp.encoding
    if enc and enc.lower() != "iso-8859-1":
        return body.decode(enc, errors="replace")
    try:
        return body.decode("utf-8")
    except UnicodeDecodeError:
        return body.decode("gb18030", errors="replace")


def _robots_allows(url: str) -> tuple[bool, str]:
    """Same rule as src/news/fetcher.py (RFC 9309): 4xx = allow-all; 5xx / timeout / unreachable = not usable now."""
    parts = urlparse(url)
    robots_url = f"{parts.scheme}://{parts.netloc}/robots.txt"
    try:
        resp, body = _get(robots_url)
    except (requests.RequestException, TooSlow) as exc:
        return False, f"robots.txt 暂时无法获取({type(exc).__name__})，app 本轮会跳过"
    if resp.status_code >= 500:
        return False, f"robots.txt 暂时无法获取(HTTP {resp.status_code})，app 本轮会跳过"
    if resp.status_code >= 400:
        return True, ""
    text = _decode(resp, body)
    if "<html" in text[:500].lower() or text.lstrip().startswith("{"):
        return True, ""
    rp = RobotFileParser()
    rp.parse(text.splitlines())
    if rp.can_fetch(USER_AGENT, url):
        return True, ""
    return False, "robots.txt 禁止通用 UA 抓取"


def _html_block_reason(text: str) -> str:
    """Return a reason if an HTML body is a security check or a non-feed page."""
    m = _TITLE.search(text)
    title = _clean(m.group(1)) if m else ""
    plain = _clean(re.sub(r"<(style|script)[\s\S]*?</\1>", " ", text, flags=re.I))[:400].lower()
    if any(k in plain or k in title.lower() for k in _CHALLENGE):
        return f"返回安全检测页「{title or plain[:20]}」(反爬，不绕过)"
    return f"返回 HTML 而非 RSS「{title[:30]}」"


def _parse_rss(resp: requests.Response, body: bytes):
    head = body[:600].lstrip().lower()
    if head.startswith(b"<!doctype html") or head.startswith(b"<html"):
        return None, _html_block_reason(_decode(resp, body))
    feed = feedparser.parse(body)
    if not feed.entries:
        if feed.feed.get("title") and b"skipdays" in body.lower():
            return None, "频道有效但当前为空(周末/休息日 skipDays 不更新)"
        detail = getattr(feed, "bozo_exception", "") or "无条目"
        return None, f"解析失败: {str(detail)[:80]}"
    items = []
    for e in feed.entries:
        st = e.get("published_parsed") or e.get("updated_parsed")
        dt = datetime(*st[:6], tzinfo=timezone.utc).astimezone(CST) if st else None
        items.append((_clean(e.get("title", "")), _clean(e.get("summary", "")), dt))
    return items, ""


def _parse_json(resp: requests.Response, body: bytes, src: Source):
    try:
        data = json.loads(_decode(resp, body))
    except ValueError:
        if b"<html" in body[:2000].lower():
            return None, _html_block_reason(_decode(resp, body))
        return None, "不是 JSON"
    rows = _dig(data, src.json_list)
    if not isinstance(rows, list) or not rows:
        return None, f"JSON 中没有列表 {src.json_list or '(root)'}"
    items = []
    for row in rows:
        title = _clean(str(_dig(row, src.json_title) or ""))
        summary = _clean(str(_dig(row, src.json_summary) or "")) if src.json_summary else ""
        if not title and summary:
            title = summary[:60]
        items.append((title, summary, _to_dt(_dig(row, src.json_time))))
    return items, ""


NO_PARSER = "没有配置解析器（html_parser）"


def _parse_html(resp: requests.Response, body: bytes, src: Source):
    """Parse with the app's own parser (src.news.fetcher.HTML_PARSERS), so usable means the app can read it."""
    text = _decode(resp, body)
    plain = _clean(re.sub(r"<(style|script)[\s\S]*?</\1>", " ", text, flags=re.I))
    if any(k in plain[:400].lower() for k in _CHALLENGE):
        return None, _html_block_reason(text)
    try:
        rows = HTML_PARSERS[src.html_parser](text)
    except FetchError as exc:
        return None, f"解析失败: {exc}"
    items = []
    for title, _link, summary, dt in rows:
        items.append((_clean(title), _clean(summary), dt.astimezone(CST) if dt else None))
    if not items:
        return None, "解析到 0 条（可能改版）"
    return items, ""


def probe(src: Source) -> Result:
    res = Result(src.id, src.name, src.category, src.type, src.url, enabled=src.enabled)
    if src.type == "html" and src.html_parser not in HTML_PARSERS:
        # The app refuses such a source before any request (fetcher.fetch_source), so do not GET it either.
        res.status = "no_parser"
        res.reason = NO_PARSER
        return res
    if src.type in ("html", "json"):
        ok, why = _robots_allows(src.url)
        if not ok:
            res.status = "robots"
            res.reason = why
            return res
    start = time.perf_counter()
    try:
        resp, body = _get(src.url)
    except (requests.Timeout, TooSlow):
        res.latency_ms = int((time.perf_counter() - start) * 1000)
        res.status = "timeout"
        res.reason = f"超时(>{TIMEOUT}s)"
        return res
    except requests.RequestException as exc:
        res.latency_ms = int((time.perf_counter() - start) * 1000)
        res.status = "error"
        res.reason = f"{type(exc).__name__}: {str(exc)[:90]}"
        return res
    res.latency_ms = int((time.perf_counter() - start) * 1000)
    res.status = str(resp.status_code)
    if resp.status_code >= 400:
        res.reason = f"HTTP {resp.status_code}"
        return res

    if src.type == "rss":
        items, err = _parse_rss(resp, body)
    elif src.type == "json":
        items, err = _parse_json(resp, body, src)
    else:
        items, err = _parse_html(resp, body, src)
    if items is None:
        res.reason = err
        return res

    res.parsed = True
    res.items = len(items)
    titles = [t for t, _, _ in items if t]
    summaries = [s for _, s, _ in items if s]
    res.sample = titles[:3]
    res.lang = _lang(titles[:20] + summaries[:5])
    res.has_summary = len(summaries) >= max(1, len(items) // 2) and (
        sum(len(s) for s in summaries) / max(1, len(summaries)) >= 20
    )
    dts = [d for _, _, d in items if d]
    if dts:
        newest = max(dts)
        res.newest = newest.strftime("%Y-%m-%d %H:%M")
        res.age_days = round(max(0.0, (datetime.now(CST) - newest).total_seconds() / 86400), 1)

    limit = OFFICIAL_FRESH_DAYS if src.official else FRESH_DAYS
    problems = [err] if err else []
    if res.items < MIN_ITEMS:
        problems.append(f"条目太少({res.items})")
    if res.age_days is None:
        problems.append("拿不到日期")
    elif res.age_days > limit:
        problems.append(f"最新一条已 {res.age_days} 天(阈值 {limit} 天)")
    res.usable = not problems
    res.reason = "; ".join(problems) if problems else "OK"
    return res


def _table(results: list[Result]) -> str:
    head = "| id | 名称 | 类别 | 类型 | 启用 | 状态 | 耗时ms | 解析 | 条数 | 最新条目 | 语言 | 摘要 | 可用 | 说明 |"
    rows = [head, "|" + "---|" * 14]
    for r in results:
        latency = "" if r.latency_ms is None else r.latency_ms
        rows.append(
            f"| {r.id} | {r.name} | {r.category} | {r.type} | {'Y' if r.enabled else 'N'} | {r.status} | {latency}"
            f" | {'Y' if r.parsed else 'N'} | {r.items} | {r.newest} | {r.lang} | {'Y' if r.has_summary else 'N'}"
            f" | {'Y' if r.usable else 'N'} | {r.reason} |"
        )
    return "\n".join(rows)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", default=str(DEFAULT_CONFIG), help="news_sources.yaml to probe")
    parser.add_argument("--only", help="comma-separated source ids")
    parser.add_argument("--enabled-only", action="store_true", help="probe only sources with enabled: true")
    parser.add_argument("--json", help="also write raw results to this JSON file")
    parser.add_argument("--samples", action="store_true", help="print the first titles of each source")
    args = parser.parse_args()

    sources = load_candidates(Path(args.config))
    if args.only:
        wanted = set(args.only.split(","))
        sources = [s for s in sources if s.id in wanted]
    if args.enabled_only:
        sources = [s for s in sources if s.enabled]
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(probe, sources))

    print(f"# probe at {datetime.now(CST):%Y-%m-%d %H:%M:%S} (UTC+8), UA={USER_AGENT!r}, timeout={TIMEOUT}s")
    print(f"# config: {args.config}\n")
    print(_table(results))
    print(f"\nusable: {sum(r.usable for r in results)}/{len(results)}")
    if args.samples:
        print()
        for r in results:
            if r.sample:
                print(f"- {r.id}: " + " / ".join(s[:40] for s in r.sample))
    if args.json:
        with open(args.json, "w", encoding="utf-8") as fh:
            json.dump([asdict(r) for r in results], fh, ensure_ascii=False, indent=2)
    return 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
