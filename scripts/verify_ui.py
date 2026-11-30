"""Mock-mode smoke test of the Streamlit UI with AppTest. Prints UI OK."""
import os
import sys
import tempfile
from pathlib import Path

# Must be set before any src import: config.py reads XHS_DATA_DIR at import time.
os.environ["LLM_MOCK"] = "1"
os.environ.pop("LLM_MOCK_MALFORMED", None)
TMP = Path(tempfile.mkdtemp(prefix="xhs_verify_ui_"))
os.environ["XHS_DATA_DIR"] = str(TMP)

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)

from streamlit.testing.v1 import AppTest  # noqa: E402

from src import config  # noqa: E402
from src.content import pipeline  # noqa: E402
from src.storage import database  # noqa: E402
from src.storage.status import APPROVED, AWAITING, FILLING, PUBLISHED, transition  # noqa: E402

assert config.DATA_DIR == TMP.resolve(), config.DATA_DIR
FILL_LABEL = "填写到小红书（不会自动发布）"


def check(at: AppTest, where: str) -> None:
    assert not at.exception, f"{where}: {[e.value for e in at.exception]}"


def fill_button(at: AppTest):
    found = [b for b in at.button if b.label == FILL_LABEL]
    assert len(found) == 1, [b.label for b in at.button]
    return found[0]


config.ensure_dirs()
database.init_db()

at = AppTest.from_file(str(ROOT / "app.py"), default_timeout=60).run()
check(at, "start (empty db)")
for page in ["选题", "草稿", "风格预览", "账号与浏览器"]:
    at.sidebar.radio[0].set_value(page).run()
    check(at, f"{page} (empty db)")

# Seed one draft (mock LLM, no rendering) so the editor and publish panel render.
topics = pipeline.generate_topics(None, 5)
did = pipeline.create_draft_from_topic(topics[0]["id"])

for page in ["选题", "草稿", "风格预览", "账号与浏览器", "草稿"]:
    at.sidebar.radio[0].set_value(page).run()
    check(at, f"{page} (with draft)")
assert fill_button(at).disabled, "fill must be disabled for status draft"

transition(did, APPROVED, "verify_ui")
at.run()
check(at, "草稿 approved, no images")
assert fill_button(at).disabled, "fill must be disabled while the draft has no images"

# Placeholder files stand in for rendered PNGs (the UI only checks the list and shows previews).
from PIL import Image  # noqa: E402

img_dir = config.IMAGES_DIR / str(did)
img_dir.mkdir(parents=True, exist_ok=True)
fake = []
for i in range(2):
    p = img_dir / f"{i + 1:02d}_card.png"
    Image.new("RGB", (108, 144), "navy").save(p)
    fake.append(p)
database.set_images(did, fake, [])
at.run()
check(at, "草稿 approved")
assert not fill_button(at).disabled, "fill must be enabled for status approved"

RESET_LABEL = "未发布，重置为已批准"
for s in (FILLING, AWAITING):
    transition(did, s, "verify_ui")
at.run()
check(at, "草稿 awaiting")
assert not [b for b in at.button if b.label == RESET_LABEL][0].disabled, "reset must be enabled when idle"
# A live publisher (this process stands in for it) keeps the browser open: reset must be disabled.
job = database.create_job("fill", did, pid=os.getpid())
at.run()
check(at, "草稿 awaiting, publisher alive")
assert [b for b in at.button if b.label == RESET_LABEL][0].disabled, "reset must be disabled while busy"
database.finish_job(job, "done", AWAITING, "verify_ui")

transition(did, PUBLISHED, "verify_ui")
at.run()
check(at, "草稿 published")
assert fill_button(at).disabled, "fill must be disabled for status published"
assert at.selectbox(key=f"style_{did}").disabled, "style must be read-only for a published draft"

# 图片风格: changing it on an approved draft with images clears them and sends it back to 草稿.
did2 = pipeline.create_draft_from_topic(topics[1]["id"])
img_dir2 = config.IMAGES_DIR / str(did2)
img_dir2.mkdir(parents=True, exist_ok=True)
fake2 = []
for i in range(2):
    p = img_dir2 / f"{i + 1:02d}_card.png"
    Image.new("RGB", (108, 144), "navy").save(p)
    fake2.append(p)
database.set_images(did2, fake2, [])
pipeline.approve(did2)
at.session_state["selected_draft"] = did2
at.run()
check(at, "草稿 #2 approved")
style_box = at.selectbox(key=f"style_{did2}")
assert style_box.label == "图片风格" and style_box.value == "cream_notebook", (style_box.label, style_box.value)
assert not style_box.disabled
style_box.set_value("tech_dark").run()
check(at, "图片风格 -> tech_dark")
d2 = database.get_draft(did2)
assert d2["style"] == "tech_dark" and d2["status"] == "draft" and d2["image_paths"] == [], d2
assert any("已切换为「科技暗黑」" in w.value for w in at.warning), [w.value for w in at.warning]
assert at.selectbox(key=f"style_{did2}").value == "tech_dark"

# 风格预览 page: the selected draft is preselected; generate its preview (renderer subprocess).
at.sidebar.radio[0].set_value("风格预览").run()
check(at, "风格预览")
assert at.selectbox(key="preview_target").value == did2
next(b for b in at.button if b.label == "生成风格预览").click().run(timeout=300)
check(at, "生成风格预览")
assert any("预览已生成" in s.value for s in at.success), [s.value for s in at.success] + [e.value for e in at.error]
assert not any("还没有这篇内容的预览" in i.value for i in at.info), "preview images must be shown"
assert len(list((config.PREVIEW_DIR / f"draft_{did2}").glob("*/0*.png"))) == 12
assert database.get_draft(did2)["image_paths"] == [], "preview must not touch the draft"

assert "playwright" not in sys.modules, "the UI process must not import playwright"
print(f"data dir: {TMP}")
print("UI OK")
