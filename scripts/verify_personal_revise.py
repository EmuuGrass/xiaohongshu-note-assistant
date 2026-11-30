"""Checks for the real-experience input and the revise-from-feedback feature. Prints PERSONAL OK.

Mock mode, temp data dir, no browser. Real DeepSeek is never called.
"""
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

os.environ["LLM_MOCK"] = "1"
os.environ.pop("LLM_MOCK_MALFORMED", None)
os.environ["DEEPSEEK_API_KEY"] = "sk-fakefakefakefake1234"
TMP = Path(tempfile.mkdtemp(prefix="xhs_verify_personal_"))
os.environ["XHS_DATA_DIR"] = str(TMP)

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)

from PIL import Image  # noqa: E402

from src import config  # noqa: E402
from src.config import load_account  # noqa: E402
from src.content import pipeline, prompts  # noqa: E402
from src.content.pipeline import PipelineError  # noqa: E402
from src.content.reviser import PRESET_FEEDBACK, ReviseError, merge_revision  # noqa: E402
from src.content.schemas import NoteContent, PersonalInput, Topic  # noqa: E402
from src.llm.deepseek_client import DeepSeekClient  # noqa: E402
from src.storage import database  # noqa: E402
from src.storage.status import APPROVED, AWAITING, DRAFT, FAILED, FILLING, transition  # noqa: E402

assert config.DATA_DIR == TMP.resolve(), config.DATA_DIR
config.ensure_dirs()
database.init_db()
account = load_account()

# Record every prompt that reaches the (mock) model.
CALLS: list[tuple[str, str, str]] = []
_orig = DeepSeekClient.chat_json


def _spy(self, system, user, **kw):
    CALLS.append((kw["kind"], system, user))
    return _orig(self, system, user, **kw)


DeepSeekClient.chat_json = _spy

topics = pipeline.generate_topics(None, 8)
_tid = iter(t["id"] for t in topics)
TOPIC = Topic(title="用AI读懂财报", angle="把AI当阅读助手", why="新手看不懂", pillar="AI工具实操")

EXPERIENCE = "第一次用AI读财报，它把营收和净利润搞混了，我没核对就信了"
OPINION = "我不太建议新手一上来就用AI选基金"
UNSURE = "AI总结的研报到底能信几成，我还在观察"
RECENT = "上次评论区有人问我怎么核对数据"

# ---------- prompts ----------
sys_plain, user_plain = prompts.note_prompt(account, TOPIC)
assert "不要编造任何个人亲身经历" in sys_plain, "no-fabrication rule must always be in the note prompt"
assert "我的真实素材" not in user_plain and "作者提供了自己的真实经历" not in sys_plain

personal = PersonalInput(experience=EXPERIENCE, opinion=OPINION, uncertainty=UNSURE, recent=RECENT, mention_ai=True)
sys_p, user_p = prompts.note_prompt(account, TOPIC, None, personal)
assert "作者提供了自己的真实经历" in sys_p and "不要添加作者没写的细节" in sys_p
assert "自然地加一句说明" in sys_p, "mention_ai rule"
for label, text in (("我的经历", EXPERIENCE), ("我的观点", OPINION), ("我还不确定的地方", UNSURE), ("最近相关的事", RECENT)):
    assert f"【{label}】{text}" in user_p, label
assert "【说明】" in user_p
only_ai = PersonalInput(mention_ai=True)
sys_a, user_a = prompts.note_prompt(account, TOPIC, None, only_ai)
assert "不要编造任何个人亲身经历" in sys_a and "作者提供了自己的真实经历" not in sys_a, "AI-only must not unlock first person"
assert PersonalInput().is_empty() and not only_ai.has_material()
print("prompts: fabrication ban always present; personal material and AI note only when given")

# ---------- hints ----------
qs = pipeline.suggest_prompts(next(_tid))
assert 3 <= len(qs) <= 5 and all(q.endswith(("？", "?")) for q in qs), qs
assert CALLS[-1][0] == "hints"
print(f"hints: {len(qs)} questions")

