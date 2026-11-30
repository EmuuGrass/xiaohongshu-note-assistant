"""Fill a 小红书 image note in a visible browser and stop. The tool NEVER clicks 发布.

Exit codes: 0 ok, 1 error, 2 refused (another job running / draft not fillable /
unacknowledged compliance errors),
3 not logged in, 4 captcha/risk page detected (never interacted with).
"""
from __future__ import annotations

import logging
import os
import time
from pathlib import Path
from typing import Literal

import psutil
from playwright.sync_api import BrowserContext, Error, Locator, Page

from src.config import get_settings, load_account
from src.content.reviewer import unacked_errors
from src.content.schemas import BODY_MAX, TITLE_MAX, compose_post_body
from src.logging_setup import redact
from src.publisher import selectors as S
from src.publisher.browser import detect_blocker, is_publish_page, open_context, screenshot
from src.storage import database
from src.storage.status import AWAITING, FAILED, FILLABLE, FILLING, NEEDS_LOGIN, PUBLISHED, TransitionError, transition

log = logging.getLogger(__name__)

LoginState = Literal["logged_in", "not_logged_in", "verify", "unknown"]

MSG_NOT_LOGGED_IN = "未登录，请先点击「登录小红书」扫码"
MSG_VERIFY = "检测到验证/风控页面，已停止，请手动处理"
MSG_FILLED = "已填写，等待用户手动发布"
MSG_INSTRUCTION = "已填写完成，请在浏览器中检查后手动点击「发布」。本工具不会自动发布。"
ACTIVE_PID_KEY = "publisher_active_pid"  # os.getpid() of the publisher process that last took the lock


class _Blocked(Exception):
    """Raised when a login or verify page shows up mid-fill."""

    def __init__(self, kind: str):
        super().__init__(kind)
        self.kind = kind


def _say(msg: str) -> None:
    print(redact(msg), flush=True)


def _other_publisher_alive() -> int | None:
    """PID of another live publisher process that holds the profile.

    A fill job row is finished before the wait for the user's own 发布 click, but the process keeps
    the browser profile open until it exits, so the job table alone is not a sufficient lock.
    """
    raw = database.kv_get(ACTIVE_PID_KEY)
    if not raw:
        return None
    pid = int(raw)
    if pid == os.getpid() or not psutil.pid_exists(pid):
        return None
    try:
        if "src.publisher.cli" in " ".join(psutil.Process(pid).cmdline()):
            return pid
    except (psutil.Error, OSError):
        pass
    return None


def _acquire_job(action: str, draft_id: int | None) -> int | None:
    """Profile lock: refuse when another publisher job or process with a live PID is running."""
    database.reap_stale_jobs()
    running = database.get_running_job()
    if running:
        msg = f"已有发布任务在运行（任务 {running['id']}，进程 {running['pid']}），请等待其结束"
        log.warning("refused %s: job %s pid %s still running", action, running["id"], running["pid"])
        _say(msg)
        return None
    other = _other_publisher_alive()
    if other:
        msg = f"另一个发布进程（进程 {other}）仍在使用浏览器，请先关闭该浏览器窗口或等待其结束"
        log.warning("refused %s: publisher pid %s still holds the profile", action, other)
        _say(msg)
        return None
    database.kv_set(ACTIVE_PID_KEY, str(os.getpid()))
    return database.create_job(action, draft_id, pid=os.getpid())


def _first_page(ctx: BrowserContext) -> Page:
    return ctx.pages[0] if ctx.pages else ctx.new_page()


def _sleep(ctx: BrowserContext, ms: int) -> None:
    """Sleep while letting Playwright process events (page/browser close)."""
    pages = ctx.pages
    if pages:
        try:
            pages[0].wait_for_timeout(ms)
            return
        except Error:
            pass
    time.sleep(ms / 1000)


def _probe(page: Page) -> LoginState | None:
    """Classify the current page without navigating."""
    blocker = detect_blocker(page)
    if blocker == "verify":
        return "verify"
    if blocker == "login":
        return "not_logged_in"
    if is_publish_page(page):
        return "logged_in"
    return None


