"""Content orchestration. The only content API the UI calls."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

from src.config import ROOT, load_account
from src.content.reviewer import ensure_disclaimer, error_keys, merged_issues, review, unacked_errors
from src.content.reviser import PRESET_FEEDBACK, SCOPES, ReviseError, revise_note  # noqa: F401  (re-exported for the UI)
from src.content.schemas import Issue, PersonalInput, Slide, Topic
from src.content.topic_planner import HISTORY_TITLES, propose_topics
from src.content.writer import suggest_questions, write_note
from src.llm.deepseek_client import DeepSeekClient
from src.logging_setup import setup_logging
from src.news.selection import items_by_ids
from src.renderer.styles import STYLES, resolve_style
from src.storage import database
from src.storage.status import (
    APPROVED, AWAITING, DRAFT, EDITABLE, FAILED, FILLABLE, NEEDS_LOGIN, PUBLISHED, TransitionError, transition,
)


log = setup_logging("src.content.pipeline")


class PipelineError(Exception):
    """User-facing refusal (Chinese message), e.g. approving without images."""


def _normalize_hashtags(hashtags) -> list[str]:
    if isinstance(hashtags, str):
        hashtags = hashtags.replace(",", " ").replace("，", " ").replace("#", " ").split()
    out: list[str] = []
    for t in hashtags:
        t = str(t).replace("#", "").strip()
        if t and t not in out:
            out.append(t)
    return out


def generate_topics(theme: str | None, n: int = 8, news_items: list[dict] | None = None) -> list[dict]:
    """news_items: recent cached items (see src.news.selection.select_for_prompt) used as topic material."""
    account = load_account()
    history = database.recent_titles(HISTORY_TITLES)
    topics = propose_topics(DeepSeekClient(), account, theme, n, existing_titles=history,
                            news_items=news_items or None)
    ids = database.add_topics(theme, topics)
    return [database.get_topic(i) for i in ids]


MANUAL_TITLE_MAX = 40


def add_manual_topic(title: str, angle: str = "", why: str = "", pillar: str = "") -> int:
    """Save a topic the author has already decided on. No LLM call. Returns the new topic id."""
    title = (title or "").strip()
    if not title:
        raise PipelineError("请填写选题标题")
    if len(title) > MANUAL_TITLE_MAX:
        raise PipelineError(f"选题标题不超过{MANUAL_TITLE_MAX}字（当前{len(title)}字）")
    if database.topic_title_exists(title):
        raise PipelineError("已有相同标题的选题，请换一个标题，或直接选用已有的选题")
    topic = Topic(title=title, angle=(angle or "").strip(), why=(why or "").strip(), pillar=(pillar or "").strip())
    topic_id = database.add_topics(None, [topic])[0]
    log.info("manual topic added id=%s", topic_id)
    return topic_id


def _news_snapshot(items: list[dict]) -> list[dict]:
    return [{"id": i["id"], "source": i["source"], "title": i["title"], "url": i["url"],
             "published_at": i.get("published_at") or "", "summary": i.get("summary") or ""} for i in items]


def _as_personal(personal) -> PersonalInput | None:
    """Accept a PersonalInput, a dict or None; an empty input counts as None."""
    if personal is None:
        return None
    p = personal if isinstance(personal, PersonalInput) else PersonalInput.model_validate(personal)
    return None if p.is_empty() else p


def _topic_model(t: dict | None, fallback_title: str = "") -> Topic:
    if t is None:
        return Topic(title=fallback_title, angle="")
    return Topic(title=t["title"], angle=t.get("angle") or "", why=t.get("why") or "", pillar=t.get("pillar") or "",
                 news_refs=list(t.get("news_refs") or []))


def suggest_prompts(topic_id: int) -> list[str]:
    """Guiding questions (from DeepSeek) that help the author recall a real experience for this topic."""
    t = database.get_topic(topic_id)
    if t is None:
        raise PipelineError(f"选题 {topic_id} 不存在")
    return suggest_questions(DeepSeekClient(), load_account(), _topic_model(t))


def create_draft_from_topic(topic_id: int, personal: PersonalInput | dict | None = None) -> int:
    """personal: the author's own experience / views (optional); it is woven into the body and kept on the draft."""
    t = database.get_topic(topic_id)
    if t is None:
        raise PipelineError(f"选题 {topic_id} 不存在")
    account = load_account()
    client = DeepSeekClient()
    personal_obj = _as_personal(personal)
    news_items = items_by_ids(t.get("news_refs") or [])
    topic = Topic(title=t["title"], angle=t.get("angle") or "", why=t.get("why") or "", pillar=t.get("pillar") or "",
                  news_refs=[i["id"] for i in news_items])
    note = write_note(client, account, topic, news_items=news_items or None, personal=personal_obj)
    body = ensure_disclaimer(note.body, account.disclaimer)
    issues = review(note.title_options[0], body, note.hashtags, note.slides, account,
                    client=client, use_llm=account.llm_compliance_check)
    draft_id = database.create_draft(topic_id, note, body, issues, news_sources=_news_snapshot(news_items),
                                     personal_input=personal_obj.model_dump() if personal_obj else None)
    database.snapshot_draft(draft_id, "初稿")
    database.mark_topic_used(topic_id)
    log.info("draft created id=%s topic=%s issues=%d news_refs=%d personal=%s", draft_id, topic_id, len(issues),
             len(news_items), bool(personal_obj))
    return draft_id