# ---------- draft with and without personal input ----------
did_plain = pipeline.create_draft_from_topic(next(_tid))
d0 = database.get_draft(did_plain)
assert d0["personal_input"] == {} and "我的真实素材" not in CALLS[-1][2]
assert [v["note"] for v in database.list_versions(did_plain)] == ["初稿"]

did = pipeline.create_draft_from_topic(next(_tid), personal=personal)
d = database.get_draft(did)
assert d["personal_input"]["experience"] == EXPERIENCE and d["personal_input"]["mention_ai"] is True, d["personal_input"]
assert EXPERIENCE in d["body"] and OPINION in d["body"] and UNSURE in d["body"], "material must reach the body"
assert "先让AI帮我整理" in d["body"]
assert d["body"].count(account.disclaimer) == 1
assert pipeline._as_personal({"experience": "", "opinion": "  "}) is None, "blank input counts as none"
print("create_draft: personal material woven into the body and stored on the draft")

# ---------- revise: scopes ----------
def put_images(draft_id: int) -> None:
    img_dir = config.IMAGES_DIR / str(draft_id)
    img_dir.mkdir(parents=True, exist_ok=True)
    paths = []
    for i in range(2):
        p = img_dir / f"{i + 1:02d}_card.png"
        Image.new("RGB", (108, 144), "white").save(p)
        paths.append(p)
    database.set_images(draft_id, paths, [])


def snap(draft_id: int) -> dict:
    x = database.get_draft(draft_id)
    return {k: x[k] for k in ("title", "title_options", "body", "hashtags", "slides")}


put_images(did)
before = snap(did)
n_before = len(database.list_versions(did))

# title only
res = pipeline.revise_draft(did, "标题更吸引人", "title")
after = snap(did)
assert after["title"].endswith("（改）") and after["title_options"][0] == after["title"], after["title"]
assert after["body"] == before["body"] and after["hashtags"] == before["hashtags"] and after["slides"] == before["slides"]
assert database.get_draft(did)["image_paths"], "title-only change keeps the images"
assert not res.slides_changed
kind, system, user = CALLS[-1]
assert kind == "revise" and "标题更吸引人" in user and "只修改标题" in user
assert "作者提供了自己的真实经历" in system and f"【我的经历】{EXPERIENCE}" in user, "personal material stays in the revise prompt"
assert account.disclaimer not in user.split("当前内容（JSON）：")[1].split("修改范围")[0], "disclaimer is not sent as content"
versions = database.list_versions(did)
assert [v["note"] for v in versions] == ["AI修改（标题）", "初稿"], [v["note"] for v in versions]
assert len(versions) == n_before + 1, "no 修改前 snapshot when nothing was edited by hand since the last version"
assert versions[0]["feedback"] == "标题更吸引人" and versions[0]["scope"] == "title"

# a manual edit before the next revision is kept as its own version
cur = database.get_draft(did)
edited_body = cur["body"].replace("很多朋友说想学投资", "我身边很多朋友说想学投资")
assert edited_body != cur["body"]
pipeline.save_edits(did, cur["title"], edited_body, cur["hashtags"], cur["slides"])
before = snap(did)
n_before = len(database.list_versions(did))
pipeline.revise_draft(did, "少用emoji", "title")
notes = [v["note"] for v in database.list_versions(did)]
assert notes[:2] == ["AI修改（标题）", "修改前（含手动修改）"], notes
assert database.get_version(did, len(notes) - 1)["body"] == edited_body, "the manual edit is stored in the version"

# body only
before = snap(did)
res = pipeline.revise_draft(did, "换个开头\n少用emoji", "body")
after = snap(did)
assert "【已按意见修改：换个开头" in after["body"], after["body"][-60:]
assert after["body"].count(account.disclaimer) == 1
assert after["title"] == before["title"] and after["title_options"] == before["title_options"]
assert after["hashtags"] == before["hashtags"] and after["slides"] == before["slides"], "body scope must keep tags and slides"
assert "之前提过的意见" in CALLS[-1][2] and "标题更吸引人" in CALLS[-1][2], "earlier feedback is sent along"

# one slide
before = snap(did)
res = pipeline.revise_draft(did, "第三张太空，加个例子", "slide", slide_index=2)
after = snap(did)
assert res.slides_changed and database.get_draft(did)["image_paths"] == [], "slide text change clears the images"
assert after["slides"][2]["heading"].endswith("·改")
for i, (a, b) in enumerate(zip(after["slides"], before["slides"])):
    if i != 2:
        assert a == b, f"slide {i} must stay unchanged"
