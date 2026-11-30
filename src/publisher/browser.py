"""Playwright persistent browser context and page-state helpers.

No stealth, no fingerprint spoofing, no cookie export, no password storage. The login session
lives only in the Chrome profile directory (data/browser-profile/).
"""
from __future__ import annotations

import logging
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Iterator, Literal

from playwright.sync_api import BrowserContext, Error, Page, sync_playwright

from src.config import PROFILE_DIR, SCREENSHOTS_DIR
from src.publisher import selectors as S

log = logging.getLogger(__name__)


@contextmanager
def open_context(headless: bool = False) -> Iterator[BrowserContext]:
    """Persistent context on PROFILE_DIR; Chrome first, bundled Chromium as fallback."""
    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    kwargs = dict(user_data_dir=str(PROFILE_DIR), headless=headless, no_viewport=True, locale="zh-CN")
    with sync_playwright() as pw:
        try:
            ctx = pw.chromium.launch_persistent_context(channel="chrome", **kwargs)
            log.info("browser launched channel=chrome")
        except Error as e:
            log.warning("chrome launch failed (%s); falling back to bundled chromium", str(e).splitlines()[0])
            ctx = pw.chromium.launch_persistent_context(**kwargs)
            log.info("browser launched channel=chromium (bundled)")
        try:
            yield ctx
        finally:
            try:
                ctx.close()
            except Exception:
                pass


def _visible_text(page: Page, text: str) -> bool:
    try:
        return page.get_by_text(text).first.is_visible()
    except Exception:
        return False


def _visible_css(page: Page, css: str) -> bool:
    try:
        return page.locator(css).first.is_visible()
    except Exception:
        return False


def detect_blocker(page: Page) -> Literal["login", "verify"] | None:
    """Login or captcha/risk page? URL patterns first, then visible texts/CSS. Never interacts."""
    try:
        url = page.url.lower()
    except Exception:
        url = ""
    if any(p in url for p in S.VERIFY_URL_PATTERNS):
        return "verify"
    if any(p in url for p in S.LOGIN_URL_PATTERNS):
        return "login"
    if any(_visible_text(page, t) for t in S.VERIFY_TEXTS):
        return "verify"
    if any(_visible_text(page, t) for t in S.LOGIN_FORM_TEXTS) or any(_visible_css(page, c) for c in S.LOGIN_FORM_CSS):
        return "login"
    return None


def is_publish_page(page: Page) -> bool:
    return any(_visible_text(page, t) for t in S.PUBLISH_PAGE_MARKERS)


def screenshot(page: Page, tag: str) -> Path:
    SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)
    path = SCREENSHOTS_DIR / f"{tag}_{datetime.now():%Y%m%d-%H%M%S}.png"
    # Right after a redirect the page may not have painted yet; a screenshot then is blank.
    try:
        page.wait_for_load_state("load", timeout=5_000)
        page.wait_for_timeout(1_000)
    except Error as e:
        log.info("screenshot: page not fully loaded (%s)", str(e).splitlines()[0])
    page.screenshot(path=str(path), full_page=False)
    log.info("screenshot saved %s", path)
    return path
