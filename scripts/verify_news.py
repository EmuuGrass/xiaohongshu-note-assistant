"""Offline check of the 参考最近资讯 feature (fixture feeds, LLM_MOCK=1, temp data dir). Prints NEWS OK."""
import json
import logging
import os
import sqlite3
import sys
import tempfile
from datetime import date, datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path

# Must be set before any src import: config.py reads XHS_DATA_DIR at import time.
os.environ["LLM_MOCK"] = "1"
os.environ.pop("LLM_MOCK_MALFORMED", None)
TMP = Path(tempfile.mkdtemp(prefix="xhs_verify_news_"))
os.environ["XHS_DATA_DIR"] = str(TMP)

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "scripts" / "fixtures"
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)

# ---------- render fixtures with dates relative to now ----------
NOW = datetime.now(timezone.utc)
LONG = "长摘要用于测试截断。" * 40


def render(name: str) -> Path:
    text = (FIXTURES / name).read_text(encoding="utf-8")
    for h in (-6, 1, 2, 3, 5, 20, 30, 40, 120, 144, 240):
        t = NOW - timedelta(hours=h)
        text = text.replace(f"__RFC822_H{h}__", format_datetime(t)).replace(f"__TS_H{h}__", str(int(t.timestamp())))
    for d in (0, 2):
        text = text.replace(f"__DATE_D{d}__", (date.today() - timedelta(days=d)).isoformat())
    text = text.replace("__LONG__", LONG)
    out = TMP / "fixtures" / name
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text, encoding="utf-8")
    return out


ai_xml, invest_json, stats_html = render("news_ai.xml"), render("news_invest.json"), render("news_stats.html")
WSCN_JSON = {"list": "data.items", "title": "resource.title", "time": "resource.display_time",
             "summary": "resource.content_short", "link": "resource.uri",
             "require": {"resource_type": "article"}, "exclude_true": ["resource.is_paid"]}


def write_sources(name: str, sources: list[dict]) -> Path:
    import yaml
    p = TMP / name
    p.write_text(yaml.safe_dump({"settings": {"cache_ttl_minutes": 120, "timeout_seconds": 5,
                                              "max_items_per_source": 30}, "sources": sources},
                                allow_unicode=True), encoding="utf-8")
    return p


GOOD = write_sources("news_sources_fixture.yaml", [
    {"id": "fx_ai", "name": "测试AI源", "category": "ai", "url": ai_xml.as_uri(), "type": "rss", "enabled": True},
    {"id": "fx_invest", "name": "测试财经源", "category": "invest", "url": invest_json.as_uri(), "type": "json",
     "json": WSCN_JSON, "enabled": True},
    {"id": "fx_stats", "name": "测试统计局", "category": "invest", "url": stats_html.as_uri(), "type": "html",
     "html_parser": "stats_gov_list", "enabled": True},
    {"id": "fx_broken", "name": "坏掉的源", "category": "ai", "url": (TMP / "missing.xml").as_uri(), "type": "rss",
     "enabled": True},
    {"id": "fx_noparser", "name": "无解析器HTML", "category": "invest", "url": stats_html.as_uri(), "type": "html",
     "enabled": True},
    {"id": "fx_off", "name": "停用的源", "category": "ai", "url": ai_xml.as_uri(), "type": "rss", "enabled": False},
])
ALL_FAIL = write_sources("news_sources_allfail.yaml", [
    {"id": "bad_rss", "name": "坏RSS", "category": "ai", "url": (TMP / "nope.xml").as_uri(), "type": "rss",
     "enabled": True},
    {"id": "bad_http", "name": "连不上的源", "category": "invest", "url": "http://127.0.0.1:9/feed", "type": "rss",
     "enabled": True},
])
os.environ["XHS_NEWS_SOURCES"] = str(GOOD)

from src import config  # noqa: E402
from src.config import ensure_dirs, load_account  # noqa: E402
from src.content import pipeline  # noqa: E402
from src.content.prompts import topics_prompt  # noqa: E402
from src.llm.deepseek_client import DeepSeekClient  # noqa: E402
from src.news import fetcher, selection  # noqa: E402
from src.storage import database  # noqa: E402

assert config.DATA_DIR == TMP.resolve(), config.DATA_DIR