assert after["slides"][2]["template"] == before["slides"][2]["template"]
assert after["body"] == before["body"] and after["title"] == before["title"]
assert "只修改第3张图片" in CALLS[-1][2]

# all slides, then everything
put_images(did)
before = snap(did)
pipeline.revise_draft(did, "再口语一点", "slides")
after = snap(did)
assert all(s["heading"].endswith("·改") for s in after["slides"]) and after["body"] == before["body"]
before = snap(did)
pipeline.revise_draft(did, "整体精炼", "all")
after = snap(did)
assert after["body"] != before["body"] and after["hashtags"] != before["hashtags"] and after["title"] != before["title"]
hist = database.feedback_history(did)
assert hist[-1] == "整体精炼" and len(hist) == 6, hist
print("revise: title / body / one slide / all slides / all each change only their own part; feedback history sent")

# ---------- revise: review and status ----------
database.set_images(did, [config.IMAGES_DIR / str(did) / "01_card.png"], [])
put_images(did)
transition(did, APPROVED, "verify")
database.set_ack(did, True)
res = pipeline.revise_draft(did, "少用emoji", "body")
d = database.get_draft(did)
assert d["status"] == DRAFT and res.status_reset, "an approved draft goes back to draft after a revision"
assert d["compliance_ack"] is False, "acknowledgement is cleared"
assert any(h["to_status"] == DRAFT for h in database.status_history(did))
for s in (APPROVED, FILLING, FAILED):
    transition(did, s, "verify")
pipeline.revise_draft(did, "更短", "body")
assert database.get_draft(did)["status"] == DRAFT, "a failed draft goes back to draft too"
print("revise: compliance re-run, ack cleared, approved/failed drafts go back to draft")

# ---------- revise: refusals ----------
for bad, scope, idx in (("", "body", None), ("   ", "body", None)):
    try:
        pipeline.revise_draft(did, bad, scope, idx)
        raise AssertionError("empty feedback must be refused")
    except PipelineError:
        pass
try:
    pipeline.revise_draft(did, "改一下", "slide", slide_index=99)
    raise AssertionError("bad slide index must be refused")
except PipelineError:
    pass
transition(did, APPROVED, "verify")
transition(did, FILLING, "verify")
transition(did, AWAITING, "verify")
calls_before = len(CALLS)
try:
    pipeline.revise_draft(did, "改一下", "body")
    raise AssertionError("awaiting_user_confirm draft must be read-only")
except PipelineError:
    pass
try:
    pipeline.restore_version(did, 1)
    raise AssertionError("awaiting_user_confirm draft must not be restored")
except PipelineError:
    pass
assert len(CALLS) == calls_before, "no model call for a refused revision"
print("revise: empty feedback, bad slide, read-only status are refused without a model call")

# ---------- merge_revision unit checks ----------
note = NoteContent.model_validate_json(__import__("src.llm.mock", fromlist=["x"]).mock_response("note", ""))
cur = {"title": "旧标题", "title_options": ["旧标题", "b", "c"], "body": "旧正文", "hashtags": ["a", "b", "c"],
       "slides": [s.model_dump() for s in note.slides]}
try:
    short = NoteContent.model_validate({**note.model_dump(), "slides": [s.model_dump() for s in note.slides[:-1]] + [
        note.slides[-1].model_dump()]})
    cur_short = {**cur, "slides": cur["slides"][:-2] + cur["slides"][-1:]}
    merge_revision(cur_short, short, "slide", 1)
    raise AssertionError("a changed slide count must be refused for a single-slide revision")
except ReviseError:
    pass
try:
    merge_revision(cur, note, "bogus")
    raise AssertionError("unknown scope must be refused")
except ReviseError:
    pass
m = merge_revision(cur, note, "slide", 1)
assert m["title"] == "旧标题" and m["body"] == "旧正文" and m["slides"][1] == {**note.slides[1].model_dump()}
print("merge_revision: unknown scope and changed slide count refused")