def check_login(page: Page) -> LoginState:
    page.goto(S.PUBLISH_URL, wait_until="domcontentloaded", timeout=45_000)
    deadline = time.monotonic() + 8
    while True:
        state = _probe(page)
        if state:
            log.info("check_login=%s url=%s", state, page.url)
            return state
        if time.monotonic() >= deadline:
            log.info("check_login=unknown url=%s", page.url)
            return "unknown"
        page.wait_for_timeout(500)


def _kv_login_state(state: LoginState) -> None:
    database.kv_set("login_state", state if state in ("logged_in", "not_logged_in") else "unknown")


# ---------- login / check-login ----------

def login() -> int:
    job_id = _acquire_job("login", None)
    if job_id is None:
        return 2
    settings = get_settings()
    result: LoginState = "not_logged_in"
    try:
        with open_context() as ctx:
            page = _first_page(ctx)
            page.goto(S.CREATOR_HOME, wait_until="domcontentloaded", timeout=45_000)
            _say("请在打开的浏览器窗口中扫码登录小红书创作者中心。")
            deadline = time.monotonic() + settings.login_wait_minutes * 60
            while time.monotonic() < deadline:
                if not ctx.pages:
                    log.info("login: browser closed by user")
                    break
                page = ctx.pages[0]
                try:
                    state = _probe(page)
                    if state is None:
                        # Not on a login page and not on the publish page: confirm via the publish URL.
                        state = check_login(page)
                except Error as e:
                    log.info("login probe error: %s", str(e).splitlines()[0])
                    state = None
                if state == "logged_in":
                    result = "logged_in"
                    database.kv_set("login_state", "logged_in")
                    _say("登录成功，登录状态已保存在本地浏览器配置中。")
                    _sleep(ctx, 3000)
                    break
                # "verify": never interact; the user may solve it manually in the open window.
                _sleep(ctx, 3000)
        if result != "logged_in":
            database.kv_set("login_state", "not_logged_in")
            _say("未完成登录。")
        database.finish_job(job_id, "done", result, "登录成功" if result == "logged_in" else "未完成登录")
        return 0 if result == "logged_in" else 3
    except Exception as e:
        log.exception("login failed")
        database.finish_job(job_id, "failed", "error", str(e))
        return 1


def check_login_once() -> int:
    job_id = _acquire_job("check_login", None)
    if job_id is None:
        return 2
    try:
        shot: Path | None = None
        with open_context() as ctx:
            page = _first_page(ctx)
            state = check_login(page)
            if state != "logged_in":
                shot = screenshot(page, f"job{job_id}_{state}")
        _kv_login_state(state)
        codes = {"logged_in": 0, "not_logged_in": 3, "verify": 4, "unknown": 1}
        messages = {"logged_in": "已登录", "not_logged_in": MSG_NOT_LOGGED_IN, "verify": MSG_VERIFY,
                    "unknown": "无法确认登录状态，请查看截图"}
        job_status = "done" if state in ("logged_in", "not_logged_in") else "failed"
        database.finish_job(job_id, job_status, state, messages[state], shot)
        _say(messages[state])
        return codes[state]
    except Exception as e:
        log.exception("check-login failed")
        database.finish_job(job_id, "failed", "error", str(e))
        return 1


# ---------- fill ----------

def _preflight(draft: dict) -> str | None:
    paths = draft["image_paths"]
    if not 1 <= len(paths) <= 18:
        return f"图片数量为 {len(paths)}，需要 1–18 张，请先渲染图片"
    missing = [p for p in paths if not Path(p).is_file()]
    if missing:
        return f"图片文件不存在：{missing[0]}，请重新渲染"
    title = (draft["title"] or "").strip()
    if not title:
        return "标题为空"
    if len(title) > TITLE_MAX:
        return f"标题 {len(title)} 字，超过 {TITLE_MAX} 字"
    composed = compose_post_body(draft["body"], draft["hashtags"])
    if len(composed) > BODY_MAX:
        return f"正文（含话题）{len(composed)} 字，超过 {BODY_MAX} 字"
    if load_account().disclaimer not in draft["body"]:
        return "正文缺少免责声明"
    return None


def _check_blocker(page: Page) -> None:
    kind = detect_blocker(page)
    if kind:
        raise _Blocked(kind)


