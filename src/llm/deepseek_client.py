"""DeepSeek chat client (OpenAI-compatible) with JSON mode, validation and retry."""
from __future__ import annotations

import json
import time

from pydantic import BaseModel, ValidationError

from src.config import Settings, get_settings
from src.llm import mock
from src.logging_setup import setup_logging

log = setup_logging("src.llm.deepseek_client")

RETRY_FEEDBACK = "上次输出不是合法JSON或字段不符合要求：{error}。请只输出修正后的完整JSON。"


class LLMError(Exception):
    pass


class LLMConfigError(LLMError):
    pass


class DeepSeekClient:
    def __init__(self, settings: Settings | None = None):
        self.settings = settings or get_settings()
        self.mock = self.settings.llm_mock
        self._client = None
        if not self.mock:
            if not self.settings.deepseek_api_key:
                raise LLMConfigError("未配置 DEEPSEEK_API_KEY：请复制 .env.example 为 .env 并填入密钥，"
                                     "或设置 LLM_MOCK=1 使用模拟模式。")
            from openai import OpenAI

            self._client = OpenAI(api_key=self.settings.deepseek_api_key,
                                  base_url=self.settings.deepseek_base_url)
        log.info("DeepSeekClient ready mock=%s model=%s key_present=%s", self.mock,
                 self.settings.deepseek_model, bool(self.settings.deepseek_api_key))

    def _complete(self, messages: list[dict], *, kind: str, user: str, temperature: float,
                  max_tokens: int, attempt: int) -> str:
        if self.mock:
            if self.settings.llm_mock_malformed and attempt == 0:
                return "{not json"
            return mock.mock_response(kind, user)
        kwargs: dict = dict(
            model=self.settings.deepseek_model,
            messages=messages,
            response_format={"type": "json_object"},
            temperature=temperature,
            max_tokens=max_tokens,
        )
        if self.settings.deepseek_thinking:
            kwargs["extra_body"] = {"thinking": {"type": self.settings.deepseek_thinking}}
        try:
            resp = self._client.chat.completions.create(**kwargs)
        except Exception as e:  # network / auth / rate limit
            raise LLMError(f"DeepSeek 调用失败：{type(e).__name__}: {e}") from e
        return resp.choices[0].message.content or ""

    def chat_json(self, system: str, user: str, *, schema: type[BaseModel], kind: str,
                  temperature: float = 0.8, max_tokens: int = 4096, max_retries: int = 2) -> BaseModel:
        messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        last_error = ""
        for attempt in range(max_retries + 1):
            t0 = time.monotonic()
            content = self._complete(messages, kind=kind, user=user, temperature=temperature,
                                     max_tokens=max_tokens, attempt=attempt)
            latency = time.monotonic() - t0
            try:
                if not content.strip():
                    raise ValueError("返回内容为空")
                result = schema.model_validate(json.loads(content))
                log.info("llm ok model=%s kind=%s attempt=%d latency=%.2fs mock=%s",
                         self.settings.deepseek_model, kind, attempt, latency, self.mock)
                return result
            except (json.JSONDecodeError, ValidationError, ValueError) as e:
                last_error = str(e)[:800]
                log.warning("llm invalid output model=%s kind=%s attempt=%d latency=%.2fs error=%s; retrying=%s",
                            self.settings.deepseek_model, kind, attempt, latency, last_error.replace("\n", " "),
                            attempt < max_retries)
                messages.append({"role": "assistant", "content": content})
                messages.append({"role": "user", "content": RETRY_FEEDBACK.format(error=last_error)})
        raise LLMError(f"模型连续{max_retries + 1}次输出不合法JSON：{last_error}")
