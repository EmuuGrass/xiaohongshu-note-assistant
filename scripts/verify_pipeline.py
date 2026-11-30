"""End-to-end mock-mode check of the content pipeline and renderer. Prints PIPELINE OK."""
import logging
import os
import sys
import tempfile
from pathlib import Path

# Must be set before any src import: config.py reads XHS_DATA_DIR at import time.
os.environ["LLM_MOCK"] = "1"
os.environ["LLM_MOCK_MALFORMED"] = "1"
TMP = Path(tempfile.mkdtemp(prefix="xhs_verify_"))
os.environ["XHS_DATA_DIR"] = str(TMP)

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)

from PIL import Image  # noqa: E402

from src import config  # noqa: E402
from src.config import Settings, ensure_dirs, load_account  # noqa: E402
from src.content import pipeline  # noqa: E402
from src.content.schemas import Slide  # noqa: E402
from src.llm.deepseek_client import DeepSeekClient, LLMConfigError  # noqa: E402
from src.renderer.renderer import render_slides  # noqa: E402
from src.storage import database  # noqa: E402
from src.storage.status import APPROVED, FILLING, PUBLISHED, TransitionError, transition  # noqa: E402

assert config.DATA_DIR == TMP.resolve(), config.DATA_DIR


class Capture(logging.Handler):
    def __init__(self):
        super().__init__()
        self.retries = 0

    def emit(self, record):
        if "llm invalid output" in record.getMessage():
            self.retries += 1


cap = Capture()
logging.getLogger("src.llm.deepseek_client").addHandler(cap)


def raises(exc, fn, *a):
    try:
        fn(*a)
    except exc:
        return True
    return False


ensure_dirs()
database.init_db()
account = load_account()

# No key and not mock -> LLMConfigError
assert raises(LLMConfigError, DeepSeekClient, Settings(deepseek_api_key=None, llm_mock=False))

topics = pipeline.generate_topics(None, 8)
assert len(topics) == 8, len(topics)
assert cap.retries == 1, f"expected exactly one malformed-JSON retry, got {cap.retries}"
print(f"topics: {len(topics)}, malformed-JSON retries logged: {cap.retries}")

did = pipeline.create_draft_from_topic(topics[0]["id"])
d = database.get_draft(did)
assert d["status"] == "draft"
assert d["body"].rstrip().endswith(account.disclaimer), d["body"][-80:]
assert d["body"].count(account.disclaimer) == 1
assert not [i for i in d["compliance"] if i["severity"] in ("error", "warning")], d["compliance"]
assert database.get_topic(topics[0]["id"])["used"] == 1

res = pipeline.render_draft_subprocess(did)
assert res.get("ok") is True and res["count"] == 6, res
d = database.get_draft(did)
assert len(d["image_paths"]) == 6, d["image_paths"]
for p in d["image_paths"]:
    with Image.open(p) as im:
        assert im.size == (1080, 1440), (p, im.size)
assert not d["render_warnings"], d["render_warnings"]
print(f"render: {res}")

# Overflow fixture: 8 bullets x 60 chars
long_bullet = ("用AI整理财报信息时要注意核对原文数据和口径" * 3)[:60]
fixture = [Slide(template="card", heading="溢出测试", subheading="FIXTURE", bullets=[long_bullet] * 8)]
overflow_dir = TMP / "overflow"
rr = render_slides(fixture, overflow_dir, {**account.style.model_dump(), "disclaimer": account.disclaimer})
assert any(w.rule_id == "render_overflow" for w in rr.warnings), rr.warnings
print(f"overflow fixture warnings: {[w.message for w in rr.warnings]}")

# Clipped kicker / cover tags must also warn
clip_fixture = [
    Slide(template="cover", heading="标签溢出测试", bullets=["这是一个非常非常长的话题标签用来测试溢出情况"] * 3),
    Slide(template="card", heading="小标题溢出", subheading="这是一个非常非常非常长的小标题" * 4, bullets=["一", "二"]),
]
rr2 = render_slides(clip_fixture, TMP / "overflow_clip", {**account.style.model_dump(), "disclaimer": account.disclaimer})
msgs = [w.message for w in rr2.warnings]
assert any("第1张图 标签" in m for m in msgs) and any("第2张图 小标题" in m for m in msgs), msgs
print(f"clip fixture warnings: {msgs}")

# Approval + status machine
pipeline.approve(did)
assert database.get_draft(did)["status"] == APPROVED
assert raises(TransitionError, transition, did, PUBLISHED)        # approved -> published illegal
transition(did, FILLING, "verify")
assert raises(TransitionError, transition, did, FILLING)          # filling -> filling illegal
assert raises(TransitionError, pipeline.mark_published, did)      # not awaiting
assert database.get_draft(did)["published_at"] is None

# Second draft: edits, compliance error blocks approval until ack
did2 = pipeline.create_draft_from_topic(topics[1]["id"])
assert raises(TransitionError, transition, did2, PUBLISHED)       # draft -> published illegal
assert raises(TransitionError, pipeline.mark_published, did2)
d2 = database.get_draft(did2)
issues = pipeline.save_edits(did2, "这个策略保本稳赚", d2["body"], d2["hashtags"], d2["slides"])
assert any(i.rule_id == "guarantee" and i.severity == "error" for i in issues)
assert pipeline.render_draft_subprocess(did2)["ok"]
assert raises(pipeline.PipelineError, pipeline.approve, did2)
database.set_ack(did2, True)
pipeline.approve(did2)
assert database.get_draft(did2)["status"] == APPROVED
pipeline.save_edits(did2, "用AI读懂财报", d2["body"], d2["hashtags"], d2["slides"])  # edit moves back to draft
d2 = database.get_draft(did2)
assert d2["status"] == "draft" and d2["compliance_ack"] is False
assert len(d2["image_paths"]) == 6, "text-only edit must keep the images"

# Editing slide text invalidates the rendered images: approval needs a fresh render
edited = [dict(s) for s in d2["slides"]]
edited[1] = {**edited[1], "bullets": ["改过的要点一", "改过的要点二"]}
pipeline.save_edits(did2, d2["title"], d2["body"], d2["hashtags"], edited)
d2 = database.get_draft(did2)
assert d2["image_paths"] == [] and d2["render_warnings"] == [], d2["image_paths"]
assert raises(pipeline.PipelineError, pipeline.approve, did2)
assert pipeline.render_draft_subprocess(did2)["ok"]
assert len(database.get_draft(did2)["image_paths"]) == 6
pipeline.approve(did2)
assert database.get_draft(did2)["status"] == APPROVED

print(f"images: {config.IMAGES_DIR / str(did)}")
for p in database.get_draft(did)["image_paths"]:
    print(f"  {p}")
print(f"overflow fixture: {overflow_dir}")
print("PIPELINE OK")