# ---------- versions: diff and restore ----------
from src.content.reviser import diff_versions, version_text  # noqa: E402

versions = database.list_versions(did)
v1 = database.get_version(did, 1)
assert v1["note"] == "初稿"
cur_d = database.get_draft(did)
diff = diff_versions(version_text(v1["title"], v1["body"], v1["hashtags"], v1["slides"]),
                     version_text(cur_d["title"], cur_d["body"], cur_d["hashtags"], cur_d["slides"]))
assert diff.startswith("--- 所选版本") and "+标题：" in diff and "-标题：" in diff, diff[:200]

transition(did, APPROVED, "verify")        # awaiting -> approved ("未发布，重置")
n = len(database.list_versions(did))
res = pipeline.restore_version(did, 1)
d = database.get_draft(did)
assert d["title"] == v1["title"] and d["slides"] == v1["slides"] and d["hashtags"] == v1["hashtags"]
assert d["body"].count(account.disclaimer) == 1 and d["title_options"] == v1["title_options"]
assert d["status"] == DRAFT and res.status_reset and d["compliance_ack"] is False
assert res.slides_changed and d["image_paths"] == [], "restored slide text means the old images no longer match"
notes = [v["note"] for v in database.list_versions(did)]
assert len(notes) == n + 1 and notes[0] == "恢复自版本 1", notes
# a manual edit made before restoring is saved first
cur_d = database.get_draft(did)
database.update_draft_content(did, title=cur_d["title"], body=cur_d["body"] + "\n手改一行", hashtags=cur_d["hashtags"],
                              slides=cur_d["slides"], issues=[])
pipeline.restore_version(did, 2)
notes = [v["note"] for v in database.list_versions(did)]
assert notes[0] == "恢复自版本 2" and notes[1] == "恢复前（含手动修改）", notes
try:
    pipeline.restore_version(did, 999)
    raise AssertionError("missing version must be refused")
except PipelineError:
    pass
assert PRESET_FEEDBACK and all(PRESET_FEEDBACK.values())
print("versions: diff text, restore (current content saved first), status and ack reset")

# ---------- UI (Streamlit AppTest) ----------
from streamlit.testing.v1 import AppTest  # noqa: E402


def no_exc(at: AppTest, where: str) -> None:
    assert not at.exception, f"{where}: {[e.value for e in at.exception]}"


def by_label(items, label: str):
    found = [x for x in items if x.label == label]
    assert found, f"{label!r} not in {[x.label for x in items]}"
    return found[0]


at = AppTest.from_file(str(ROOT / "app.py"), default_timeout=120).run()
no_exc(at, "start")
at.sidebar.radio[0].set_value("选题").run()
no_exc(at, "选题")
toggle = by_label(at.checkbox, "加入我的真实经历或看法")
assert toggle.value is False, "the personal-input switch is off by default"
assert not [t for t in at.text_area if t.label == "我的经历"], "no personal fields while the switch is off"

# generate with the switch off: plain note, nothing stored
topic_id = database.list_topics(1)[0]["id"]
toggle = by_label(at.checkbox, "加入我的真实经历或看法")
toggle.check().run()
no_exc(at, "personal on")
for label in ("我的经历", "我的观点", "我还不确定的地方", "最近相关的事"):
    by_label(at.text_area, label)
by_label(at.checkbox, "在正文里说明这篇先用AI整理、我再核对改写")
by_label(at.button, "根据这个选题给我提示").click().run()
no_exc(at, "hints")
assert any("可以想想这几个问题" in m.value for m in at.markdown), "hint questions are shown"
by_label(at.text_area, "我的经历").set_value(EXPERIENCE).run()
n_drafts = len(database.list_drafts())
by_label(at.button, "用此选题生成笔记").click().run()
no_exc(at, "generate with personal input")
assert len(database.list_drafts()) == n_drafts + 1
ui_did = database.list_drafts()[0]["id"]
ui_d = database.get_draft(ui_did)
assert ui_d["personal_input"].get("experience") == EXPERIENCE and EXPERIENCE in ui_d["body"], ui_d["personal_input"]
assert ui_d["image_paths"], "the draft was rendered after generation"