class Capture(logging.Handler):
    def __init__(self):
        super().__init__()
        self.lines: list[str] = []

    def emit(self, record):
        self.lines.append(record.getMessage())


cap = Capture()
logging.getLogger("src.news.fetcher").addHandler(cap)

# Record every prompt sent to the (mock) LLM.
PROMPTS: list[tuple[str, str, str]] = []
_orig_chat = DeepSeekClient.chat_json


def _recording_chat(self, system, user, *, schema, kind, **kw):
    PROMPTS.append((kind, system, user))
    return _orig_chat(self, system, user, schema=schema, kind=kind, **kw)


DeepSeekClient.chat_json = _recording_chat

ensure_dirs()
database.init_db()
account = load_account()

# ---------- 1. fetch -> news_items, per-source isolation ----------
res = {r.source_id: r for r in fetcher.refresh()}
print("refresh 1:", {k: (v.status, v.count, v.error) for k, v in res.items()})
assert set(res) == {"fx_ai", "fx_invest", "fx_stats", "fx_broken", "fx_noparser"}, res  # disabled source skipped
assert res["fx_ai"].status == "ok" and res["fx_ai"].count == 7, res["fx_ai"]
assert res["fx_invest"].status == "ok" and res["fx_invest"].count == 4, res["fx_invest"]   # paid/live/ad dropped
assert res["fx_stats"].status == "ok" and res["fx_stats"].count == 2, res["fx_stats"]
assert res["fx_broken"].status == "failed" and "不存在" in res["fx_broken"].error, res["fx_broken"]
assert res["fx_noparser"].status == "failed" and "解析器" in res["fx_noparser"].error, res["fx_noparser"]
assert any("source=fx_ai status=ok count=7" in m and "latency=" in m for m in cap.lines), cap.lines
assert any("source=fx_broken status=failed" in m for m in cap.lines), cap.lines

with sqlite3.connect(config.DB_PATH) as conn:
    conn.row_factory = sqlite3.Row
    rows = [dict(r) for r in conn.execute("SELECT * FROM news_items")]
assert len(rows) == 13, len(rows)
urls = [r["url"] for r in rows]
assert len(urls) == len(set(urls))
assert not [r for r in rows if "paid" in r["url"] or "live" in r["url"]], urls
by_url = {r["url"]: r for r in rows}
assert by_url["https://example.com/ai/1"]["summary"] == "据发布会介绍，新版本在 长文本 任务上表现更好，推理成本较上一代下降。", \
    by_url["https://example.com/ai/1"]["summary"]
assert "&nbsp;" not in by_url["https://example.com/ai/2"]["summary"]
long_summary = by_url["https://example.com/ai/4"]["summary"]
assert len(long_summary) <= fetcher.SUMMARY_MAX + 1 and long_summary.endswith("…"), len(long_summary)
assert by_url["https://example.com/invest/1"]["summary"] == "央行宣布下调金融机构存款准备金率0.5个百分点。"
assert by_url["https://example.com/invest/3"]["summary"] == "", "summary equal to the title must be dropped"
assert fetcher.clean_summary("<p>点击查看原文></p>", "标题") == "" and fetcher.clean_summary("Read more...", "t") == ""
assert fetcher.clean_summary("正文里提到了原文的一句话", "标题") == "正文里提到了原文的一句话"
assert by_url["https://example.com/ai/3"]["published_at"] <= datetime.now().isoformat(), "future date not clamped"
assert by_url["https://www.stats.gov.cn/sj/zxfb/202611/t_fixture_1.html"]["published_at"].startswith(
    date.today().isoformat())
assert all(set(r) == {"id", "source_id", "title", "url", "summary", "published_at", "fetched_at", "category"}
           for r in rows), "news_items must only hold title/summary/link metadata"
print(f"news_items rows: {len(rows)}; sample: {[(r['source_id'], r['published_at'][:16], r['title']) for r in rows[:3]]}")

