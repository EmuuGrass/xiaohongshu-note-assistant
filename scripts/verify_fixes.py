"""Checks for the code-walkthrough fixes C1-C4 and the drafts.style migration. Prints FIXES OK.

Mock mode, temp data dir. The publisher is called in-process with open_context patched to fail,
so no browser is ever opened and the real browser profile is never touched.
"""
import contextlib
import io
import logging
import os
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

FAKE_KEY = "sk-fakefakefakefake1234"
OTHER_SK = "sk-ABCDEFGHIJKLMNOPqrstuvwx9876"
# Must be set before any src import: config.py reads XHS_DATA_DIR at import time, and an existing
# DEEPSEEK_API_KEY is not overridden by .env, so the real key is never loaded into this process.
os.environ["LLM_MOCK"] = "1"
os.environ.pop("LLM_MOCK_MALFORMED", None)
os.environ["DEEPSEEK_API_KEY"] = FAKE_KEY
TMP = Path(tempfile.mkdtemp(prefix="xhs_verify_fixes_"))
os.environ["XHS_DATA_DIR"] = str(TMP)

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)

from PIL import Image  # noqa: E402

from src import config  # noqa: E402
from src.content import pipeline  # noqa: E402
from src.content.reviewer import unacked_errors  # noqa: E402
from src.content.schemas import Issue  # noqa: E402
from src.logging_setup import RedactingFormatter, RedactSecretsFilter, redact  # noqa: E402
from src.storage import database  # noqa: E402
from src.storage.status import APPROVED, DRAFT, FAILED, FILLING, NEEDS_LOGIN, transition  # noqa: E402

assert config.DATA_DIR == TMP.resolve(), config.DATA_DIR
config.ensure_dirs()
database.init_db()
topics = pipeline.generate_topics(None, 8)
_topic_i = iter(t["id"] for t in topics)


def approved_draft() -> int:
    """A mock draft with placeholder images, approved (no compliance errors)."""
    did = pipeline.create_draft_from_topic(next(_topic_i))
    img_dir = config.IMAGES_DIR / str(did)
    img_dir.mkdir(parents=True, exist_ok=True)
    paths = []
    for i in range(2):
        p = img_dir / f"{i + 1:02d}_card.png"
        Image.new("RGB", (108, 144), "white").save(p)
        paths.append(p)
    database.set_images(did, paths, [])
    pipeline.approve(did)
    assert database.get_draft(did)["status"] == APPROVED
    return did


ERROR = Issue(rule_id="guarantee", severity="error", field="body", message="承诺收益用语「保本」", excerpt="保本")

# ---------- C1: CLI fill refuses unacknowledged compliance errors before touching the browser ----------
from src.publisher import xhs_publisher  # noqa: E402


@contextlib.contextmanager
def _no_browser(*a, **k):
    raise AssertionError("open_context must not be called")
    yield  # pragma: no cover


xhs_publisher.open_context = _no_browser
did = approved_draft()
database.set_compliance(did, [ERROR])
database.set_ack(did, False)
out = io.StringIO()
with contextlib.redirect_stdout(out):
    code = xhs_publisher.fill_draft(did)
assert code == 2, code
d = database.get_draft(did)
assert d["status"] == APPROVED, d["status"]
job = database.latest_job(did)
assert job["result"] == "compliance_unacked" and job["status"] == "failed" and "合规错误" in job["message"], job
assert "合规错误" in out.getvalue() and "拒绝填写" in out.getvalue(), out.getvalue()
assert [h["to_status"] for h in database.status_history(did)][-1] == APPROVED, "status must not change"
database.set_ack(did, True)
assert unacked_errors(database.get_draft(did)) == [], "ticked ack passes the gate"
assert len(unacked_errors({"compliance": [ERROR.model_dump()], "compliance_ack": False})) == 1
print(f"C1: fill #{did} with unacked error -> exit 2, job {job['result']}: {job['message']}; ack=1 passes the gate")

# ---------- C2: edits / style changes in failed or needs_login go back to draft ----------
for end in (FAILED, NEEDS_LOGIN):
    for how in ("save_edits", "set_draft_style"):
        did = approved_draft()
        transition(did, FILLING, "verify")
        transition(did, end, "verify")
        database.set_ack(did, True)
        d = database.get_draft(did)
        if how == "save_edits":
            pipeline.save_edits(did, d["title"] + "!", d["body"], d["hashtags"], d["slides"])
        else:
            assert pipeline.set_draft_style(did, "morandi") is True
        d = database.get_draft(did)
        assert d["status"] == DRAFT and d["compliance_ack"] is False, (end, how, d["status"], d["compliance_ack"])
        last = database.status_history(did)[-1]
        assert (last["from_status"], last["to_status"]) == (end, DRAFT), last
        if how == "set_draft_style":
            assert d["image_paths"] == [] and d["style"] == "morandi"
        print(f"C2: {end} + {how} -> draft, ack reset, history {last['from_status']}->{last['to_status']} "
              f"「{last['note']}」")

# ---------- C3: recheck with new errors clears the ack and un-approves ----------
did = approved_draft()
database.set_ack(did, True)
with database.connect() as conn:   # content now contains a guarantee phrase that was never reviewed
    conn.execute("UPDATE drafts SET body = body || ? WHERE id=?", ("\n这个方法保本稳赚", did))
