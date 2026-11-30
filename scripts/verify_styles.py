"""Mock-mode check of the 6 image styles, per-draft style and the 风格预览 renderer. Prints STYLES OK.

Also writes a contact sheet of every style (cover, card, summary) to .agents/tasks/style-gallery.png.
"""
import os
import subprocess
import sys
import tempfile
from pathlib import Path

# Must be set before any src import: config.py reads XHS_DATA_DIR at import time.
os.environ["LLM_MOCK"] = "1"
os.environ.pop("LLM_MOCK_MALFORMED", None)
TMP = Path(tempfile.mkdtemp(prefix="xhs_verify_styles_"))
os.environ["XHS_DATA_DIR"] = str(TMP)

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)

from PIL import Image, ImageDraw, ImageFont  # noqa: E402

from src import config  # noqa: E402
from src.config import ensure_dirs, load_account  # noqa: E402
from src.content import pipeline  # noqa: E402
from src.content.schemas import Slide  # noqa: E402
from src.renderer.renderer import TEMPLATES_DIR, render_slides  # noqa: E402
from src.renderer.styles import DEFAULT_STYLE_ID, STYLES, masthead, resolve_style, sample_slides  # noqa: E402
from src.storage import database  # noqa: E402
from src.storage.status import APPROVED, DRAFT  # noqa: E402

assert config.DATA_DIR == TMP.resolve(), config.DATA_DIR
GALLERY = ROOT / ".agents" / "tasks" / "style-gallery.png"

ensure_dirs()
database.init_db()
# Check the shipped example, not the local personal account.yaml, so this works on a fresh clone.
account = load_account(config.ACCOUNT_EXAMPLE_PATH)
assert account.account_name == "AI理财笔记" and account.style.brand == "AI理财笔记", account
assert account.style.default_style == DEFAULT_STYLE_ID == "cream_notebook"
assert list(STYLES) == ["cream_notebook", "minimal_magazine", "morandi", "tech_dark", "macaron_sticker",
                        "finance_paper"], list(STYLES)
assert masthead("AI理财笔记") == "理财笔记财经周刊" and masthead("AI理财笔记", "自定义周刊") == "自定义周刊"
assert resolve_style("nope", "tech_dark") == "tech_dark" and resolve_style(None, "bad") == DEFAULT_STYLE_ID
for sid in STYLES:
    for t in ("style.css", "cover.html", "card.html", "summary.html"):
        assert (TEMPLATES_DIR / "styles" / sid / t).is_file(), (sid, t)
    css = (TEMPLATES_DIR / "styles" / sid / "style.css").read_text(encoding="utf-8")
    assert "@import" not in css and "url(" not in css, f"{sid}: no web fonts or external images"
assert not (TEMPLATES_DIR / "cover.html").exists(), "the old single-style templates must be gone"

BRANDING = {**account.style.model_dump(), "disclaimer": account.disclaimer,
            "masthead": masthead(account.style.brand, account.style.masthead), "issue_no": 7}

# ---------- (a) the mock note in every style: 6 PNGs at 1080x1440, no warnings ----------
slides = sample_slides()
rendered: dict[str, list[Path]] = {}
for sid in STYLES:
    rr = render_slides(slides, TMP / "styles" / sid, BRANDING, style_id=sid)
    assert len(rr.paths) == 6, (sid, rr.paths)
    for p in rr.paths:
        with Image.open(p) as im:
            assert im.size == (1080, 1440), (sid, p, im.size)
    assert not rr.warnings, (sid, [w.message for w in rr.warnings])
    rendered[sid] = rr.paths
print(f"(a) mock note: 6 styles x 6 slides at 1080x1440, no render warnings ({TMP / 'styles'})")

# ---------- (b) auto-fit and overflow per style ----------
B40 = "用AI整理财报时先看目录再提问，关键数字一定回到原文核对并记下页码，养成有出处的好习惯。"[:40]
assert len(B40) == 40
H16 = "新手用AI读财报的三个实用小步骤"
assert len(H16) == 16, len(H16)
max_fixture = [
    Slide(template="cover", heading=H16, subheading="把AI当成阅读助手，先建立框架再提出具体问题",
          bullets=["AI工具实操", "投资入门", "学习笔记"]),
    Slide(template="card", heading=H16, subheading="STEP 1 建立整体框架", bullets=[B40] * 5),
    Slide(template="summary", heading=H16, bullets=[B40] * 4, footer="关注我，一起用AI做更理性的投资学习笔记"),
]
long_bullet = ("用AI整理财报信息时要注意核对原文数据和口径" * 3)[:60]
overflow_fixture = [Slide(template="card", heading="溢出测试", subheading="FIXTURE", bullets=[long_bullet] * 8)]
clip_fixture = [
    Slide(template="cover", heading="标签溢出测试", bullets=["这是一个非常非常长的话题标签用来测试溢出情况"] * 3),
    Slide(template="card", heading="小标题溢出", subheading="这是一个非常非常非常长的小标题" * 4, bullets=["一", "二"]),
]
for sid in STYLES:
    rr = render_slides(max_fixture, TMP / "max" / sid, BRANDING, style_id=sid)
    assert not rr.warnings, (sid, "max-length text must fit after auto-fit", [w.message for w in rr.warnings])
    ro = render_slides(overflow_fixture, TMP / "overflow" / sid, BRANDING, style_id=sid)
    assert any(w.rule_id == "render_overflow" and "要点" in w.message for w in ro.warnings), (sid, ro.warnings)
    rc = render_slides(clip_fixture, TMP / "clip" / sid, BRANDING, style_id=sid)
    msgs = [w.message for w in rc.warnings]
    assert any("第1张图 标签" in m for m in msgs) and any("第2张图 小标题" in m for m in msgs), (sid, msgs)
