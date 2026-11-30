"""File + stderr logging with API-key redaction (messages and tracebacks)."""
from __future__ import annotations

import logging
import os
import re
import sys
from logging.handlers import RotatingFileHandler

from src.config import LOGS_DIR

_SK_RE = re.compile(r"sk-[A-Za-z0-9]{16,}")
_FMT = "%(asctime)s %(levelname)s [%(name)s] %(message)s"


def redact(text: str) -> str:
    """Mask the current DEEPSEEK_API_KEY value and any sk-... token."""
    if not text:
        return text
    key = (os.environ.get("DEEPSEEK_API_KEY") or "").strip()
    if key and len(key) >= 6:
        text = text.replace(key, "***")
    return _SK_RE.sub("***", text)


class RedactSecretsFilter(logging.Filter):
    """Masks secrets in the message itself, so every handler (also third-party ones) gets a clean msg."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = redact(record.getMessage())
        record.args = None
        return True


class RedactingFormatter(logging.Formatter):
    """Redacts the whole formatted line, including exc_text (tracebacks) and stack_info."""

    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))


def _log_uncaught(exc_type, exc, tb) -> None:
    if issubclass(exc_type, KeyboardInterrupt):
        sys.__excepthook__(exc_type, exc, tb)
        return
    # Through the root logger, so the traceback goes through RedactingFormatter (also into the
    # subprocess stdout/stderr that the UI writes to logs/jobs/).
    logging.getLogger().critical("uncaught exception", exc_info=(exc_type, exc, tb))


def setup_logging(name: str, filename: str = "app.log") -> logging.Logger:
    """Attach handlers to the root logger once per process; return logger `name`."""
    root = logging.getLogger()
    if not getattr(root, "_xhs_configured", False):
        LOGS_DIR.mkdir(parents=True, exist_ok=True)
        secrets = RedactSecretsFilter()
        fmt = RedactingFormatter(_FMT)
        try:  # Windows consoles may be GBK; never crash on emoji in log lines.
            sys.stderr.reconfigure(errors="backslashreplace")  # type: ignore[attr-defined]
        except Exception:
            pass
        fh = RotatingFileHandler(LOGS_DIR / filename, maxBytes=1_000_000, backupCount=3, encoding="utf-8")
        sh = logging.StreamHandler(sys.stderr)
        for h in (fh, sh):
            h.setFormatter(fmt)
            h.addFilter(secrets)
            root.addHandler(h)
        root.setLevel(logging.INFO)
        # Keep third-party HTTP chatter out of our logs.
        for noisy in ("httpx", "httpcore", "openai"):
            logging.getLogger(noisy).setLevel(logging.WARNING)
        sys.excepthook = _log_uncaught
        root._xhs_configured = True  # type: ignore[attr-defined]
    return logging.getLogger(name)
