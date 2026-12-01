"""Rule-based compliance review plus optional DeepSeek review."""
from __future__ import annotations

import logging
import re

from src.config import AccountConfig
from src.content import rules
from src.content.prompts import compliance_prompt
from src.content.schemas import Issue, LLMComplianceResult, length_warnings, strip_emphasis

log = logging.getLogger(__name__)


def ensure_disclaimer(body: str, disclaimer: str) -> str:
    """Idempotent: appends the disclaimer once if it is not already in the body."""
    if not disclaimer or disclaimer in body:
        return body
    return body.rstrip() + "\n\n" + disclaimer


def _slide_dict(s) -> dict:
    return s.model_dump() if hasattr(s, "model_dump") else dict(s)


def slides_text(slides: list) -> str:
    lines = []
    for i, s in enumerate(slides):
        d = _slide_dict(s)
        parts = [d.get("heading", ""), d.get("subheading", ""), *(d.get("bullets") or []), d.get("footer", "")]
        lines.append(f"[{i + 1}] " + "\n".join(strip_emphasis(p) for p in parts if p))
    return "\n".join(lines)


def _excerpt(text: str, m: re.Match, pad: int = 8) -> str:
    return text[max(0, m.start() - pad): m.end() + pad].replace("\n", " ").strip()


def _scan(text: str, field: str, account: AccountConfig) -> list[Issue]:
    issues: list[Issue] = []
    if not text:
        return issues

    for m in rules.GUARANTEE_RE.finditer(text):
        issues.append(Issue(rule_id="guarantee", severity="error", field=field,
                            message=f"承诺收益用语「{m.group()}」，投资内容不得承诺或暗示收益",
                            excerpt=_excerpt(text, m)))

    cleaned = rules.strip_whitelist(text)
    for m in rules.EXTREME_RE.finditer(cleaned):
        issues.append(Issue(rule_id="extreme", severity="warning", field=field,
                            message=f"广告法极限词「{m.group()}」，建议改为客观表述",
                            excerpt=_excerpt(text, m)))

    extra_assets = [w for w in account.banned_words if rules.security_like(w)]
    for sentence in rules.SENTENCE_SPLIT_RE.split(text):
        if not sentence.strip():
            continue
        action = rules.TRADE_RE.search(sentence)
        asset = rules.ASSET_RE.search(sentence) or next((w for w in extra_assets if w in sentence), None)
        if action and asset:
            issues.append(Issue(rule_id="stock_pick", severity="error", field=field,
                                message=f"疑似荐股/交易指令（「{action.group()}」+ 具体标的），请删除",
                                excerpt=sentence.strip()[:60]))

    for m in rules.RECOMMEND_RE.finditer(text):
        issues.append(Issue(rule_id="recommend_asset", severity="error", field=field,
                            message=f"疑似推荐具体投资品「{m.group()}」，请删除", excerpt=_excerpt(text, m)))

    for m in rules.FAKE_RETURNS.finditer(text):
        issues.append(Issue(rule_id="unsourced_returns", severity="warning", field=field,
                            message="个人收益描述缺少可核实依据，容易被认定为夸大宣传", excerpt=_excerpt(text, m)))

    if rules.PERCENT_RE.search(text) and not rules.SOURCE_RE.search(text):
        m = rules.PERCENT_RE.search(text)
        issues.append(Issue(rule_id="unsourced_data", severity="info", field=field,
                            message="包含百分比数据但未注明来源，建议补充数据来源", excerpt=_excerpt(text, m)))

    for m in rules.URL_RE.finditer(text):
        issues.append(Issue(rule_id="url", severity="warning", field=field,
                            message="包含网址，小红书不支持外链，请删除（参考资讯的链接只在本工具里显示）",
                            excerpt=m.group()[:40]))

    for w in account.banned_words:
        if w and w in text:
            issues.append(Issue(rule_id="banned_word", severity="error", field=field,
                                message=f"包含账号违禁词「{w}」", excerpt=w))
    return issues


def rule_check(title: str, body: str, hashtags: list[str], slides: list, account: AccountConfig) -> list[Issue]:
    issues: list[Issue] = []
    if account.disclaimer and account.disclaimer not in body:
        issues.append(Issue(rule_id="missing_disclaimer", severity="error", field="body",
                            message="正文缺少免责声明，保存时会自动补上", excerpt=account.disclaimer))
    body_scan = body.replace(account.disclaimer, "") if account.disclaimer else body
    issues += _scan(title, "title", account)
    issues += _scan(body_scan, "body", account)
    issues += _scan(" ".join(hashtags), "hashtags", account)
    issues += _scan(slides_text(slides), "slides", account)
    issues += length_warnings(title, body, hashtags, slides)

    seen = set()
    unique = []
    for it in issues:
        key = (it.rule_id, it.field, it.excerpt, it.message)
        if key not in seen:
            seen.add(key)
            unique.append(it)
    return unique


def llm_check(client, account: AccountConfig, title: str, body: str, slides: list) -> list[Issue]:
    from src.llm.deepseek_client import DeepSeekClient, LLMError

    try:
        if client is None:
            client = DeepSeekClient()
        system, user = compliance_prompt(account, title, body, slides_text(slides))
        res = client.chat_json(system, user, schema=LLMComplianceResult, kind="compliance",
                               temperature=0.2, max_tokens=2048)
    except LLMError as e:
        log.warning("llm compliance unavailable: %s", e)
        return [Issue(rule_id="llm_review", severity="info", field="body", message=f"LLM审核不可用：{e}")]
    return [Issue(rule_id="llm_review", severity=i.severity, field=i.field, message=i.message, excerpt=i.excerpt)
            for i in res.issues]


def _issue_dict(i) -> dict:
    return i.model_dump() if hasattr(i, "model_dump") else dict(i)


def merged_issues(draft: dict) -> list[dict]:
    """Rule/LLM issues plus render warnings, for display and approval/fill checks."""
    return [_issue_dict(i) for i in list(draft.get("compliance") or []) + list(draft.get("render_warnings") or [])]


def unacked_errors(draft: dict) -> list[dict]:
    """Error-severity merged issues when the user has not ticked the compliance acknowledgement.

    The same gate is used by pipeline.approve and by the publisher before filling.
    """
    if draft.get("compliance_ack"):
        return []
    return [i for i in merged_issues(draft) if i.get("severity") == "error"]


def error_keys(issues: list) -> set[tuple]:
    """(rule_id, field, excerpt) of the error-severity issues, used to spot new errors on recheck."""
    out = set()
    for i in issues or []:
        d = _issue_dict(i)
        if d.get("severity") == "error":
            out.add((d.get("rule_id", ""), d.get("field", ""), d.get("excerpt", "")))
    return out


def review(title: str, body: str, hashtags: list[str], slides: list, account: AccountConfig,
           client=None, use_llm: bool = False) -> list[Issue]:
    issues = rule_check(title, body, hashtags, slides, account)
    if use_llm:
        issues += llm_check(client, account, title, body, slides)
    return issues
