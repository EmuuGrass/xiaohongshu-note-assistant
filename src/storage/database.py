"""SQLite storage. All cross-process state (UI, renderer, publisher) lives here."""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

import psutil

from src import config

DDL = """
CREATE TABLE IF NOT EXISTS topics (
  id INTEGER PRIMARY KEY AUTOINCREMENT, theme TEXT, title TEXT NOT NULL, angle TEXT, why TEXT, pillar TEXT,
  used INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, news_refs TEXT NOT NULL DEFAULT '[]');
CREATE TABLE IF NOT EXISTS drafts (
  id INTEGER PRIMARY KEY AUTOINCREMENT, topic_id INTEGER REFERENCES topics(id),
  status TEXT NOT NULL DEFAULT 'draft' CHECK (status IN
    ('draft','approved','filling','awaiting_user_confirm','published','failed','needs_login')),
  title TEXT NOT NULL, title_options TEXT NOT NULL,
  body TEXT NOT NULL, hashtags TEXT NOT NULL,
  slides TEXT NOT NULL,
  compliance TEXT NOT NULL DEFAULT '[]',
  compliance_ack INTEGER NOT NULL DEFAULT 0,
  image_paths TEXT NOT NULL DEFAULT '[]', render_warnings TEXT NOT NULL DEFAULT '[]',
  last_error TEXT, screenshot_path TEXT,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL, published_at TEXT,
  news_sources TEXT NOT NULL DEFAULT '[]',
  style TEXT,
  personal_input TEXT NOT NULL DEFAULT '{}');
CREATE TABLE IF NOT EXISTS draft_versions (
  id INTEGER PRIMARY KEY AUTOINCREMENT, draft_id INTEGER NOT NULL REFERENCES drafts(id),
  version_no INTEGER NOT NULL, note TEXT NOT NULL, feedback TEXT, scope TEXT,
  title TEXT NOT NULL, title_options TEXT NOT NULL, body TEXT NOT NULL, hashtags TEXT NOT NULL,
  slides TEXT NOT NULL, created_at TEXT NOT NULL, UNIQUE(draft_id, version_no));
CREATE TABLE IF NOT EXISTS status_history (
  id INTEGER PRIMARY KEY AUTOINCREMENT, draft_id INTEGER NOT NULL REFERENCES drafts(id),
  from_status TEXT, to_status TEXT NOT NULL, note TEXT, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS publish_jobs (
  id INTEGER PRIMARY KEY AUTOINCREMENT, draft_id INTEGER REFERENCES drafts(id),
  action TEXT NOT NULL CHECK (action IN ('login','check_login','fill')),
  pid INTEGER, status TEXT NOT NULL CHECK (status IN ('running','done','failed')),
  result TEXT, message TEXT, log_path TEXT, screenshot_path TEXT, started_at TEXT NOT NULL, finished_at TEXT);
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS news_items (
  id INTEGER PRIMARY KEY AUTOINCREMENT, source_id TEXT NOT NULL, title TEXT NOT NULL, url TEXT NOT NULL UNIQUE,
  summary TEXT NOT NULL DEFAULT '', published_at TEXT, fetched_at TEXT NOT NULL, category TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_news_items_published ON news_items(published_at);
"""

# Columns added after the first release: (table, column, declaration) for ALTER TABLE ADD COLUMN.
_MIGRATIONS = (
    ("topics", "news_refs", "TEXT NOT NULL DEFAULT '[]'"),
    ("drafts", "news_sources", "TEXT NOT NULL DEFAULT '[]'"),
    ("drafts", "style", "TEXT"),    # image style id; NULL = account default (style.default_style)
    ("drafts", "personal_input", "TEXT NOT NULL DEFAULT '{}'"),   # the author's own experience/views (JSON object)
)

_DRAFT_JSON_COLS = ("title_options", "hashtags", "slides", "compliance", "image_paths", "render_warnings",
                    "news_sources", "personal_input")


