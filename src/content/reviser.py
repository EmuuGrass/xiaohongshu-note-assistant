"""Revise an existing note from the author's feedback.

The model gets the whole current note and returns a whole note, but only the part named by the
scope is taken from its answer (merge_revision). Everything else keeps the saved content, so a
model that "helpfully" rewrites other parts cannot change what the author was happy with.
"""
from __future__ import annotations

import difflib

from src.config import AccountConfig
from src.content.prompts import revise_prompt
from src.content.schemas import NoteContent, PersonalInput, Topic
from src.llm.deepseek_client import DeepSeekClient

SCOPES = {"all": "全部", "title": "标题", "body": "正文", "slides": "全部图片文字", "slide": "某一张图片"}

# One-click feedback phrases (multi-select in the UI); sent to the model as plain feedback sentences.
PRESET_FEEDBACK = {
    "更口语": "语气更口语化，像朋友聊天，少用书面语和套话",
    "更短": "整体更精炼，删掉重复和空话，正文再短一些",
    "干货再多一点": "增加更具体、可操作的干货，少讲大道理",
    "换个开头": "换一个开头，不要用泛泛的提问或套话，从一个具体的场景或问题切入",
    "少用emoji": "减少emoji的使用，只在必要的地方保留",
    "多举例子": "多举生活化的具体例子帮助理解",
    "标题更吸引人": "标题更吸引人，但不要夸张，不要用承诺收益、极限词或标题党",
    "去掉AI腔": "去掉“首先、其次、最后、总而言之、值得注意的是”这类套话，句子更自然，有口语感，不要每段都以emoji开头",
}


class ReviseError(Exception):
    """User-facing (Chinese) reason why a revision could not be applied."""


def strip_disclaimer(body: str, disclaimer: str) -> str:
    return body.replace(disclaimer, "").rstrip() if disclaimer else body.rstrip()


def current_payload(draft: dict, disclaimer: str) -> dict:
    """The saved draft as the JSON the model sees (title first in title_options, no disclaimer)."""
    options = [draft["title"]] + [t for t in draft["title_options"] if t != draft["title"]]
    return {"title_options": options[:5], "body": strip_disclaimer(draft["body"], disclaimer),
            "hashtags": list(draft["hashtags"]), "slides": [dict(s) for s in draft["slides"]]}


def merge_revision(current: dict, result: NoteContent, scope: str, slide_index: int | None = None) -> dict:
    """Take only the scoped part from the model's answer.

    current/returned: {title, title_options, body, hashtags, slides} (body without disclaimer).
    """
    if scope not in SCOPES:
        raise ReviseError(f"未知的修改范围：{scope}")
    out = {"title": current["title"], "title_options": list(current["title_options"]),
           "body": current["body"], "hashtags": list(current["hashtags"]),
           "slides": [dict(s) for s in current["slides"]]}
    new_slides = [s.model_dump() for s in result.slides]
    if scope in ("all", "title"):
        out["title_options"] = list(result.title_options)
        out["title"] = result.title_options[0]
    if scope in ("all", "body"):
        out["body"] = result.body.rstrip()
    if scope == "all":
        out["hashtags"] = list(result.hashtags)
    if scope in ("all", "slides"):
        out["slides"] = new_slides
    if scope == "slide":
        if slide_index is None or not 0 <= slide_index < len(current["slides"]):
            raise ReviseError("请选择要修改的图片")
        if len(new_slides) != len(current["slides"]):
            raise ReviseError("模型返回的图片数量和原来不一致，已放弃这次修改，请重试或换一种说法")
        replaced = new_slides[slide_index]
        replaced["template"] = current["slides"][slide_index]["template"]
        out["slides"][slide_index] = replaced
    return out


def revise_note(client: DeepSeekClient, account: AccountConfig, topic: Topic, draft: dict, feedback: str,
                scope: str, slide_index: int | None = None, previous_feedback: list[str] | None = None,
                personal: PersonalInput | None = None, news_items: list[dict] | None = None) -> dict:
    if scope not in SCOPES:
        raise ReviseError(f"未知的修改范围：{scope}")
    if not (feedback or "").strip():
        raise ReviseError("请先写下修改意见，或选择常用意见")
    payload = current_payload(draft, account.disclaimer)
    system, user = revise_prompt(account, topic, payload, feedback, scope, slide_index, previous_feedback,
                                 personal, news_items)
    result = client.chat_json(system, user, schema=NoteContent, kind="revise", temperature=0.7, max_tokens=4096)
    current = {"title": draft["title"], "title_options": list(draft["title_options"]), **{
        k: payload[k] for k in ("body", "hashtags", "slides")}}
    return merge_revision(current, result, scope, slide_index)


# ---------- version text / diff ----------

def version_text(title: str, body: str, hashtags: list[str], slides: list[dict]) -> list[str]:
    """Readable lines of one version, used for the diff view."""
    lines = [f"标题：{title}", "正文：", *body.splitlines(), "话题：" + " ".join("#" + t for t in hashtags), "图片文字："]
    for i, s in enumerate(slides, 1):
        lines.append(f"第{i}张 {s.get('template', '')}｜{s.get('heading', '')}｜{s.get('subheading', '')}")
        lines += [f"    - {b}" for b in s.get("bullets") or []]
        if s.get("footer"):
            lines.append(f"    结尾：{s['footer']}")
    return lines


def diff_versions(old: list[str], new: list[str], old_name: str = "所选版本", new_name: str = "当前内容") -> str:
    return "\n".join(difflib.unified_diff(old, new, fromfile=old_name, tofile=new_name, lineterm="", n=1))