# 2 = centre inside the window and the topmost element there is this element (really clickable),
# 1 = inside the window but covered, 0 = outside the window (e.g. the left:-9999px copy).
_ON_SCREEN_JS = """el => {
  const r = el.getBoundingClientRect();
  const x = r.left + r.width / 2, y = r.top + r.height / 2;
  if (!(r.width > 0 && r.height > 0 && x >= 0 && y >= 0 && x <= window.innerWidth && y <= window.innerHeight)) return 0;
  const hit = document.elementFromPoint(x, y);
  return hit && (hit === el || el.contains(hit) || hit.contains(el)) ? 2 : 1;
}"""


def _on_screen(loc: Locator) -> int:
    try:
        return int(loc.evaluate(_ON_SCREEN_JS, timeout=2_000))
    except Error:
        return 0


def _in_viewport(loc: Locator) -> bool:
    """Centre of the element is inside the window (off-screen duplicates fail this)."""
    return _on_screen(loc) > 0


def _image_file_inputs(page: Page) -> list[Locator]:
    """File inputs whose accept attribute takes images (the video tab's input takes video only)."""
    inputs = page.locator(S.FILE_INPUT_CSS)
    found = []
    for i in range(inputs.count()):
        inp = inputs.nth(i)
        try:
            accept = (inp.get_attribute("accept", timeout=2_000) or "").lower()
        except Error:
            continue
        if any(h in accept for h in S.IMAGE_ACCEPT_HINTS):
            found.append(inp)
    return found


def _wait_image_input(page: Page, timeout_ms: int) -> bool:
    deadline = time.monotonic() + timeout_ms / 1000
    while True:
        if _image_file_inputs(page):
            return True
        if time.monotonic() >= deadline:
            return False
        page.wait_for_timeout(300)


def _click_upload_tab(page: Page) -> None:
    """Click the on-screen 上传图文 tab and confirm an image file input appeared.

    The publish page renders three 上传图文 elements (probe 2026-11-30): a copy at left:-9999px
    (Playwright's click on it retries until timeout, "element is outside of the viewport"), a
    covered overlay copy, and the real tab. Uncovered on-screen matches are tried first, and a DOM
    click is the fallback when Playwright refuses to click.
    """
    tabs = page.get_by_text(S.UPLOAD_IMAGE_TAB_TEXT, exact=True)
    tabs.first.wait_for(state="attached", timeout=15_000)
    candidates = [tabs.nth(i) for i in range(tabs.count())]
    scores = [_on_screen(t) for t in candidates]
    ordered = [t for _, t in sorted(zip(scores, candidates), key=lambda p: -p[0])]
    log.info("上传图文 matches=%d on_screen_scores=%s", len(candidates), scores)
    for idx, tab in enumerate(ordered):
        try:
            tab.click(timeout=3_000)
            how = "click"
        except Error as e:
            log.info("tab %d click failed (%s); using DOM click", idx, str(e).splitlines()[0])
            try:
                tab.evaluate("el => el.click()", timeout=3_000)
                how = "dom_click"
            except Error as e2:
                log.info("tab %d DOM click failed (%s)", idx, str(e2).splitlines()[0])
                continue
        if _wait_image_input(page, 5_000):
            log.info("上传图文 tab clicked (candidate %d, %s); image input present", idx, how)
            return
        log.info("tab %d (%s): no image file input appeared", idx, how)
    raise RuntimeError("已点击「上传图文」，但没有出现图片上传框（页面结构可能已变化，请查看截图）")


def _upload_images(page: Page, paths: list[str]) -> None:
    inputs = _image_file_inputs(page)
    if not inputs:
        raise RuntimeError("找不到图片上传框（input[type=file] 且 accept 含图片格式）")
    first = inputs[0]
    if first.get_attribute("multiple") is not None:
        first.set_input_files(paths)
        log.info("uploaded %d files via one multiple input", len(paths))
    else:
        first.set_input_files(paths[0])
        for p in paths[1:]:
            page.wait_for_timeout(1000)
            _image_file_inputs(page)[-1].set_input_files(p)
        log.info("uploaded %d files sequentially", len(paths))


def _uploading(page: Page) -> bool:
    for t in S.UPLOADING_TEXTS:
        try:
            if page.get_by_text(t).first.is_visible():
                return True
        except Error:
            pass
    return False