@dataclass
class ReviseResult:
    issues: list[Issue]
    version_no: int | None = None
    slides_changed: bool = False   # image text changed, so the rendered images were cleared
    status_reset: bool = False     # the draft went back to 草稿 and needs a new approval


def _scope_label(scope: str, slide_index: int | None) -> str:
    return f"第{(slide_index or 0) + 1}张图片" if scope == "slide" else SCOPES.get(scope, scope)


def revise_draft(draft_id: int, feedback: str, scope: str = "all", slide_index: int | None = None) -> ReviseResult:
    """Revise the saved draft from the author's feedback (only the scoped part changes).

    Before the change the current content is saved as a version (it may hold manual edits), and the
    result is saved as a new version together with the feedback. Like any content edit, the compliance
    acknowledgement is cleared, images are cleared when the slide text changed, and an approved /
    failed / needs_login draft goes back to draft.
    """
    d = database.get_draft(draft_id)
    if d is None:
        raise PipelineError(f"草稿 {draft_id} 不存在")
    if d["status"] not in EDITABLE:
        raise PipelineError("当前状态不可修改（填写中/待手动发布/已发布）")
    feedback = (feedback or "").strip()
    if not feedback:
        raise PipelineError("请先写下修改意见，或选择常用意见")
    account = load_account()
    client = DeepSeekClient()
    topic = _topic_model(database.get_topic(d["topic_id"]) if d.get("topic_id") else None, d["title"])
    personal = _as_personal(d.get("personal_input") or None)
    try:
        merged = revise_note(client, account, topic, d, feedback, scope, slide_index,
                             previous_feedback=database.feedback_history(draft_id), personal=personal,
                             news_items=d.get("news_sources") or None)
    except ReviseError as e:
        raise PipelineError(str(e)) from e

    # Scopes that do not touch the body keep the saved body byte for byte (including where the disclaimer sits).
    body = d["body"] if scope in ("title", "slides", "slide") else ensure_disclaimer(merged["body"], account.disclaimer)
    unchanged = (merged["title"] == d["title"] and merged["title_options"] == d["title_options"]
                 and body.strip() == d["body"].strip() and merged["hashtags"] == d["hashtags"]
                 and merged["slides"] == d["slides"])
    if unchanged:
        raise PipelineError("模型没有做出改动，请把意见写得更具体一些再试")
    database.snapshot_draft(draft_id, "修改前（含手动修改）")
    issues = review(merged["title"], body, merged["hashtags"], merged["slides"], account,
                    client=client, use_llm=account.llm_compliance_check)
    if not database.update_draft_content(draft_id, title=merged["title"], body=body, hashtags=merged["hashtags"],
                                         slides=merged["slides"], issues=issues,
                                         title_options=merged["title_options"]):
        raise PipelineError("当前状态不可修改（填写中/待手动发布/已发布）")
    no = database.snapshot_draft(draft_id, f"AI修改（{_scope_label(scope, slide_index)}）", feedback=feedback,
                                 scope=scope if scope != "slide" else f"slide:{(slide_index or 0) + 1}",
                                 only_if_changed=False)
    log.info("draft %s revised scope=%s version=%s issues=%d", draft_id, scope, no, len(issues))
    return ReviseResult(issues=issues, version_no=no, slides_changed=merged["slides"] != d["slides"],
                        status_reset=d["status"] in FILLABLE)