print("(b) every style: max-length fixture fits (auto-fit), 8x60 bullets / long tags / long kicker warn")

# ---------- (c) per-draft style: stored on the draft, used by the renderer subprocess ----------
topics = pipeline.generate_topics(None, 5)
did = pipeline.create_draft_from_topic(topics[0]["id"])
assert database.get_draft(did)["style"] is None, "new drafts use the account default"
res = pipeline.render_draft_subprocess(did)
assert res.get("ok") and res["style"] == "cream_notebook" and res["count"] == 6, res
assert pipeline.set_draft_style(did, "cream_notebook") is False, "picking the effective style is a no-op"
assert len(database.get_draft(did)["image_paths"]) == 6
pipeline.approve(did)
assert pipeline.set_draft_style(did, "tech_dark") is True
d = database.get_draft(did)
assert d["style"] == "tech_dark" and d["image_paths"] == [] and d["status"] == DRAFT and not d["compliance_ack"], d
assert database.status_history(did)[-1]["note"] == "图片风格已修改，需重新渲染并批准"
res = pipeline.render_draft_subprocess(did)
assert res.get("ok") and res["style"] == "tech_dark", res
d = database.get_draft(did)
assert len(d["image_paths"]) == 6 and all(Path(p).is_file() for p in d["image_paths"])
with Image.open(d["image_paths"][0]) as im:
    r, g, b = im.convert("RGB").getpixel((4, 1436))
assert r < 40 and g < 40 and b < 50, f"tech_dark cover should be near-black, got {(r, g, b)}"
try:
    pipeline.set_draft_style(did, "no_such_style")
    raise AssertionError("unknown style must be refused")
except pipeline.PipelineError:
    pass
proc = subprocess.run([sys.executable, "-m", "src.renderer.cli", "render", str(did), "--style", "finance_paper"],
                      cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace",
                      env={**os.environ, "PYTHONIOENCODING": "utf-8"}, timeout=180)
assert proc.returncode == 0 and '"finance_paper"' in proc.stdout.splitlines()[-1], (proc.stdout, proc.stderr[-800:])
d = database.get_draft(did)
assert d["style"] == "finance_paper" and len(d["image_paths"]) == 6, d["style"]
with Image.open(d["image_paths"][0]) as im:
    assert im.convert("RGB").getpixel((4, 1436)) == (0xFF, 0xF1, 0xE5), "finance_paper background"
print(f"(c) draft #{did}: default -> cream_notebook, set tech_dark cleared images and un-approved, "
      "re-render used tech_dark; `render --style finance_paper` stored and rendered it")

# ---------- (d) 风格预览: all styles into PREVIEW_DIR, the draft is untouched ----------
before = database.get_draft(did)
for target in (None, did):
    pv = pipeline.preview_styles_subprocess(target)
    assert pv.get("ok"), pv
    assert set(pv["styles"]) == set(STYLES), pv
    for sid, paths in pv["styles"].items():
        assert len(paths) == 2 and all(Path(p).is_file() for p in paths), (sid, paths)
        assert [Path(p).name for p in paths] == ["01_cover.png", "02_card.png"], paths
        assert Path(paths[0]).resolve().is_relative_to(config.PREVIEW_DIR.resolve()), paths[0]
    assert all(n == 0 for n in pv["warnings"].values()), pv["warnings"]
after = database.get_draft(did)
assert (after["image_paths"], after["status"], after["style"], after["updated_at"]) == \
    (before["image_paths"], before["status"], before["style"], before["updated_at"]), "preview changed the draft"
print(f"(d) preview: sample + draft #{did}, 6 styles x 2 PNGs in {config.PREVIEW_DIR}; draft unchanged")

# ---------- (e) contact sheet ----------
TW, TH, LABEL, PAD = 270, 360, 250, 16
font_big = ImageFont.truetype(r"C:\Windows\Fonts\msyh.ttc", 30)
font_small = ImageFont.truetype(r"C:\Windows\Fonts\msyh.ttc", 18)
cols = [("封面", 0), ("卡片", 1), ("小结", 5)]
W = LABEL + len(cols) * (TW + PAD) + PAD
H = 50 + len(STYLES) * (TH + PAD) + PAD
sheet = Image.new("RGB", (W, H), "#F3F4F6")
draw = ImageDraw.Draw(sheet)
for j, (name, _) in enumerate(cols):
    draw.text((LABEL + PAD + j * (TW + PAD), 12), name, fill="#111827", font=font_small)
for i, (sid, info) in enumerate(STYLES.items()):
    y = 50 + i * (TH + PAD)
    draw.text((PAD, y + 120), info.name, fill="#111827", font=font_big)
    draw.text((PAD, y + 166), sid + ("（默认）" if sid == DEFAULT_STYLE_ID else ""), fill="#6B7280", font=font_small)
    for j, (_, idx) in enumerate(cols):
        with Image.open(rendered[sid][idx]) as im:
            sheet.paste(im.convert("RGB").resize((TW, TH), Image.LANCZOS), (LABEL + PAD + j * (TW + PAD), y))
GALLERY.parent.mkdir(parents=True, exist_ok=True)
sheet.save(GALLERY)
print(f"(e) gallery: {GALLERY} ({W}x{H})")
print(f"data dir: {TMP}")
print("STYLES OK")