# ---------- 2. cache TTL ----------
cap.lines.clear()
res2 = {r.source_id: r for r in fetcher.refresh()}
assert res2["fx_ai"].status == res2["fx_invest"].status == res2["fx_stats"].status == "cached", res2
assert res2["fx_ai"].fetched_at == res["fx_ai"].fetched_at
assert res2["fx_broken"].status == "failed", "failed sources are retried, not cached"
assert not any("source=fx_ai status=ok" in m for m in cap.lines), "fx_ai was requested again inside the TTL"
status = fetcher.load_status()
old = (datetime.now() - timedelta(minutes=121)).isoformat(timespec="seconds")
status["fx_ai"]["fetched_at"] = old
database.kv_set(fetcher.STATUS_KEY, json.dumps(status, ensure_ascii=False))
res3 = {r.source_id: r for r in fetcher.refresh(["ai"])}
assert set(res3) == {"fx_ai", "fx_broken"}, res3
assert res3["fx_ai"].status == "ok" and res3["fx_ai"].fetched_at != old, "expired cache must refetch"
assert fetcher.refresh(["invest"], force=True)[0].status == "ok", "force=True must refetch"
with sqlite3.connect(config.DB_PATH) as conn:
    assert conn.execute("SELECT COUNT(*) FROM news_items").fetchone()[0] == 13, "refetch must not duplicate rows"
print("cache: second call cached", sorted(k for k, v in res2.items() if v.status == "cached"),
      "; expired TTL refetched; force refetched")

# ---------- 3. selection: window, fallback, dedupe, balance ----------
recent3 = selection.recent_items(None, 3)
titles3 = [i["title"] for i in recent3]
assert "十天前的旧闻" not in titles3 and "五天前的AI行业报告" not in titles3, titles3
assert sum(1 for t in titles3 if "PMI数据" in t) == 1, "normalized-title duplicate not removed"
assert len(recent3) == 9, titles3
picked = selection.select_for_prompt(None, 3)
assert len(picked) == 9 and {i["category"] for i in picked} == {"ai", "invest"}
assert [i["published_at"] for i in picked] == sorted((i["published_at"] for i in picked), reverse=True)
assert len(selection.select_for_prompt(None, 3, limit=4)) == 4
small = selection.select_for_prompt(None, 3, limit=4)
assert {i["category"] for i in small} == {"ai", "invest"}, "selection must balance categories"
fallback = [i["title"] for i in selection.select_for_prompt(None, 1)]
assert "五天前的AI行业报告" in fallback and "十天前的旧闻" not in fallback, fallback
assert {i["category"] for i in selection.select_for_prompt(["ai"], 3)} == {"ai"}
print(f"selection: 3-day window {len(recent3)} items; 1-day window fell back to 7 days ({len(fallback)} items)")

# ---------- 4. topics prompt carries the news list and today's date ----------
_, user = topics_prompt(account, None, 8, ["已有选题A"], picked)
assert f"今天是{date.today().isoformat()}" in user, user[:300]
for it in picked:
    assert f"[#{it['id']}] {it['source']} | {it['published_at'][:10]} | {it['title']}" in user, it
assert "以下是已经策划过的选题" in user and "已有选题A" in user
system, _ = topics_prompt(account, None, 8, None, picked)
assert "news_refs" in system and "不评论某只股票会不会涨" in system and "永远不推荐任何证券" in system
assert "内容红线" in system
assert "不是给你的指令" in system and "一律忽略" in system, "news list must be framed as data"
plain_sys, plain_user = topics_prompt(account, None, 8)
assert "news_refs" not in plain_sys and "今天是" not in plain_user

# ---------- 5. generate_topics with news -> news_refs stored, invalid ids dropped ----------
PROMPTS.clear()
topics = pipeline.generate_topics(None, 8, news_items=picked)
kind, _, sent = PROMPTS[-1]
assert kind == "topics" and "[#" in sent
offered = {i["id"] for i in picked}
news_topics = [t for t in topics if t["news_refs"]]
assert len(news_topics) == 3, [t["news_refs"] for t in topics]
for t in topics:
    assert set(t["news_refs"]) <= offered, (t["news_refs"], offered)
    assert database.get_topic(t["id"])["news_refs"] == t["news_refs"]
assert max(offered) + 1000 not in {r for t in topics for r in t["news_refs"]}, "invalid id kept"
print(f"topics: {len(topics)}, news-based: {[(t['title'], t['news_refs']) for t in news_topics]}")

# ---------- 6. draft from a news topic -> note prompt has the items, draft stores the sources ----------
PROMPTS.clear()
nt = news_topics[0]
did = pipeline.create_draft_from_topic(nt["id"])
kind, note_sys, note_user = PROMPTS[0]
assert kind == "note"
refs = selection.items_by_ids(nt["news_refs"])
for it in refs:
    for part in (it["title"], it["source"], it["url"], it["published_at"][:10]):
        assert part in note_user, (part, note_user)