def restore_version(draft_id: int, version_no: int) -> ReviseResult:
    """Put an earlier version's content back (the current content is saved as a version first)."""
    d = database.get_draft(draft_id)
    if d is None:
        raise PipelineError(f"草稿 {draft_id} 不存在")
    if d["status"] not in EDITABLE:
        raise PipelineError("当前状态不可恢复版本（填写中/待手动发布/已发布）")
    v = database.get_version(draft_id, version_no)
    if v is None:
        raise PipelineError(f"版本 {version_no} 不存在")
    account = load_account()
    database.snapshot_draft(draft_id, "恢复前（含手动修改）")
    body = ensure_disclaimer(v["body"], account.disclaimer)
    issues = review(v["title"], body, v["hashtags"], v["slides"], account, use_llm=False)
    if not database.update_draft_content(draft_id, title=v["title"], body=body, hashtags=v["hashtags"],
                                         slides=v["slides"], issues=issues, title_options=v["title_options"]):
        raise PipelineError("当前状态不可恢复版本（填写中/待手动发布/已发布）")
    no = database.snapshot_draft(draft_id, f"恢复自版本 {version_no}", only_if_changed=False)
    log.info("draft %s restored to version %s -> new version %s", draft_id, version_no, no)
    return ReviseResult(issues=issues, version_no=no, slides_changed=v["slides"] != d["slides"],
                        status_reset=d["status"] in FILLABLE)


def save_edits(draft_id: int, title: str, body: str, hashtags, slides: list) -> list[Issue]:
    account = load_account()
    body = ensure_disclaimer(body, account.disclaimer)
    tags = _normalize_hashtags(hashtags)
    slide_objs = [s if isinstance(s, Slide) else Slide.model_validate(s) for s in slides]
    issues = review(title, body, tags, slide_objs, account, use_llm=False)
    ok = database.update_draft_content(draft_id, title=title, body=body, hashtags=tags,
                                       slides=[s.model_dump() for s in slide_objs], issues=issues)
    if not ok:
        raise PipelineError("当前状态不可编辑（填写中/待手动发布/已发布）")
    return issues


@dataclass
class RecheckResult:
    issues: list[Issue]
    new_errors: list[Issue] = field(default_factory=list)   # errors not present before this recheck
    ack_reset: bool = False      # a ticked compliance acknowledgement was cleared
    status_reset: bool = False   # the draft went back to 草稿 and needs a new approval


def recheck(draft_id: int, use_llm: bool = False) -> RecheckResult:
    """Re-run the review on the saved content and replace the stored issues.

    Errors are compared with the stored ones on (rule_id, field, excerpt). When a new error shows
    up, the compliance acknowledgement is cleared, and an approved / failed / needs_login draft
    goes back to draft so it must be approved again before fill.
    """
    d = database.get_draft(draft_id)
    if d is None:
        raise PipelineError(f"草稿 {draft_id} 不存在")
    account = load_account()
    issues = review(d["title"], d["body"], d["hashtags"], d["slides"], account, use_llm=use_llm)
    before = error_keys(d["compliance"])
    new_errors = [i for i in issues if i.severity == "error" and (i.rule_id, i.field, i.excerpt) not in before]
    database.set_compliance(draft_id, issues, reset_ack=bool(new_errors))
    res = RecheckResult(issues=issues, new_errors=new_errors, ack_reset=bool(new_errors) and d["compliance_ack"])
    if new_errors and d["status"] in FILLABLE:
        try:
            transition(draft_id, DRAFT, note="合规复查发现新错误，需重新确认")
            res.status_reset = True
        except TransitionError as e:
            log.warning("recheck could not move draft %s back to draft: %s", draft_id, e)
    log.info("recheck draft=%s issues=%d new_errors=%d ack_reset=%s status_reset=%s", draft_id, len(issues),
             len(new_errors), res.ack_reset, res.status_reset)
    return res