# draft page: revise panel and version history
assert at.sidebar.radio[0].value == "草稿", at.sidebar.radio[0].value
no_exc(at, "草稿")
assert any(s.value == "让 AI 修改" for s in at.subheader), [s.value for s in at.subheader]
go = by_label(at.button, "让 AI 修改")
assert go.disabled, "no feedback yet"
assert any(e.label.startswith("版本历史") for e in at.expander)
assert any(e.label == "我提供的真实素材" for e in at.expander), "the draft page shows the author's material"
by_label(at.multiselect, "常用意见（可多选）").set_value(["更口语"]).run()
by_label(at.text_area, "我的意见").set_value("开头换成一个具体场景").run()
go = by_label(at.button, "让 AI 修改")
assert not go.disabled
go.click().run()
no_exc(at, "revise from UI")
ui_d2 = database.get_draft(ui_did)
assert "【已按意见修改：" in ui_d2["body"] and EXPERIENCE in ui_d2["body"], "revised, and the author's experience kept"
assert [v["note"] for v in database.list_versions(ui_did)][0].startswith("AI修改（全部）")
assert any("已按意见修改" in s.value for s in at.success), [s.value for s in at.success]
assert ui_d2["image_paths"] == [], "all-scope revision changed the slides, so the images were cleared"

# unsaved manual edit blocks the AI revision
by_label(at.text_input, "标题").set_value(ui_d2["title"] + "X").run()
assert by_label(at.button, "让 AI 修改").disabled, "unsaved edit disables the revise button"
assert any("还没保存" in w.value for w in at.warning)
by_label(at.text_input, "标题").set_value(ui_d2["title"]).run()

# restore from the UI
by_label(at.selectbox, "选择版本").set_value(1).run()
no_exc(at, "pick V1")
assert any("恢复到这个版本后的内容" in c.value for c in at.caption), "diff caption shown for a differing version"
by_label(at.button, "恢复到 V1").click().run()
no_exc(at, "restore from UI")
ui_d3 = database.get_draft(ui_did)
assert "【已按意见修改：" not in ui_d3["body"] and EXPERIENCE in ui_d3["body"]
assert database.list_versions(ui_did)[0]["note"] == "恢复自版本 1"
print("UI: personal-input switch/fields/hints, revise panel, dirty guard, version restore")

# ---------- migration: an old database gains personal_input and draft_versions ----------
legacy = TMP / "legacy.db"
with sqlite3.connect(legacy) as conn:
    conn.executescript(
        "CREATE TABLE drafts (id INTEGER PRIMARY KEY AUTOINCREMENT, topic_id INTEGER, status TEXT NOT NULL,"
        " title TEXT NOT NULL, title_options TEXT NOT NULL, body TEXT NOT NULL, hashtags TEXT NOT NULL,"
        " slides TEXT NOT NULL, compliance TEXT NOT NULL DEFAULT '[]', compliance_ack INTEGER NOT NULL DEFAULT 0,"
        " image_paths TEXT NOT NULL DEFAULT '[]', render_warnings TEXT NOT NULL DEFAULT '[]', last_error TEXT,"
        " screenshot_path TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, published_at TEXT,"
        " news_sources TEXT NOT NULL DEFAULT '[]', style TEXT);"
        "INSERT INTO drafts(topic_id,status,title,title_options,body,hashtags,slides,created_at,updated_at)"
        " VALUES (NULL,'approved','老草稿','[\"老草稿\"]','正文','[]','[]','2026-01-01','2026-01-01');")
real_db = config.DB_PATH
config.DB_PATH = legacy
try:
    database.init_db()
    database.init_db()
    with sqlite3.connect(legacy) as conn:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(drafts)")]
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "personal_input" in cols and "draft_versions" in tables, (cols, tables)
    old = database.get_draft(1)
    assert old["personal_input"] == {} and old["title"] == "老草稿" and old["status"] == "approved", old
    assert database.snapshot_draft(1, "x") == 1 and database.snapshot_draft(1, "x") is None, "duplicate snapshot skipped"
finally:
    config.DB_PATH = real_db
print("migration: personal_input and draft_versions added, existing rows kept")

print(f"data dir: {TMP}")
print("PERSONAL OK")
