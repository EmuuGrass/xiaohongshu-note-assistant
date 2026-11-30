"""Note writing."""
from __future__ import annotations

from src.config import AccountConfig
from src.content.prompts import hints_prompt, note_prompt
from src.content.schemas import HintList, NoteContent, PersonalInput, Topic
from src.llm.deepseek_client import DeepSeekClient


def write_note(client: DeepSeekClient, account: AccountConfig, topic: Topic,
               news_items: list[dict] | None = None, personal: PersonalInput | None = None) -> NoteContent:
    system, user = note_prompt(account, topic, news_items, personal)
    return client.chat_json(system, user, schema=NoteContent, kind="note", temperature=0.8, max_tokens=4096)


def suggest_questions(client: DeepSeekClient, account: AccountConfig, topic: Topic) -> list[str]:
    """3-5 guiding questions that help the author recall a real experience for this topic."""
    system, user = hints_prompt(account, topic)
    res = client.chat_json(system, user, schema=HintList, kind="hints", temperature=0.9, max_tokens=800)
    return [q.strip() for q in res.questions if q.strip()][:5]