def set_draft_style(draft_id: int, style_id: str) -> bool:
    """Pick the image style of a draft. Returns False when the effective style does not change.

    A change clears the rendered images, resets the compliance acknowledgement and moves an
    approved / failed / needs_login draft back to draft (see database.set_draft_style).
    """
    if style_id not in STYLES:
        raise PipelineError(f"未知的图片风格：{style_id}")
    d = database.get_draft(draft_id)
    if d is None:
        raise PipelineError(f"草稿 {draft_id} 不存在")
    if d["status"] not in EDITABLE:
        raise PipelineError("当前状态不可修改图片风格（填写中/待手动发布/已发布）")
    current = resolve_style(d.get("style"), load_account().style.default_style)
    if style_id == current:
        return False
    if not database.set_draft_style(draft_id, style_id):
        raise PipelineError("当前状态不可修改图片风格（填写中/待手动发布/已发布）")
    log.info("draft %s style %s -> %s", draft_id, current, style_id)
    return True


def _run_renderer(args: list[str], timeout: int) -> dict:
    cmd = [sys.executable, "-m", "src.renderer.cli", *args]
    try:
        proc = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace",
                              timeout=timeout, env={**os.environ, "PYTHONIOENCODING": "utf-8"})
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"渲染超时（{timeout}秒）"}
    lines = [ln for ln in (proc.stdout or "").splitlines() if ln.strip()]
    try:
        return json.loads(lines[-1])
    except (IndexError, json.JSONDecodeError):
        tail = "\n".join((proc.stderr or "").splitlines()[-10:])
        return {"ok": False, "error": f"渲染进程退出码{proc.returncode}：{tail}"}


def render_draft_subprocess(draft_id: int) -> dict:
    return _run_renderer(["render", str(draft_id)], 180)


def preview_styles_subprocess(draft_id: int | None = None) -> dict:
    """Render the cover and first card in every style into PREVIEW_DIR; never touches the draft."""
    return _run_renderer(["preview"] + (["--draft", str(draft_id)] if draft_id is not None else []), 300)


def approve(draft_id: int) -> None:
    d = database.get_draft(draft_id)
    if d is None:
        raise PipelineError(f"草稿 {draft_id} 不存在")
    paths = d["image_paths"]
    if not paths or not all(Path(p).exists() for p in paths):
        raise PipelineError("请先渲染图片再批准")
    errors = unacked_errors(d)
    if errors:
        raise PipelineError(f"存在{len(errors)}个合规错误，请修改或勾选人工核对确认后再批准")
    transition(draft_id, APPROVED, note="用户批准")


def unapprove(draft_id: int) -> None:
    transition(draft_id, DRAFT, note="撤回批准")


def delete_draft(draft_id: int) -> None:
    """Delete a draft, its versions and its rendered images. Refused while filling / waiting for manual publish."""
    import shutil

    from src.config import IMAGES_DIR, PREVIEW_DIR
    from src.storage.status import FILLING

    d = database.get_draft(draft_id)
    if d is None:
        raise PipelineError(f"草稿 {draft_id} 不存在")
    if d["status"] in {FILLING, AWAITING}:
        raise PipelineError("填写中或待手动发布的草稿不能删除，请先处理完成")
    database.delete_draft(draft_id)
    for folder in (IMAGES_DIR / str(draft_id), PREVIEW_DIR / f"draft_{draft_id}"):
        shutil.rmtree(folder, ignore_errors=True)
    log.info("draft deleted id=%s status=%s", draft_id, d["status"])


def mark_published(draft_id: int) -> None:
    d = database.get_draft(draft_id)
    if d is None or d["status"] != AWAITING:
        raise TransitionError("只有「待手动发布」状态的草稿可以标记为已发布")
    transition(draft_id, PUBLISHED, note="用户确认已手动发布")


def reset_to_approved(draft_id: int) -> None:
    d = database.get_draft(draft_id)
    if d is None or d["status"] not in {AWAITING, FAILED, NEEDS_LOGIN}:
        raise TransitionError("当前状态不能重置为已批准")
    transition(draft_id, APPROVED, note="用户重置为已批准")
    database.set_error(draft_id, None)