def now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def get_conn() -> sqlite3.Connection:
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(config.DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


@contextmanager
def connect() -> Iterator[sqlite3.Connection]:
    """Connection whose `with` block is one transaction (commit on success, rollback on error)."""
    conn = get_conn()
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def init_db() -> None:
    with connect() as conn:
        conn.executescript(DDL)
        for table, column, decl in _MIGRATIONS:
            cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
            if column not in cols:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")


def _dump(v: Any) -> str:
    return json.dumps(v, ensure_ascii=False)


def _to_jsonable(items: list) -> list:
    out = []
    for it in items or []:
        if hasattr(it, "model_dump"):
            out.append(it.model_dump())
        elif isinstance(it, Path):
            out.append(str(it))
        else:
            out.append(it)
    return out


def _draft_row(row: sqlite3.Row | None) -> dict | None:
    if row is None:
        return None
    d = dict(row)
    for c in _DRAFT_JSON_COLS:
        d[c] = json.loads(d[c]) if d.get(c) else []
    if not isinstance(d.get("personal_input"), dict):
        d["personal_input"] = {}
    d["compliance_ack"] = bool(d["compliance_ack"])
    return d


# ---------- topics ----------

def _topic_row(row: sqlite3.Row | None) -> dict | None:
    if row is None:
        return None
    d = dict(row)
    d["news_refs"] = json.loads(d.get("news_refs") or "[]")
    return d


def add_topics(theme: str | None, topics: list) -> list[int]:
    ids = []
    ts = now()
    with connect() as conn:
        for t in topics:
            t = t.model_dump() if hasattr(t, "model_dump") else dict(t)
            cur = conn.execute(
                "INSERT INTO topics(theme,title,angle,why,pillar,used,created_at,news_refs) "
                "VALUES (?,?,?,?,?,0,?,?)",
                (theme, t["title"], t.get("angle", ""), t.get("why", ""), t.get("pillar", ""), ts,
                 _dump(list(t.get("news_refs") or []))),
            )
            ids.append(cur.lastrowid)
    return ids


def list_topics(limit: int = 50) -> list[dict]:
    with connect() as conn:
        rows = conn.execute("SELECT * FROM topics ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [_topic_row(r) for r in rows]


def recent_titles(limit: int = 40) -> list[str]:
    """Most recent distinct titles from topics (used or not) and drafts, newest first."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT title, created_at FROM topics UNION ALL SELECT title, created_at FROM drafts "
            "ORDER BY created_at DESC LIMIT ?", (limit * 3,)).fetchall()
    out: list[str] = []
    for r in rows:
        t = (r["title"] or "").strip()
        if t and t not in out:
            out.append(t)
        if len(out) >= limit:
            break
    return out


def topic_title_exists(title: str) -> bool:
    with connect() as conn:
        row = conn.execute("SELECT 1 FROM topics WHERE title=? LIMIT 1", (title,)).fetchone()
    return row is not None


def get_topic(topic_id: int) -> dict | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM topics WHERE id=?", (topic_id,)).fetchone()
    return _topic_row(row)


def mark_topic_used(topic_id: int) -> None:
    with connect() as conn:
        conn.execute("UPDATE topics SET used=1 WHERE id=?", (topic_id,))


# ---------- drafts ----------

def create_draft(topic_id: int | None, note, body_with_disclaimer: str, issues: list,
                 news_sources: list[dict] | None = None, personal_input: dict | None = None) -> int:
    """news_sources: snapshot of the referenced news items (source, title, url, published_at, summary).

    personal_input: the author's own experience/views the note was written from (kept for revisions).
    """
    ts = now()
    with connect() as conn:
        cur = conn.execute(
            "INSERT INTO drafts(topic_id,status,title,title_options,body,hashtags,slides,compliance,"
            "created_at,updated_at,news_sources,personal_input) VALUES (?,'draft',?,?,?,?,?,?,?,?,?,?)",
            (
                topic_id,
                note.title_options[0],
                _dump(list(note.title_options)),
                body_with_disclaimer,
                _dump(list(note.hashtags)),
                _dump([s.model_dump() for s in note.slides]),
                _dump(_to_jsonable(issues)),
                ts,
                ts,
                _dump(list(news_sources or [])),
                _dump(dict(personal_input or {})),
            ),
        )
        draft_id = cur.lastrowid
        conn.execute(
            "INSERT INTO status_history(draft_id,from_status,to_status,note,created_at) VALUES (?,?,?,?,?)",
            (draft_id, None, "draft", "创建草稿", ts),
        )
    return draft_id


def get_draft(draft_id: int) -> dict | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM drafts WHERE id=?", (draft_id,)).fetchone()
    return _draft_row(row)


def list_drafts(status: str | None = None) -> list[dict]:
    with connect() as conn:
        if status:
            rows = conn.execute("SELECT * FROM drafts WHERE status=? ORDER BY id DESC", (status,)).fetchall()
        else:
            rows = conn.execute("SELECT * FROM drafts ORDER BY id DESC").fetchall()
    return [_draft_row(r) for r in rows]


def delete_draft(draft_id: int) -> bool:
    """Delete a draft with its versions and status history. Publish jobs are kept (draft_id set to NULL).

    The topic is marked unused again when no other draft was made from it. Returns False if the draft is gone.
    """
    with connect() as conn:
        row = conn.execute("SELECT topic_id FROM drafts WHERE id=?", (draft_id,)).fetchone()
        if row is None:
            return False
        conn.execute("DELETE FROM draft_versions WHERE draft_id=?", (draft_id,))
        conn.execute("DELETE FROM status_history WHERE draft_id=?", (draft_id,))
        conn.execute("UPDATE publish_jobs SET draft_id=NULL WHERE draft_id=?", (draft_id,))
        conn.execute("DELETE FROM drafts WHERE id=?", (draft_id,))
        topic_id = row["topic_id"]
        if topic_id is not None and conn.execute(
                "SELECT 1 FROM drafts WHERE topic_id=? LIMIT 1", (topic_id,)).fetchone() is None:
            conn.execute("UPDATE topics SET used=0 WHERE id=?", (topic_id,))
    return True


def update_draft_content(draft_id: int, *, title: str, body: str, hashtags: list, slides: list,
                         issues: list, title_options: list | None = None) -> bool:
    """Only allowed while status is EDITABLE. Resets compliance_ack.

    approved / failed / needs_login go back to draft (through status.apply_transition, so the
    change is recorded in status_history) and need a new approval before fill.
    When the slide text changes, the rendered images no longer match it, so image_paths and
    render_warnings are cleared and the draft must be re-rendered before approval or fill.
    """
    from src.storage.status import DRAFT, EDITABLE, FILLABLE, TransitionError, apply_transition

    ts = now()
    slides_json = _dump(_to_jsonable(slides))
    with connect() as conn:
        row = conn.execute("SELECT status, slides FROM drafts WHERE id=?", (draft_id,)).fetchone()
        if row is None or row["status"] not in EDITABLE:
            return False
        cur_status = row["status"]
        slides_changed = json.loads(row["slides"]) != json.loads(slides_json)
        cur = conn.execute(
            "UPDATE drafts SET title=?, body=?, hashtags=?, slides=?, compliance=?, compliance_ack=0, "
            "title_options=COALESCE(?, title_options), "
            "image_paths=CASE WHEN ? THEN '[]' ELSE image_paths END, "
            "render_warnings=CASE WHEN ? THEN '[]' ELSE render_warnings END, "
            "updated_at=? WHERE id=? AND status=?",
            (title, body, _dump(list(hashtags)), slides_json, _dump(_to_jsonable(issues)),
             _dump(list(title_options)) if title_options is not None else None,
             int(slides_changed), int(slides_changed), ts, draft_id, cur_status),
        )
        if cur.rowcount == 0:
            return False
        if cur_status in FILLABLE:
            try:
                apply_transition(conn, draft_id, DRAFT, "内容已修改，需重新批准")
            except TransitionError:
                conn.rollback()
                return False
    return True


_VERSION_CONTENT_COLS = ("title", "title_options", "body", "hashtags", "slides")
_VERSION_JSON_COLS = ("title_options", "hashtags", "slides")


def _version_row(row: sqlite3.Row | None) -> dict | None:
    if row is None:
        return None
    d = dict(row)
    for c in _VERSION_JSON_COLS:
        d[c] = json.loads(d[c]) if d.get(c) else []
    return d


def snapshot_draft(draft_id: int, note: str, feedback: str | None = None, scope: str | None = None,
                   only_if_changed: bool = True) -> int | None:
    """Save the draft's current title/body/hashtags/slides as the next version; returns its number.

    With only_if_changed the snapshot is skipped (None) when the newest version already holds the same
    content, so a save followed by a revision does not store duplicates.
    """
    with connect() as conn:
        cur = conn.execute("SELECT title, title_options, body, hashtags, slides FROM drafts WHERE id=?",
                           (draft_id,)).fetchone()
        if cur is None:
            return None
        last = conn.execute("SELECT * FROM draft_versions WHERE draft_id=? ORDER BY version_no DESC LIMIT 1",
                            (draft_id,)).fetchone()
        if only_if_changed and last is not None:
            same = all((json.loads(last[c]) == json.loads(cur[c])) if c in _VERSION_JSON_COLS else last[c] == cur[c]
                       for c in _VERSION_CONTENT_COLS)
            if same:
                return None
        no = (last["version_no"] if last else 0) + 1
        conn.execute(
            "INSERT INTO draft_versions(draft_id,version_no,note,feedback,scope,title,title_options,body,"
            "hashtags,slides,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (draft_id, no, note, feedback, scope, cur["title"], cur["title_options"], cur["body"],
             cur["hashtags"], cur["slides"], now()))
        return no


def list_versions(draft_id: int) -> list[dict]:
    """Versions of a draft, newest first."""
    with connect() as conn:
        rows = conn.execute("SELECT * FROM draft_versions WHERE draft_id=? ORDER BY version_no DESC",
                            (draft_id,)).fetchall()
    return [_version_row(r) for r in rows]


def get_version(draft_id: int, version_no: int) -> dict | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM draft_versions WHERE draft_id=? AND version_no=?",
                           (draft_id, version_no)).fetchone()
    return _version_row(row)


def feedback_history(draft_id: int, limit: int = 6) -> list[str]:
    """Feedback the author gave in earlier revisions of this draft, oldest first (at most `limit`)."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT feedback FROM draft_versions WHERE draft_id=? AND feedback IS NOT NULL AND feedback<>'' "
            "ORDER BY version_no DESC LIMIT ?", (draft_id, limit)).fetchall()
    return [r["feedback"] for r in reversed(rows)]


def set_draft_style(draft_id: int, style_id: str | None) -> bool:
    """Set drafts.style (None = account default). False when the draft is missing or not EDITABLE.

    Same rules as a content edit: picking a different style clears the rendered images and
    render_warnings, resets compliance_ack, and approved / failed / needs_login go back to draft.
    Picking the current style again changes nothing.
    """
    from src.storage.status import DRAFT, EDITABLE, FILLABLE, TransitionError, apply_transition

    with connect() as conn:
        row = conn.execute("SELECT status, style FROM drafts WHERE id=?", (draft_id,)).fetchone()
        if row is None or row["status"] not in EDITABLE:
            return False
        if (row["style"] or None) == (style_id or None):
            return True
        cur_status = row["status"]
        cur = conn.execute(
            "UPDATE drafts SET style=?, image_paths='[]', render_warnings='[]', compliance_ack=0, updated_at=? "
            "WHERE id=? AND status=?", (style_id or None, now(), draft_id, cur_status))
        if cur.rowcount == 0:
            return False
        if cur_status in FILLABLE:
            try:
                apply_transition(conn, draft_id, DRAFT, "图片风格已修改，需重新渲染并批准")
            except TransitionError:
                conn.rollback()
                return False
    return True


def set_compliance(draft_id: int, issues: list, reset_ack: bool = False) -> None:
    """Replace the stored issues; reset_ack also clears compliance_ack in the same transaction."""
    with connect() as conn:
        conn.execute("UPDATE drafts SET compliance=?, compliance_ack=CASE WHEN ? THEN 0 ELSE compliance_ack END, "
                     "updated_at=? WHERE id=?", (_dump(_to_jsonable(issues)), int(reset_ack), now(), draft_id))


def set_ack(draft_id: int, ack: bool) -> None:
    with connect() as conn:
        conn.execute("UPDATE drafts SET compliance_ack=?, updated_at=? WHERE id=?",
                     (1 if ack else 0, now(), draft_id))


def set_images(draft_id: int, paths: list, warnings: list) -> None:
    with connect() as conn:
        conn.execute("UPDATE drafts SET image_paths=?, render_warnings=?, updated_at=? WHERE id=?",
                     (_dump([str(p) for p in paths]), _dump(_to_jsonable(warnings)), now(), draft_id))


def set_error(draft_id: int, message: str | None, screenshot_path: str | Path | None = None) -> None:
    with connect() as conn:
        if screenshot_path is not None:
            conn.execute("UPDATE drafts SET last_error=?, screenshot_path=?, updated_at=? WHERE id=?",
                         (message, str(screenshot_path), now(), draft_id))
        else:
            conn.execute("UPDATE drafts SET last_error=?, updated_at=? WHERE id=?", (message, now(), draft_id))


def set_screenshot(draft_id: int, screenshot_path: str | Path) -> None:
    with connect() as conn:
        conn.execute("UPDATE drafts SET screenshot_path=?, updated_at=? WHERE id=?",
                     (str(screenshot_path), now(), draft_id))


def status_history(draft_id: int) -> list[dict]:
    with connect() as conn:
        rows = conn.execute("SELECT * FROM status_history WHERE draft_id=? ORDER BY id", (draft_id,)).fetchall()
    return [dict(r) for r in rows]


# ---------- publish jobs ----------

def create_job(action: str, draft_id: int | None, pid: int | None = None, log_path: str | None = None) -> int:
    with connect() as conn:
        cur = conn.execute(
            "INSERT INTO publish_jobs(draft_id,action,pid,status,log_path,started_at) VALUES (?,?,?,'running',?,?)",
            (draft_id, action, pid, log_path, now()),
        )
        return cur.lastrowid


def set_job_pid(job_id: int, pid: int) -> None:
    with connect() as conn:
        conn.execute("UPDATE publish_jobs SET pid=? WHERE id=?", (pid, job_id))


def finish_job(job_id: int, status: str, result: str | None, message: str | None,
               screenshot_path: str | Path | None = None) -> None:
    with connect() as conn:
        conn.execute(
            "UPDATE publish_jobs SET status=?, result=?, message=?, screenshot_path=COALESCE(?, screenshot_path), "
            "finished_at=? WHERE id=?",
            (status, result, message, str(screenshot_path) if screenshot_path else None, now(), job_id),
        )


def get_job(job_id: int) -> dict | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM publish_jobs WHERE id=?", (job_id,)).fetchone()
    return dict(row) if row else None


def get_running_job() -> dict | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM publish_jobs WHERE status='running' ORDER BY id DESC LIMIT 1").fetchone()
    return dict(row) if row else None


def latest_job(draft_id: int | None = None) -> dict | None:
    with connect() as conn:
        if draft_id is None:
            row = conn.execute("SELECT * FROM publish_jobs ORDER BY id DESC LIMIT 1").fetchone()
        else:
            row = conn.execute("SELECT * FROM publish_jobs WHERE draft_id=? ORDER BY id DESC LIMIT 1",
                               (draft_id,)).fetchone()
    return dict(row) if row else None


def reap_stale_jobs() -> int:
    """Mark running jobs whose PID is dead as failed. Never uses os.kill (it terminates on Windows)."""
    from src.storage.status import FAILED, FILLING

    reaped = 0
    with connect() as conn:
        rows = conn.execute("SELECT * FROM publish_jobs WHERE status='running'").fetchall()
        for r in rows:
            pid = r["pid"]
            if pid and psutil.pid_exists(pid):
                continue
            ts = now()
            conn.execute(
                "UPDATE publish_jobs SET status='failed', result=COALESCE(result,'failed'), message=?, "
                "finished_at=? WHERE id=? AND status='running'",
                ("进程已退出", ts, r["id"]),
            )
            reaped += 1
            if r["action"] == "fill" and r["draft_id"] is not None:
                cur = conn.execute(
                    "UPDATE drafts SET status=?, last_error=?, updated_at=? WHERE id=? AND status=?",
                    (FAILED, "填写进程已退出", ts, r["draft_id"], FILLING),
                )
                if cur.rowcount:
                    conn.execute(
                        "INSERT INTO status_history(draft_id,from_status,to_status,note,created_at) "
                        "VALUES (?,?,?,?,?)",
                        (r["draft_id"], FILLING, FAILED, "填写进程已退出", ts),
                    )
    return reaped


# ---------- news ----------

def upsert_news_items(items: list, fetched_at: str) -> None:
    """Insert items (NewsItem or dict); an existing URL keeps its id and published_at."""
    with connect() as conn:
        for it in items:
            d = it if isinstance(it, dict) else it.__dict__
            pub = d.get("published_at")
            if isinstance(pub, datetime):
                pub = pub.isoformat(timespec="seconds")
            conn.execute(
                "INSERT INTO news_items(source_id,title,url,summary,published_at,fetched_at,category) "
                "VALUES (?,?,?,?,?,?,?) ON CONFLICT(url) DO UPDATE SET title=excluded.title, "
                "summary=excluded.summary, fetched_at=excluded.fetched_at, "
                "published_at=COALESCE(news_items.published_at, excluded.published_at)",
                (d["source_id"], d["title"], d["url"], d.get("summary") or "", pub, fetched_at, d["category"]),
            )


def news_items_since(source_ids: list[str], since: str) -> list[dict]:
    """Dated items of the given sources published at or after `since`, newest first."""
    if not source_ids:
        return []
    marks = ",".join("?" * len(source_ids))
    with connect() as conn:
        rows = conn.execute(
            f"SELECT * FROM news_items WHERE source_id IN ({marks}) AND published_at IS NOT NULL "
            "AND published_at >= ? ORDER BY published_at DESC, id DESC", (*source_ids, since)).fetchall()
    return [dict(r) for r in rows]


def get_news_items(ids: list[int]) -> list[dict]:
    """Items by id, in the order of `ids` (missing ids are skipped)."""
    ids = [int(i) for i in ids or []]
    if not ids:
        return []
    marks = ",".join("?" * len(ids))
    with connect() as conn:
        rows = conn.execute(f"SELECT * FROM news_items WHERE id IN ({marks})", ids).fetchall()
    by_id = {r["id"]: dict(r) for r in rows}
    return [by_id[i] for i in ids if i in by_id]


# ---------- kv ----------

def kv_get(key: str, default: str | None = None) -> str | None:
    with connect() as conn:
        row = conn.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def kv_set(key: str, value: str) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO kv(key,value,updated_at) VALUES (?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (key, value, now()),
        )
