"""Pydantic models for LLM output plus soft length checks."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

TITLE_MAX = 20
BODY_MAX = 1000
HEADING_MAX = 16
BULLET_MAX = 40
BULLETS_MAX_COUNT = 5


class Topic(BaseModel):
    title: str
    angle: str
    why: str = ""
    pillar: str = ""
    news_refs: list[int] = Field(default_factory=list)   # ids of the news items the topic is based on

    @field_validator("news_refs", mode="before")
    @classmethod
    def _refs_list(cls, v):
        """Accept 12, "12" or "#12"; drop anything else instead of failing the whole topic list."""
        if v is None:
            return []
        if not isinstance(v, list):
            v = [v]
        out = []
        for r in v:
            if isinstance(r, int) and not isinstance(r, bool):
                out.append(r)
            elif isinstance(r, str) and r.strip().lstrip("#").strip().isdigit():
                out.append(int(r.strip().lstrip("#").strip()))
        return out


class TopicList(BaseModel):
    topics: list[Topic] = Field(min_length=1, max_length=10)


class Slide(BaseModel):
    template: Literal["cover", "card", "summary"]
    heading: str                      # cover: big title; card/summary: short heading
    subheading: str = ""              # cover subtitle / card kicker
    bullets: list[str] = []           # card: 2-5 items; summary: 2-4 key points; cover: 0-3 tags
    footer: str = ""                  # summary CTA


class NoteContent(BaseModel):
    title_options: list[str] = Field(min_length=3, max_length=5)
    body: str                          # WITHOUT hashtags; disclaimer appended by reviewer
    hashtags: list[str] = Field(min_length=3, max_length=8)
    slides: list[Slide]

    @field_validator("hashtags")
    @classmethod
    def _normalize_hashtags(cls, v: list[str]) -> list[str]:
        out: list[str] = []
        for t in v:
            t = t.replace("#", "").replace(" ", "").replace("\u3000", "").strip()
            if t and t not in out:
                out.append(t)
        if len(out) < 3:
            raise ValueError("hashtags 去重去空后少于3个")
        return out

    @field_validator("body")
    @classmethod
    def _body_not_empty(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("body 不能为空")
        return v

    @model_validator(mode="after")
    def _check_slides(self) -> "NoteContent":
        s = self.slides
        if len(s) < 5:
            raise ValueError("slides 至少5张：1张cover + 3..8张card + 1张summary")
        if s[0].template != "cover":
            raise ValueError("slides[0].template 必须是 cover")
        if s[-1].template != "summary":
            raise ValueError("最后一张 slides 的 template 必须是 summary")
        middle = s[1:-1]
        if any(x.template != "card" for x in middle):
            raise ValueError("cover 与 summary 之间只能是 card")
        if not 3 <= len(middle) <= 8:
            raise ValueError(f"card 数量必须在3到8之间，当前{len(middle)}")
        return self


class PersonalInput(BaseModel):
    """The author's own experience and views, given before the note is written (all optional)."""
    experience: str = ""      # what I did / which pitfall I hit
    opinion: str = ""         # what I support or doubt, and why
    uncertainty: str = ""     # what I have not figured out yet (turned into a question for readers)
    recent: str = ""          # something that happened recently / a reader's question
    mention_ai: bool = False  # say in the body that the note was drafted with AI and then checked by me

    @field_validator("experience", "opinion", "uncertainty", "recent", mode="before")
    @classmethod
    def _strip(cls, v):
        return (v or "").strip() if isinstance(v, str) else ""

    def is_empty(self) -> bool:
        return not (self.experience or self.opinion or self.uncertainty or self.recent or self.mention_ai)

    def has_material(self) -> bool:
        return bool(self.experience or self.opinion or self.uncertainty or self.recent)


class HintList(BaseModel):
    """Guiding questions that help the author remember a real experience for the chosen topic."""
    questions: list[str] = Field(min_length=3, max_length=8)


class Issue(BaseModel):
    rule_id: str
    severity: Literal["error", "warning", "info"]
    field: Literal["title", "body", "hashtags", "slides"]
    message: str
    excerpt: str = ""


class LLMIssue(BaseModel):
    severity: Literal["error", "warning", "info"] = "warning"
    field: Literal["title", "body", "hashtags", "slides"] = "body"
    excerpt: str = ""
    message: str


class LLMComplianceResult(BaseModel):
    issues: list[LLMIssue] = []


def split_emphasis(text: str | None) -> list[tuple[str, bool]]:
    """Split text on **bold** markers into (segment, is_bold). Unpaired markers are treated as plain text."""
    parts = (text or "").split("**")
    if len(parts) % 2 == 0:
        return [("".join(parts), False)]
    return [(p, i % 2 == 1) for i, p in enumerate(parts) if p]


def strip_emphasis(text: str | None) -> str:
    return "".join(seg for seg, _ in split_emphasis(text))


def compose_post_body(body: str, hashtags: list[str]) -> str:
    return body.rstrip() + "\n\n" + " ".join("#" + t for t in hashtags)


def _slide_dict(s) -> dict:
    return s.model_dump() if hasattr(s, "model_dump") else dict(s)


def length_warnings(title: str, body: str, hashtags: list[str], slides: list) -> list[Issue]:
    issues: list[Issue] = []
    if len(title) > TITLE_MAX:
        issues.append(Issue(rule_id="length_title", severity="warning", field="title",
                            message=f"标题{len(title)}字，超过{TITLE_MAX}字上限", excerpt=title))
    composed = compose_post_body(body, hashtags)
    if len(composed) > BODY_MAX:
        issues.append(Issue(rule_id="length_body", severity="warning", field="body",
                            message=f"正文（含话题）{len(composed)}字，超过{BODY_MAX}字上限"))
    for i, s in enumerate(slides):
        d = _slide_dict(s)
        heading = d.get("heading", "")
        if len(heading) > HEADING_MAX:
            issues.append(Issue(rule_id="length_heading", severity="warning", field="slides",
                                message=f"第{i + 1}张图标题{len(heading)}字，建议不超过{HEADING_MAX}字",
                                excerpt=heading))
        bullets = d.get("bullets") or []
        if len(bullets) > BULLETS_MAX_COUNT:
            issues.append(Issue(rule_id="length_bullets", severity="warning", field="slides",
                                message=f"第{i + 1}张图有{len(bullets)}条要点，建议不超过{BULLETS_MAX_COUNT}条"))
        for b in bullets:
            plain = strip_emphasis(b)
            if len(plain) > BULLET_MAX:
                issues.append(Issue(rule_id="length_bullet", severity="warning", field="slides",
                                    message=f"第{i + 1}张图有要点{len(plain)}字，建议不超过{BULLET_MAX}字",
                                    excerpt=plain[:30]))
    return issues
