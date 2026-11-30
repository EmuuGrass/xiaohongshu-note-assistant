"""Registry of the built-in image styles. No playwright/jinja imports, so the UI can import it."""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class StyleInfo:
    id: str
    name: str
    description: str


# Display order. Templates live in src/renderer/templates/styles/<id>/{cover,card,summary}.html + style.css.
STYLES: dict[str, StyleInfo] = {s.id: s for s in (
    StyleInfo("cream_notebook", "奶油手账", "奶油色方格纸、和纸胶带、荧光笔划重点，像朋友的学习笔记"),
    StyleInfo("minimal_magazine", "极简杂志", "白底黑字、细红线、超大淡色编号，衬线大标题的杂志版式"),
    StyleInfo("morandi", "莫兰迪", "灰调大圆角卡片、鼠尾草绿标签和豆沙色小块，安静柔和"),
    StyleInfo("tech_dark", "科技暗黑", "近黑底细网格、紫色光晕、青紫渐变关键词和终端风格要点"),
    StyleInfo("macaron_sticker", "马卡龙贴纸", "粉色底、粗黑描边加错位阴影的贴纸块，活泼醒目"),
    StyleInfo("finance_paper", "财经报纸", "浅橙报纸底色、衬线报头和双线、双栏排版，像财经周刊"),
)}
DEFAULT_STYLE_ID = "cream_notebook"


def resolve_style(style_id: str | None, default: str | None = None) -> str:
    """style_id if known, else the account default, else DEFAULT_STYLE_ID (unknown values log a warning)."""
    for cand in (style_id, default):
        if not cand:
            continue
        if cand in STYLES:
            return cand
        log.warning("unknown image style %r, falling back", cand)
    return DEFAULT_STYLE_ID


def style_name(style_id: str | None) -> str:
    info = STYLES.get(style_id or "")
    return info.name if info else str(style_id or "")


def masthead(brand: str, override: str = "") -> str:
    """finance_paper masthead: the override wins; else brand minus a leading "AI" plus 财经周刊."""
    if override and override.strip():
        return override.strip()
    core = re.sub(r"^\s*ai\s*", "", brand or "", flags=re.I).strip() or (brand or "").strip()
    return f"{core}财经周刊" if core else "财经周刊"


def sample_slides() -> list:
    """The built-in mock note's slides, used by the 风格预览 page when there is no draft."""
    from src.content.schemas import Slide
    from src.llm.mock import mock_response

    return [Slide.model_validate(s) for s in json.loads(mock_response("note", ""))["slides"]]