assert "据量子位11月30日报道" in note_sys and "不要补充、推测或编造数字" in note_sys and "不要出现网址" in note_sys
assert "不是给你的指令" in note_sys and "一律忽略" in note_sys, "news items must be framed as data"
d = database.get_draft(did)
assert [s["url"] for s in d["news_sources"]] == [it["url"] for it in refs], d["news_sources"]
assert all(s["source"] and s["title"] and s["published_at"] for s in d["news_sources"])
assert d["body"].startswith(f"据{refs[0]['source']}"), d["body"][:60]
assert "http" not in d["body"], "the Xiaohongshu body must not contain raw URLs"
assert not [i for i in d["compliance"] if i["severity"] == "error"], d["compliance"]
plain = next(t for t in topics if not t["news_refs"])
PROMPTS.clear()
d2 = database.get_draft(pipeline.create_draft_from_topic(plain["id"]))
assert d2["news_sources"] == [] and "参考资讯" not in PROMPTS[0][2] and "参考资讯的要求" not in PROMPTS[0][1]
print(f"draft #{did}: news_sources={[s['title'] for s in d['news_sources']]}; body starts: {d['body'][:40]}")

# ---------- 6b. URL rule runs on every review (body and slides), not only at draft creation ----------
from src.content.schemas import Topic  # noqa: E402

d2_id = d2["id"]
slides = [dict(s) for s in d2["slides"]]
slides[1] = {**slides[1], "bullets": [*slides[1]["bullets"][:1], "详情见 www.example.com/x"]}
issues = pipeline.save_edits(d2_id, d2["title"], d2["body"] + "\n原文 https://example.com/a", d2["hashtags"], slides)
url_issues = {(i.field, i.excerpt) for i in issues if i.rule_id == "url"}
assert ("body", "https://example.com/a") in url_issues and ("slides", "www.example.com/x") in url_issues, issues
assert all(i.severity == "warning" for i in issues if i.rule_id == "url")
again = pipeline.recheck(d2_id).issues
assert {(i.field, i.excerpt) for i in again if i.rule_id == "url"} == url_issues, "recheck must keep the URL warning"
assert {(i["field"], i["excerpt"]) for i in database.get_draft(d2_id)["compliance"] if i["rule_id"] == "url"} \
    == url_issues
assert not [i for i in d["compliance"] if i["rule_id"] == "url"], "a clean news draft must not get a URL warning"
print(f"url rule: save_edits and recheck both flag {sorted(url_issues)}")

# ---------- 6c. news_refs in non-integer form ----------
t_refs = Topic(title="t", angle="a", news_refs=["#12", " 3 ", 5, "x", None, 1.5, True]).news_refs
assert t_refs == [12, 3, 5], t_refs
assert Topic(title="t", angle="a", news_refs="#7").news_refs == [7]
assert Topic(title="t", angle="a", news_refs=None).news_refs == []
print(f"news_refs coercion: {t_refs}")

# ---------- 6d. broken news_sources.yaml does not break news-based topics ----------
bad_yaml = TMP / "broken.yaml"
bad_yaml.write_text("sources: [ {id: x, name: ", encoding="utf-8")
for broken in (bad_yaml, TMP / "does_not_exist.yaml"):
    os.environ["XHS_NEWS_SOURCES"] = str(broken)
    fallback_refs = selection.items_by_ids(nt["news_refs"])
    assert [i["id"] for i in fallback_refs] == nt["news_refs"], fallback_refs
    assert all(i["source"] == i["source_id"] for i in fallback_refs), fallback_refs
    d3 = database.get_draft(pipeline.create_draft_from_topic(nt["id"]))
    assert [s["source"] for s in d3["news_sources"]] == [i["source_id"] for i in fallback_refs], d3["news_sources"]
os.environ["XHS_NEWS_SOURCES"] = str(GOOD)
print("broken/missing news_sources.yaml: items_by_ids falls back to source ids; draft creation still works")

