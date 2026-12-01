"""HTML -> PNG rendering of note slides with bundled headless Chromium.

Must run in its own process (see cli.py): Playwright's sync API cannot run inside Streamlit on Windows.
Templates: templates/styles/<style_id>/{cover,card,summary}.html extend templates/_shared/layout.html;
the style registry is src/renderer/styles.py.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

from jinja2 import Environment, FileSystemLoader
from markupsafe import Markup, escape

from src.content.schemas import Issue, Slide, split_emphasis, strip_emphasis
from src.renderer.styles import resolve_style

log = logging.getLogger(__name__)

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
WIDTH, HEIGHT = 1080, 1440
DEFAULT_STYLE = {"brand": "", "accent_color": "#3B82F6", "footer": "", "disclaimer": "", "masthead": "",
                 "issue_no": 1}

# Shrinks every .fit element by 2px steps down to data-min; returns names still overflowing.
AUTO_FIT_JS = """
() => {
  const over = [];
  const overflowing = (el) => el.scrollHeight > el.clientHeight + 1 || el.scrollWidth > el.clientWidth + 1;
  document.querySelectorAll('.fit').forEach((el) => {
    const min = parseFloat(el.dataset.min || '12');
    let size = parseFloat(getComputedStyle(el).fontSize);
    while (overflowing(el) && size > min) {
      size = Math.max(min, size - 2);
      el.style.fontSize = size + 'px';
    }
    if (overflowing(el)) over.push(el.dataset.name || '文字');
  });
  if (document.documentElement.scrollHeight > 1440) over.push('页面');
  return over;
}
"""

_BREAKS = "，,：:？?！!、｜|·—～~ "


def title_parts(heading: str) -> tuple[str, str]:
    """Split a title into (head, key) for the styles that highlight a keyword.

    The key is the part after the first punctuation/space break, else after a "的" in the second
    half, else the last third of the characters. Short titles are highlighted as a whole (head "").
    """
    h = (heading or "").strip()
    n = len(h)
    if n <= 4:
        return "", h
    for i, ch in enumerate(h):
        if ch in _BREAKS and 1 <= i < n - 1:
            return h[: i + 1], h[i + 1:]
    p = h.rfind("的")
    if n // 3 <= p < n - 2:
        return h[: p + 1], h[p + 1:]
    k = max(2, n // 3)
    return h[:-k], h[-k:]


_env = Environment(loader=FileSystemLoader(str(TEMPLATES_DIR)), autoescape=True)
_env.filters["title_parts"] = title_parts


def emphasize(text: str | None) -> Markup:
    """Escape text and turn **key words** into <strong> (bullets only; see schemas.split_emphasis)."""
    return Markup("").join(Markup("<strong>{}</strong>").format(seg) if bold else escape(seg)
                           for seg, bold in split_emphasis(text))


_env.filters["emph"] = emphasize


def _template_slide(slide: Slide) -> dict:
    """Slide dict for the templates: ** markers only survive in card/summary bullets."""
    d = slide.model_dump()
    for key in ("heading", "subheading", "footer"):
        d[key] = strip_emphasis(d.get(key))
    if slide.template == "cover":
        d["bullets"] = [strip_emphasis(b) for b in d.get("bullets") or []]
    return d


@dataclass
class RenderResult:
    paths: list[Path]
    warnings: list[Issue]


def render_slides(slides: list[Slide], out_dir: Path, style: dict, style_id: str | None = None,
                  only: set[int] | None = None) -> RenderResult:
    """Render slides to out_dir/NN_<template>.png.

    style: branding dict (brand, footer, disclaimer, masthead, issue_no). style_id: registry id
    (unknown or None falls back to the default style). only: 0-based slide indices to render;
    page numbers still count every slide.
    """
    from playwright.sync_api import sync_playwright

    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    for old in out_dir.glob("*.png"):
        old.unlink()

    sid = resolve_style(style_id, (style or {}).get("default_style"))
    st = {**DEFAULT_STYLE, **{k: v for k, v in (style or {}).items() if v}}
    items = [s if isinstance(s, Slide) else Slide.model_validate(s) for s in slides]
    total = len(items)
    paths: list[Path] = []
    warnings: list[Issue] = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": WIDTH, "height": HEIGHT}, device_scale_factor=1)
            for i, slide in enumerate(items):
                if only is not None and i not in only:
                    continue
                html = _env.get_template(f"styles/{sid}/{slide.template}.html").render(
                    slide=_template_slide(slide), index=i + 1, total=total, style=st, style_id=sid)
                page.set_content(html, wait_until="load")
                page.evaluate("document.fonts.ready.then(() => true)")
                overflow = page.evaluate(AUTO_FIT_JS)
                for name in overflow:
                    warnings.append(Issue(rule_id="render_overflow", severity="warning", field="slides",
                                          message=f"第{i + 1}张图 {name} 内容溢出，请删减文字"))
                path = out_dir / f"{i + 1:02d}_{slide.template}.png"
                page.screenshot(path=str(path), clip={"x": 0, "y": 0, "width": WIDTH, "height": HEIGHT})
                paths.append(path)
        finally:
            browser.close()
    log.info("rendered %d slides style=%s to %s warnings=%d", len(paths), sid, out_dir, len(warnings))
    return RenderResult(paths=paths, warnings=warnings)