res = pipeline.recheck(did)
assert res.new_errors and res.ack_reset and res.status_reset, res
d = database.get_draft(did)
assert d["status"] == DRAFT and d["compliance_ack"] is False, (d["status"], d["compliance_ack"])
assert database.status_history(did)[-1]["note"] == "合规复查发现新错误，需重新确认"
print(f"C3: new rule errors {[(i.rule_id, i.excerpt) for i in res.new_errors]} -> ack reset, back to draft")

database.set_ack(did, True)
pipeline.approve(did)
same = pipeline.recheck(did)
assert not same.new_errors and not same.ack_reset and not same.status_reset, same
d = database.get_draft(did)
assert d["status"] == APPROVED and d["compliance_ack"] is True, "recheck without new errors keeps ack and status"
print("C3: recheck with the same errors keeps ack=1 and status approved")

_orig_review = pipeline.review


def _review_with_llm_error(*a, use_llm=False, **k):
    issues = _orig_review(*a, use_llm=False, **k)
    if use_llm:
        issues.append(Issue(rule_id="llm_review", severity="error", field="body", message="LLM：疑似暗示收益",
                            excerpt="慢慢来，比较快"))
    return issues


pipeline.review = _review_with_llm_error
try:
    llm = pipeline.recheck(did, use_llm=True)
finally:
    pipeline.review = _orig_review
assert [i.rule_id for i in llm.new_errors] == ["llm_review"] and llm.ack_reset and llm.status_reset, llm
assert database.get_draft(did)["status"] == DRAFT
print("C3: LLM recheck adding an error -> ack reset, back to draft")

# ---------- C4: tracebacks are redacted ----------
buf = io.StringIO()
h = logging.StreamHandler(buf)
h.setFormatter(RedactingFormatter("%(levelname)s %(message)s"))
h.addFilter(RedactSecretsFilter())
lg = logging.getLogger("verify_fixes.redact")
lg.propagate = False
lg.addHandler(h)
try:
    raise RuntimeError(f"auth failed for key {FAKE_KEY} (also {OTHER_SK})")
except RuntimeError:
    lg.exception("call failed with %s", FAKE_KEY)
text = buf.getvalue()
assert "Traceback" in text and "RuntimeError" in text, text
assert FAKE_KEY not in text and OTHER_SK not in text and text.count("***") >= 3, text

plain = io.StringIO()   # the old setup (filter only) leaks the traceback: proves the test is meaningful
h2 = logging.StreamHandler(plain)
h2.setFormatter(logging.Formatter("%(message)s"))
h2.addFilter(RedactSecretsFilter())
lg2 = logging.getLogger("verify_fixes.plain")
lg2.propagate = False
lg2.addHandler(h2)
try:
    raise RuntimeError(f"auth failed for key {FAKE_KEY}")
except RuntimeError:
    lg2.exception("x")
assert FAKE_KEY in plain.getvalue(), "sanity: a plain Formatter does not redact tracebacks"
assert redact(f"a {FAKE_KEY} b") == "a *** b"

out = io.StringIO()
with contextlib.redirect_stdout(out):
    xhs_publisher._say(f"错误：{OTHER_SK}")
assert OTHER_SK not in out.getvalue() and "***" in out.getvalue()

code = ("import os; from src.logging_setup import setup_logging; setup_logging('verify', 'verify_fixes.log'); "
        "raise RuntimeError('boom ' + os.environ['DEEPSEEK_API_KEY'])")
proc = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, encoding="utf-8",
                      errors="replace", env={**os.environ, "PYTHONIOENCODING": "utf-8"}, timeout=60)
assert proc.returncode != 0 and "RuntimeError: boom ***" in proc.stderr, proc.stderr
assert FAKE_KEY not in proc.stderr and FAKE_KEY not in proc.stdout, proc.stderr
print("C4: log.exception traceback, publisher output and an uncaught exception in a subprocess are redacted")

# ---------- migration: an old drafts table gains `style` and keeps its rows ----------
legacy = TMP / "legacy.db"
with sqlite3.connect(legacy) as conn:
    conn.executescript(
        "CREATE TABLE drafts (id INTEGER PRIMARY KEY AUTOINCREMENT, topic_id INTEGER, status TEXT NOT NULL,"
        " title TEXT NOT NULL, title_options TEXT NOT NULL, body TEXT NOT NULL, hashtags TEXT NOT NULL,"
        " slides TEXT NOT NULL, compliance TEXT NOT NULL DEFAULT '[]', compliance_ack INTEGER NOT NULL DEFAULT 0,"
        " image_paths TEXT NOT NULL DEFAULT '[]', render_warnings TEXT NOT NULL DEFAULT '[]', last_error TEXT,"
        " screenshot_path TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, published_at TEXT,"
        " news_sources TEXT NOT NULL DEFAULT '[]');"
        "INSERT INTO drafts(topic_id,status,title,title_options,body,hashtags,slides,created_at,updated_at)"
        " VALUES (NULL,'approved','老草稿','[]','正文','[]','[]','2026-01-01','2026-01-01');")
real_db = config.DB_PATH
config.DB_PATH = legacy
try:
    database.init_db()
    database.init_db()   # idempotent
    with sqlite3.connect(legacy) as conn:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(drafts)")]
    assert "style" in cols, cols
    old = database.get_draft(1)
    assert old["title"] == "老草稿" and old["status"] == "approved" and old["style"] is None, old
finally:
    config.DB_PATH = real_db
print("migration: drafts.style added (NULL = account default), existing rows kept")

print(f"data dir: {TMP}")
print("FIXES OK")