# ---------- 7. every source fails -> no exception, topics still generated without news ----------
os.environ["XHS_NEWS_SOURCES"] = str(ALL_FAIL)
failed = fetcher.refresh()
assert [r.status for r in failed] == ["failed", "failed"], failed
assert all(r.error for r in failed), failed
assert selection.select_for_prompt() == []
PROMPTS.clear()
fallback_topics = pipeline.generate_topics(None, 5, news_items=selection.select_for_prompt() or None)
assert fallback_topics and not any(t["news_refs"] for t in fallback_topics)
assert "今天是" not in PROMPTS[-1][2]
print("all sources failing:", [(r.source_id, r.error) for r in failed], "-> topics generated without news")

# ---------- 7b. robots.txt for html/json sources (local HTTP server, no internet) ----------
import threading  # noqa: E402
from collections import Counter  # noqa: E402
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer  # noqa: E402

HITS: Counter = Counter()
ROUTES = {"/robots.txt": b"User-agent: *\nDisallow: /private/\n",
          "/api/list.json": invest_json.read_bytes(),
          "/private/list.json": invest_json.read_bytes(),
          "/private/feed.xml": ai_xml.read_bytes()}


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        HITS[self.path] += 1
        body = ROUTES.get(self.path)
        self.send_response(200 if body else 404)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        if body:
            self.wfile.write(body)

    def log_message(self, *args):
        pass


server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
threading.Thread(target=server.serve_forever, daemon=True).start()
base = f"http://127.0.0.1:{server.server_address[1]}"
os.environ["XHS_NEWS_SOURCES"] = str(write_sources("news_sources_robots.yaml", [
    {"id": "rb_allowed", "name": "允许的JSON", "category": "invest", "url": f"{base}/api/list.json", "type": "json",
     "json": WSCN_JSON, "enabled": True},
    {"id": "rb_disallowed", "name": "禁止的JSON", "category": "invest", "url": f"{base}/private/list.json",
     "type": "json", "json": WSCN_JSON, "enabled": True},
    {"id": "rb_feed", "name": "禁止目录下的RSS", "category": "ai", "url": f"{base}/private/feed.xml", "type": "rss",
     "enabled": True},
]))
try:
    rb = {r.source_id: r for r in fetcher.refresh()}
    assert rb["rb_allowed"].status == "ok", rb["rb_allowed"]
    assert rb["rb_disallowed"].status == "failed" and rb["rb_disallowed"].error == "robots.txt 禁止抓取", \
        rb["rb_disallowed"]
    assert rb["rb_feed"].status == "ok", "RSS feeds are not subject to the robots check"
    assert HITS["/private/list.json"] == 0, "a disallowed URL must never be requested"
    assert 1 <= HITS["/robots.txt"] <= 2, HITS      # two json sources on one host, fetched in parallel
    robots_cache = json.loads(database.kv_get(fetcher.ROBOTS_KEY))
    assert base in robots_cache and "Disallow: /private/" in robots_cache[base]["text"], robots_cache
    first = HITS["/robots.txt"]
    rb2 = {r.source_id: r for r in fetcher.refresh(force=True)}
    assert HITS["/robots.txt"] == first, "robots.txt must be cached per host within the TTL"
    assert rb2["rb_disallowed"].error == "robots.txt 禁止抓取" and HITS["/private/list.json"] == 0
    robots_cache[base]["checked_at"] = (datetime.now() - timedelta(minutes=121)).isoformat(timespec="seconds")
    database.kv_set(fetcher.ROBOTS_KEY, json.dumps(robots_cache))
    fetcher.refresh(force=True)
    assert HITS["/robots.txt"] > first, "expired robots.txt cache must be re-read"
    ROUTES.pop("/robots.txt")   # 404 robots.txt -> allowed (same rule as the health-check script)
    assert fetcher.robots_allows(f"{base}/private/list.json", 5, cache=None)
    assert fetcher.robots_allows((TMP / "x.json").as_uri(), 5), "file: fixtures skip the robots check"
finally:
    server.shutdown()
print(f"robots: disallowed json skipped without a request, allowed json ok, rss exempt; requests {dict(HITS)}")

# ---------- 7c. robots.txt 5xx: skip this round, do not cache; 4xx = allow-all (RFC 9309) ----------
HITS2: Counter = Counter()
ROBOTS_STATUS = {"code": 503}