def _wait_uploads(page: Page, n: int, budget_s: int = 120) -> None:
    start = time.monotonic()
    matched_any = False
    while True:
        _check_blocker(page)
        count = page.locator(S.IMAGE_ITEM_CSS).count()
        matched_any = matched_any or count > 0
        busy = _uploading(page)
        if count >= n and not busy:
            log.info("uploads done: %d thumbnails", count)
            return
        elapsed = time.monotonic() - start
        if not matched_any and not busy and elapsed > 20:
            title = page.locator(S.TITLE_INPUT_CSS).first
            if title.is_visible():
                log.warning("缩略图选择器未匹配(未验证)；标题框已出现，额外等待5秒")
                page.wait_for_timeout(5000)
                return
        if elapsed > budget_s:
            if not matched_any:
                log.warning("缩略图选择器未匹配(未验证)；等待标题框出现")
                page.locator(S.TITLE_INPUT_CSS).first.wait_for(state="visible", timeout=30_000)
                page.wait_for_timeout(5000)
                return
            raise RuntimeError(f"图片上传超时：{count}/{n} 张完成")
        page.wait_for_timeout(1000)


def _fill_text(page: Page, title: str, body: str, hashtags: list[str]) -> None:
    page.locator(S.TITLE_INPUT_CSS).first.fill(title)
    page.locator(S.BODY_EDITOR_CSS).first.click()
    for line in body.split("\n"):
        if line:
            page.keyboard.insert_text(line)
        page.keyboard.press("Enter")
    for tag in hashtags:
        page.keyboard.insert_text("#" + tag)
        page.wait_for_timeout(800)
        clicked = False
        try:
            item = page.locator(S.TOPIC_SUGGESTION_CSS).first
            # Item text is "<#topic>\n<views>" or "<#typed>\n新建话题"; only pick an existing topic.
            text = item.inner_text(timeout=1000) if item.is_visible() else ""
            lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
            if lines and lines[0] in ("#" + tag, tag) and S.TOPIC_NEW_TEXT not in text:
                item.click(timeout=2000)  # hashtag suggestion item only (best effort, UNVERIFIED)
                clicked = True
        except Error:
            pass
        if not clicked:
            page.keyboard.insert_text(" ")


def _fail(draft_id: int, job_id: int, to_status: str, result: str, message: str,
          shot: Path | None) -> None:
    database.set_error(draft_id, message, shot)
    try:
        transition(draft_id, to_status, note=message)
    except TransitionError as e:
        log.warning("transition to %s failed: %s", to_status, e)
    database.finish_job(job_id, "failed", result, message, shot)
    _say(message)


def _safe_shot(page: Page | None, tag: str) -> Path | None:
    if page is None:
        return None
    try:
        return screenshot(page, tag)
    except Exception as e:
        log.warning("screenshot failed: %s", e)
        return None


def _stop_blocked(draft_id: int, job_id: int, page: Page, kind: str) -> int:
    """Login/verify page: screenshot, record, stop. Never interact with the page."""
    if kind == "login":
        shot = _safe_shot(page, f"{draft_id}_needs_login")
        database.kv_set("login_state", "not_logged_in")
        _fail(draft_id, job_id, NEEDS_LOGIN, "needs_login", MSG_NOT_LOGGED_IN, shot)
        return 3
    shot = _safe_shot(page, f"{draft_id}_verify")
    _fail(draft_id, job_id, FAILED, "verify", MSG_VERIFY, shot)
    return 4


def _is_success(ctx: BrowserContext) -> bool:
    for p in ctx.pages:
        try:
            if any(s in p.url for s in S.SUCCESS_URL_PATTERNS):
                return True
            if any(p.get_by_text(t).first.is_visible() for t in S.SUCCESS_TEXTS):
                return True
        except Error:
            continue
    return False


