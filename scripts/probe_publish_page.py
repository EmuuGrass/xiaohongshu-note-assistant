"""Read-mostly probe of the live 小红书 publish page with the logged-in profile.

Checks the selectors in src/publisher/selectors.py and prints a JSON report. It uploads ONE image,
types a test title and a test word into the body, takes screenshots, then closes the browser
without saving. It NEVER clicks 发布 / 暂存 / 保存草稿, never touches data/app.db drafts, and stops
on a login or captcha/verify page.

Usage (project root):  .\\.venv\\Scripts\\python scripts\\probe_publish_page.py [--image PATH]
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import psutil  # noqa: E402
from playwright.sync_api import Error, Page  # noqa: E402

from src.config import IMAGES_DIR, PROFILE_DIR, ensure_dirs  # noqa: E402
from src.publisher import selectors as S  # noqa: E402
from src.publisher import xhs_publisher as X  # noqa: E402
from src.publisher.browser import detect_blocker, open_context, screenshot  # noqa: E402
from src.storage import database  # noqa: E402

TEST_TITLE = "测试标题请勿发布"
TEST_WORD = "测试"

ELEMENT_INFO_JS = """el => {
  const r = el.getBoundingClientRect();
  const chain = [];
  let p = el;
  for (let i = 0; i < 4 && p; i++, p = p.parentElement) {
    const cs = getComputedStyle(p);
    chain.push({tag: p.tagName.toLowerCase(), cls: String(p.className || '').slice(0, 80),
                display: cs.display, visibility: cs.visibility, position: cs.position,
                left: cs.left, transform: cs.transform === 'none' ? '' : cs.transform});
  }
  const cx = r.left + r.width / 2, cy = r.top + r.height / 2;
  const hit = document.elementFromPoint(cx, cy);
  return {rect: {x: r.left, y: r.top, w: r.width, h: r.height},
          hit_is_self: !!hit && (hit === el || el.contains(hit) || hit.contains(el)),
          chain};
}"""

WINDOW_JS = """() => ({innerWidth, innerHeight, outerWidth, outerHeight, dpr: devicePixelRatio,
  clientWidth: document.documentElement.clientWidth, scrollWidth: document.documentElement.scrollWidth,
  visualViewport: window.visualViewport ? {w: visualViewport.width, h: visualViewport.height,
                                           scale: visualViewport.scale} : null})"""


def _first_line(e: Exception) -> str:
    return str(e).splitlines()[0][:200]


def _profile_in_use() -> str | None:
    database.init_db()
    running = database.get_running_job()
    if running and psutil.pid_exists(running["pid"] or -1):
        return f"publish job {running['id']} (pid {running['pid']}) is running"
    other = X._other_publisher_alive()
    if other:
        return f"publisher process {other} still holds the profile"
    marker = str(PROFILE_DIR).lower()
    for proc in psutil.process_iter(["name", "cmdline"]):
        try:
            if "chrome" in (proc.info["name"] or "").lower() and marker in " ".join(proc.info["cmdline"] or []).lower():
                return f"chrome pid {proc.pid} uses {PROFILE_DIR}"
        except (psutil.Error, OSError):
            continue
    return None


def _matches(page: Page, text: str) -> list[dict]:
    loc = page.get_by_text(text, exact=True)
    out = []
    for i in range(loc.count()):
        el = loc.nth(i)
        info: dict = {"index": i}
        try:
            info["visible"] = el.is_visible()
            info["bounding_box"] = el.bounding_box(timeout=2_000)
            info["in_viewport"] = X._in_viewport(el)
            info.update(el.evaluate(ELEMENT_INFO_JS, timeout=2_000))
        except Error as e:
            info["error"] = _first_line(e)
        try:
            el.click(trial=True, timeout=3_000)  # actionability check only, no click happens
            info["trial_click"] = "ok"
        except Error as e:
            info["trial_click"] = _first_line(e)
        out.append(info)
    return out


def _file_inputs(page: Page) -> list[dict]:
    loc = page.locator(S.FILE_INPUT_CSS)
    return [loc.nth(i).evaluate("el => ({accept: el.accept, multiple: el.multiple, cls: el.className})")
            for i in range(loc.count())]


def _per_part(page: Page, css: str) -> dict:
    out = {}
    for part in [p.strip() for p in css.split(",")]:
        loc = page.locator(part)
        n = loc.count()
        out[part] = {"count": n, "first_visible": bool(n) and loc.first.is_visible(),
                     "first_html": loc.first.evaluate("el => el.outerHTML.slice(0, 160)") if n else None}
    return out


# Current thumbnail selector plus the earlier guesses, to show which one matches once per image.
THUMB_CANDIDATES = [S.IMAGE_ITEM_CSS, '[class*="img-container"]', '.image-item',
                    '.img-preview-area .pr, [class*="img-container"]']


def _thumb_counts(page: Page) -> dict:
    return {css: page.locator(css).count() for css in THUMB_CANDIDATES}


def _thumb_candidates(page: Page) -> list[dict]:
    """Visible <img> elements in the main area with their parent classes (evidence for IMAGE_ITEM_CSS)."""
    return page.evaluate("""() => [...document.querySelectorAll('img')]
      .filter(i => { const r = i.getBoundingClientRect(); return r.width > 30 && r.height > 30 && r.left > 300; })
      .slice(0, 6)
      .map(i => { const cls = []; let p = i.parentElement;
                  for (let k = 0; k < 4 && p; k++, p = p.parentElement) cls.push(String(p.className || '').slice(0, 60));
                  return {src: i.src.slice(0, 40), parents: cls}; })""")


def _stop_if_blocked(page: Page, report: dict, stage: str) -> bool:
    kind = detect_blocker(page)
    if kind:
        report["stopped"] = f"{kind} page detected at {stage}; not interacting"
        report["screenshots"].append(str(screenshot(page, f"probe_{kind}")))
        return True
    return False


def probe(image: Path) -> dict:
    report: dict = {"profile_dir": str(PROFILE_DIR), "image": str(image), "screenshots": []}
    with open_context() as ctx:
        page = X._first_page(ctx)
        state = X.check_login(page)
        report["login_state"] = state
        if state != "logged_in":
            report["stopped"] = f"login state {state}; not interacting"
            report["screenshots"].append(str(screenshot(page, f"probe_{state}")))
            return report
        page.wait_for_timeout(2_000)
        report["window"] = page.evaluate(WINDOW_JS)
        report["tabs_before"] = {t: _matches(page, t) for t in ("上传图文", "上传视频")}
        report["file_inputs_before"] = _file_inputs(page)
        report["screenshots"].append(str(screenshot(page, "probe_01_page")))

        try:
            X._click_upload_tab(page)
            report["tab_click"] = "ok"
        except Exception as e:
            report["tab_click"] = f"{type(e).__name__}: {_first_line(e)}"
            report["screenshots"].append(str(screenshot(page, "probe_tab_failed")))
            return report
        report["file_inputs_after_tab"] = _file_inputs(page)
        report["thumbnail_counts_before_upload"] = _thumb_counts(page)
        report["screenshots"].append(str(screenshot(page, "probe_02_image_tab")))
        if _stop_if_blocked(page, report, "after tab"):
            return report

        X._upload_images(page, [str(image)])
        thumbs: dict = {}
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline:
            if _stop_if_blocked(page, report, "upload"):
                return report
            thumbs = _per_part(page, S.IMAGE_ITEM_CSS)
            title_ready = page.locator(S.TITLE_INPUT_CSS).count() > 0
            if (any(v["count"] for v in thumbs.values()) and not X._uploading(page)) or \
                    (title_ready and time.monotonic() > deadline - 30):
                break
            page.wait_for_timeout(1_000)
        page.wait_for_timeout(2_000)
        report["thumbnail_selector"] = _per_part(page, S.IMAGE_ITEM_CSS)
        report["thumbnail_counts_after_upload"] = _thumb_counts(page)
        report["thumbnail_candidates"] = _thumb_candidates(page)
        report["uploading_visible"] = X._uploading(page)

        title = page.locator(S.TITLE_INPUT_CSS)
        report["title_selector"] = {"count": title.count(),
                                    "visible": title.count() > 0 and title.first.is_visible(),
                                    "placeholder": title.first.get_attribute("placeholder") if title.count() else None}
        report["inputs_with_placeholder"] = page.evaluate(
            "() => [...document.querySelectorAll('input[placeholder], textarea[placeholder]')]"
            ".map(i => ({tag: i.tagName.toLowerCase(), placeholder: i.placeholder, cls: String(i.className).slice(0, 60)}))")
        if report["title_selector"]["visible"]:
            title.first.fill(TEST_TITLE)
            report["title_value"] = title.first.input_value()

        report["body_selector"] = _per_part(page, S.BODY_EDITOR_CSS)
        body = page.locator(S.BODY_EDITOR_CSS)
        if body.count() and body.first.is_visible():
            report["body_first_match"] = body.first.evaluate(
                "el => ({tag: el.tagName.toLowerCase(), cls: String(el.className).slice(0, 80), "
                "placeholder: el.getAttribute('data-placeholder') || ''})")
            body.first.click()
            page.keyboard.insert_text(TEST_WORD)
            page.wait_for_timeout(500)
            report["body_text"] = body.first.inner_text()[:100]
            # Hashtag popup check: type the text only, never click a suggestion.
            page.keyboard.insert_text(" #AI")
            page.wait_for_timeout(1_500)
            report["topic_selector"] = _per_part(page, S.TOPIC_SUGGESTION_CSS)
            items = page.locator(S.TOPIC_SUGGESTION_CSS)
            report["topic_first_items"] = [items.nth(i).inner_text()[:30] for i in range(min(items.count(), 3))]
        if _stop_if_blocked(page, report, "after typing"):
            return report
        report["screenshots"].append(str(screenshot(page, "probe_03_filled")))
    return report


def main() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")  # type: ignore[attr-defined]
    except Exception:
        pass
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser()
    parser.add_argument("--image", type=Path, default=None, help="PNG to upload (default: first PNG under data/images)")
    args = parser.parse_args()
    ensure_dirs()
    image = args.image or next(iter(sorted(IMAGES_DIR.rglob("*.png"))), None)
    if image is None or not image.is_file():
        sys.exit("no PNG found; render a draft first or pass --image")
    busy = _profile_in_use()
    if busy:
        sys.exit(f"profile in use, not probing: {busy}")
    print(json.dumps(probe(image.resolve()), ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
