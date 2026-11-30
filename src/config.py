"""Paths, environment settings and account config."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

import yaml
from dotenv import load_dotenv
from pydantic import BaseModel, Field

ROOT = Path(__file__).resolve().parents[1]

load_dotenv(ROOT / ".env")

# XHS_DATA_DIR lets verify scripts point the DB/images at a temp dir.
DATA_DIR = Path(os.environ["XHS_DATA_DIR"]).resolve() if os.environ.get("XHS_DATA_DIR") else ROOT / "data"
DB_PATH = DATA_DIR / "app.db"
IMAGES_DIR = DATA_DIR / "images"
PREVIEW_DIR = DATA_DIR / "preview"    # 风格预览 output; never referenced by drafts
SCREENSHOTS_DIR = DATA_DIR / "screenshots"
PROFILE_DIR = DATA_DIR / "browser-profile"
LOGS_DIR = ROOT / "logs"
JOB_LOGS_DIR = LOGS_DIR / "jobs"
ACCOUNT_PATH = ROOT / "config" / "account.yaml"          # personal config, gitignored
ACCOUNT_EXAMPLE_PATH = ROOT / "config" / "account.example.yaml"   # shipped example


def ensure_dirs() -> None:
    for d in (DATA_DIR, IMAGES_DIR, SCREENSHOTS_DIR, PROFILE_DIR, LOGS_DIR, JOB_LOGS_DIR):
        d.mkdir(parents=True, exist_ok=True)


def _env_bool(name: str, default: bool = False) -> bool:
    v = os.environ.get(name)
    if v is None:
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "").strip())
    except ValueError:
        return default


@dataclass
class Settings:
    deepseek_api_key: str | None = None
    deepseek_base_url: str = "https://api.deepseek.com"
    deepseek_model: str = "deepseek-flash"
    deepseek_thinking: str = "disabled"
    llm_mock: bool = False
    llm_mock_malformed: bool = False
    publish_wait_minutes: int = 30
    login_wait_minutes: int = 5


def get_settings() -> Settings:
    key = (os.environ.get("DEEPSEEK_API_KEY") or "").strip() or None
    return Settings(
        deepseek_api_key=key,
        deepseek_base_url=os.environ.get("DEEPSEEK_BASE_URL", "").strip() or "https://api.deepseek.com",
        deepseek_model=os.environ.get("DEEPSEEK_MODEL", "").strip() or "deepseek-flash",
        # Empty string means "do not send the thinking field at all".
        deepseek_thinking=os.environ.get("DEEPSEEK_THINKING", "disabled").strip(),
        llm_mock=_env_bool("LLM_MOCK"),
        llm_mock_malformed=_env_bool("LLM_MOCK_MALFORMED"),
        publish_wait_minutes=_env_int("PUBLISH_WAIT_MINUTES", 30),
        login_wait_minutes=_env_int("LOGIN_WAIT_MINUTES", 5),
    )


class StyleConfig(BaseModel):
    brand: str = ""
    accent_color: str = "#3B82F6"     # not used by the built-in styles (each has its own palette)
    footer: str = ""
    default_style: str = "cream_notebook"   # id in src/renderer/styles.py; unknown ids fall back at render time
    masthead: str = ""                # finance_paper masthead; empty = derived from brand


class AccountConfig(BaseModel):
    account_name: str
    niche: str
    target_audience: str
    tone: str
    content_pillars: list[str]
    banned_words: list[str] = Field(default_factory=list)
    disclaimer: str
    llm_compliance_check: bool = False
    style: StyleConfig = Field(default_factory=StyleConfig)


def load_account(path: Path | None = None) -> AccountConfig:
    p = path or ACCOUNT_PATH
    if not p.exists():
        # No personal config yet (e.g. a fresh clone): fall back to the shipped example
        # so the app runs out of the box. Copy the example to account.yaml to customise.
        p = ACCOUNT_EXAMPLE_PATH
    with open(p, encoding="utf-8") as f:
        return AccountConfig.model_validate(yaml.safe_load(f))