def _wait_for_user(ctx: BrowserContext, draft_id: int, minutes: int) -> None:
    """Poll for the user's own 发布 click succeeding. Never clicks anything."""
    deadline = time.monotonic() + minutes * 60
    try:
        while time.monotonic() < deadline:
            if not ctx.pages:
                log.info("browser closed by user; draft %s stays awaiting", draft_id)
                return
            if _is_success(ctx):
                try:
                    transition(draft_id, PUBLISHED, note="自动检测到发布成功")
                    _say("检测到发布成功，已标记为已发布。")
                except TransitionError as e:
                    log.warning("could not mark published: %s", e)
                return
            _sleep(ctx, 2000)
        log.info("publish wait timed out after %s min; draft %s stays awaiting", minutes, draft_id)
        _say("等待超时，浏览器将关闭。如已发布，请在工具中手动标记为已发布。")
    except Error as e:
        log.info("browser gone during wait (%s); draft %s stays awaiting", str(e).splitlines()[0], draft_id)


def fill_draft(draft_id: int) -> int:
    # 1. profile lock
    job_id = _acquire_job("fill", draft_id)
    if job_id is None:
        return 2

    # 2. idempotency guard (never touches a non-fillable draft)
    draft = database.get_draft(draft_id)
    if draft is None:
        msg = f"草稿 {draft_id} 不存在"
        database.finish_job(job_id, "failed", "not_fillable", msg)
        _say(msg)
        return 2
    if draft["status"] not in FILLABLE:
        msg = f"状态为{draft['status']}，不能填写（防重复发布）"
        database.finish_job(job_id, "failed", "not_fillable", msg)
        _say(msg)
        return 2
    # Same compliance gate as pipeline.approve, so `cli fill <id>` cannot skip it. Status unchanged.
    errors = unacked_errors(draft)
    if errors:
        msg = (f"存在{len(errors)}个合规错误且未勾选人工核对确认，拒绝填写。"
               "请在「草稿」页修改内容或勾选确认后再试")
        database.finish_job(job_id, "failed", "compliance_unacked", msg)
        _say(msg)
        return 2
    try:
        transition(draft_id, FILLING, note="开始填写")
    except TransitionError as e:
        database.finish_job(job_id, "failed", "not_fillable", str(e))
        _say(str(e))
        return 2

    # 3. pre-flight
    problem = _preflight(draft)
    if problem:
        _fail(draft_id, job_id, FAILED, "preflight_failed", problem, None)
        return 1

    settings = get_settings()
    page: Page | None = None
    try:
        with open_context() as ctx:
            page = _first_page(ctx)
            try:
                # 4. login state
                state = check_login(page)
                if state == "not_logged_in":
                    return _stop_blocked(draft_id, job_id, page, "login")
                if state == "verify":
                    return _stop_blocked(draft_id, job_id, page, "verify")
                if state == "unknown":
                    shot = _safe_shot(page, f"{draft_id}_unknown")
                    _fail(draft_id, job_id, FAILED, "unknown", "无法确认是否已进入发布页面，请查看截图", shot)
                    return 1
                database.kv_set("login_state", "logged_in")

                # 5-6. images
                _click_upload_tab(page)
                _upload_images(page, draft["image_paths"])
                _wait_uploads(page, len(draft["image_paths"]))
                _check_blocker(page)

                # 7-8. title, body, hashtags
                _fill_text(page, draft["title"].strip(), draft["body"], draft["hashtags"])

                # 9. stop here and hand over to the user
                _check_blocker(page)
                shot = screenshot(page, f"{draft_id}_filled")
                database.set_error(draft_id, None, shot)
                transition(draft_id, AWAITING, note=MSG_FILLED)
                database.finish_job(job_id, "done", AWAITING, MSG_FILLED, shot)
                _say(MSG_INSTRUCTION)
            except _Blocked as b:
                return _stop_blocked(draft_id, job_id, page, b.kind)
            except Exception as e:
                # 11. unexpected error during 4-9
                log.exception("fill failed draft=%s", draft_id)
                shot = _safe_shot(page, f"{draft_id}_error")
                _fail(draft_id, job_id, FAILED, "error", f"{type(e).__name__}: {e}", shot)
                return 1

            # 10. wait for the user's own 发布 click (browser stays open)
            _wait_for_user(ctx, draft_id, settings.publish_wait_minutes)
        return 0
    except Exception as e:
        # Browser launch failure, or the context failing to close.
        log.exception("fill failed draft=%s", draft_id)
        job = database.get_job(job_id)
        if job and job["status"] == "running":
            _fail(draft_id, job_id, FAILED, "error", f"{type(e).__name__}: {e}", None)
            return 1
        return 0