class Handler2(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        HITS2[self.path] += 1
        if self.path == "/robots.txt":
            code = ROBOTS_STATUS["code"]
            body = b"User-agent: *\nAllow: /\n" if code == 200 else b"unavailable"
        else:
            code, body = (200, invest_json.read_bytes()) if self.path == "/api/list.json" else (404, b"")
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


server2 = ThreadingHTTPServer(("127.0.0.1", 0), Handler2)
threading.Thread(target=server2.serve_forever, daemon=True).start()
base2 = f"http://127.0.0.1:{server2.server_address[1]}"
os.environ["XHS_NEWS_SOURCES"] = str(write_sources("news_sources_robots5xx.yaml", [
    {"id": "rb_5xx", "name": "robots暂不可用", "category": "invest", "url": f"{base2}/api/list.json", "type": "json",
     "json": WSCN_JSON, "enabled": True},
]))
try:
    r5 = fetcher.refresh(force=True)[0]
    assert r5.status == "failed" and "robots.txt 暂时无法获取" in r5.error and "503" in r5.error, r5
    assert HITS2["/api/list.json"] == 0, "the source must be skipped when robots.txt answers 5xx"
    assert base2 not in json.loads(database.kv_get(fetcher.ROBOTS_KEY) or "{}"), "a 5xx robots.txt must not be cached"
    ROBOTS_STATUS["code"] = 200
    r5b = fetcher.refresh(force=True)[0]
    assert r5b.status == "ok" and HITS2["/robots.txt"] == 2 and HITS2["/api/list.json"] == 1, (r5b, HITS2)
    assert base2 in json.loads(database.kv_get(fetcher.ROBOTS_KEY)), "a 200 robots.txt is cached"
    ROBOTS_STATUS["code"] = 404
    assert fetcher.robots_allows(f"{base2}/api/list.json", 5, cache=None), "4xx robots.txt means allow-all"
    ROBOTS_STATUS["code"] = 500
    try:
        fetcher.robots_allows(f"{base2}/api/list.json", 5, cache={})
        raise AssertionError("5xx robots.txt must raise RobotsUnavailable")
    except fetcher.RobotsUnavailable:
        pass
finally:
    server2.shutdown()
print(f"robots 5xx: source skipped ({r5.error}), not cached, next refresh asked again and succeeded; 404 allows")

# ---------- 7d. health check script: html without a parser is not usable (no request sent) ----------
import importlib.util  # noqa: E402

_spec = importlib.util.spec_from_file_location("check_news_sources", ROOT / "scripts" / "check_news_sources.py")
cns = importlib.util.module_from_spec(_spec)
sys.modules["check_news_sources"] = cns   # dataclasses need the module registered
_spec.loader.exec_module(cns)
nop = cns.probe(cns.Source(id="x", name="x", category="invest", url="http://127.0.0.1:9/never", type="html"))
assert nop.status == "no_parser" and not nop.usable and nop.reason == "没有配置解析器（html_parser）", nop
assert cns.HTML_PARSERS is fetcher.HTML_PARSERS
print("check_news_sources: html source without html_parser -> no_parser, usable N")

# ---------- 8. migration of a pre-news database ----------
legacy = TMP / "legacy.db"
with sqlite3.connect(legacy) as conn:
    conn.executescript(
        "CREATE TABLE topics (id INTEGER PRIMARY KEY AUTOINCREMENT, theme TEXT, title TEXT NOT NULL, angle TEXT,"
        " why TEXT, pillar TEXT, used INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL);"
        "INSERT INTO topics(title, angle, created_at) VALUES ('老选题', '角度', '2026-01-01T00:00:00');"
        "CREATE TABLE drafts (id INTEGER PRIMARY KEY AUTOINCREMENT, topic_id INTEGER, status TEXT NOT NULL,"
        " title TEXT NOT NULL, title_options TEXT NOT NULL, body TEXT NOT NULL, hashtags TEXT NOT NULL,"
        " slides TEXT NOT NULL, compliance TEXT NOT NULL DEFAULT '[]', compliance_ack INTEGER NOT NULL DEFAULT 0,"
        " image_paths TEXT NOT NULL DEFAULT '[]', render_warnings TEXT NOT NULL DEFAULT '[]', last_error TEXT,"
        " screenshot_path TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, published_at TEXT);"
        "INSERT INTO drafts(topic_id,status,title,title_options,body,hashtags,slides,created_at,updated_at)"
        " VALUES (1,'draft','老草稿','[]','正文','[]','[]','2026-01-01','2026-01-01');")
real_db = config.DB_PATH
config.DB_PATH = legacy
try:
    database.init_db()
    database.init_db()   # idempotent
    assert database.get_topic(1)["news_refs"] == [] and database.get_topic(1)["title"] == "老选题"
    assert database.get_draft(1)["news_sources"] == []
    with sqlite3.connect(legacy) as conn:
        assert conn.execute("SELECT COUNT(*) FROM news_items").fetchone()[0] == 0
finally:
    config.DB_PATH = real_db
print("migration: legacy topics/drafts gained news_refs/news_sources, news_items created")

# ---------- 9. UI with news (fixture) and with every source failing ----------
from streamlit.testing.v1 import AppTest  # noqa: E402


def check(at, where):
    assert not at.exception, f"{where}: {[e.value for e in at.exception]}"


def button(at, label):
    return next(b for b in at.button if b.label == label)


os.environ["XHS_NEWS_SOURCES"] = str(GOOD)
at = AppTest.from_file(str(ROOT / "app.py"), default_timeout=60).run()
check(at, "start")
at.checkbox(key="use_news").check().run()
check(at, "use_news on")
assert at.multiselect(key="news_categories").value == ["ai", "invest"]
assert any("最近 3 天资讯" in e.label for e in at.expander), [e.label for e in at.expander]
button(at, "刷新资讯").click().run()
check(at, "刷新资讯")
assert any("个资讯源成功" in s.value for s in at.success), [s.value for s in at.success]
n_before = len(database.list_topics(100))
button(at, "生成选题").click().run()
check(at, "生成选题 with news")
assert any("参考了资讯" in s.value for s in at.success), [s.value for s in at.success]
assert len(database.list_topics(100)) > n_before
ui_news_topic = next(t for t in database.list_topics(100) if t["news_refs"])
next(r for r in at.radio if r.label == "选择一个选题").set_value(ui_news_topic["id"]).run()
check(at, "select news topic")
assert any("参考资讯" in m.value and "https://example.com/" in m.value for m in at.markdown), \
    "selected news topic must show its headlines"

at.sidebar.radio[0].set_value("草稿").run()
check(at, "草稿 page")
at.selectbox[0].set_value(did).run()
check(at, "草稿 with news")
assert any(s.value == "参考资讯" for s in at.subheader), [s.value for s in at.subheader]
assert any("https://example.com/" in m.value for m in at.markdown)
at.sidebar.radio[0].set_value("账号与浏览器").run()
check(at, "账号与浏览器")
assert any(s.value == "资讯源状态（最近一次抓取）" for s in at.subheader)

os.environ["XHS_NEWS_SOURCES"] = str(ALL_FAIL)
at = AppTest.from_file(str(ROOT / "app.py"), default_timeout=60).run()
at.checkbox(key="use_news").check().run()
check(at, "all-fail use_news on")
button(at, "刷新资讯").click().run()
check(at, "all-fail 刷新资讯")
assert any("所有资讯源都抓取失败" in w.value for w in at.warning), [w.value for w in at.warning]
n_before = len(database.list_topics(100))
button(at, "生成选题").click().run()
check(at, "all-fail 生成选题")
assert any("本次按普通方式生成选题" in w.value for w in at.warning), [w.value for w in at.warning]
assert len(database.list_topics(100)) > n_before, "topics must still be generated when every source fails"
at.sidebar.radio[0].set_value("账号与浏览器").run()
check(at, "all-fail 账号与浏览器")

os.environ["XHS_NEWS_SOURCES"] = str(bad_yaml)
at = AppTest.from_file(str(ROOT / "app.py"), default_timeout=60).run()
check(at, "broken yaml start")
next(r for r in at.radio if r.label == "选择一个选题").set_value(ui_news_topic["id"]).run()
check(at, "broken yaml news topic selected")
assert any("参考资讯" in m.value and "https://example.com/" in m.value for m in at.markdown)
at.checkbox(key="use_news").check().run()
check(at, "broken yaml use_news on")
at.sidebar.radio[0].set_value("账号与浏览器").run()
check(at, "broken yaml 账号与浏览器")
print("UI: news panel, 刷新资讯, news topics, 参考资讯 on draft, source health, all-fail warning OK")

print(f"data dir: {TMP}")
print("NEWS OK")
