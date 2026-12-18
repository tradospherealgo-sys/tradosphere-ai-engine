"""Structured logging with automatic secret redaction and bounded rotating file output."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import re

_SECRET_LOG_RE = re.compile(
    r"(Bearer\s+[^\s\"']+|"
    r"Basic\s+[A-Za-z0-9+/=]{6,}|"
    r"sk-[A-Za-z0-9_\-]{8,}|"
    r"AIza[A-Za-z0-9_\-]{12,}|"
    r"gsk_[A-Za-z0-9_\-]{8,}|"
    r"/bot\d+:[A-Za-z0-9_\-]{10,}|"
    r"discord(?:app)?\.com/api/webhooks/[^\s\"']+|"
    r"hooks\.slack\.com/[^\s\"']+|"
    r"(?:x-api-key|x-goog-api-key|api[_-]?key|apikey|api[_-]?secret|secret|password|pgpassword|authorization|token|database_url)\s*[:=]\s*[\"']?[^\s\"',;&]+[\"']?|"
    r"postgres(?:ql)?(?:\+[a-z0-9_.\-]+)?://[^\s\"']+)",
    re.IGNORECASE,
)


def redact_secrets(text: str) -> str:
    """Mask API keys, bearer tokens, and database credentials in log output."""
    return _SECRET_LOG_RE.sub("[REDACTED]", text)


class SecretRedactionFilter(logging.Filter):
    """Logging filter that strips secrets from record messages, args, and stack traces."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
            redacted = redact_secrets(rendered)
            if redacted != rendered:
                record.msg = redacted
                record.args = ()
            if isinstance(record.stack_info, str):
                record.stack_info = redact_secrets(record.stack_info)
        except Exception:
            pass
        return True


class StructuredJsonFormatter(logging.Formatter):
    """Compact single-line JSON log formatter for operational & soak-test auditing."""

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "msg": redact_secrets(record.getMessage()),
        }
        if record.exc_info:
            payload["exc"] = redact_secrets(self.formatException(record.exc_info))
        if isinstance(record.stack_info, str):
            payload["stack"] = redact_secrets(record.stack_info)
        return json.dumps(payload, ensure_ascii=True)


def configure_logging(
    *,
    level: str = "INFO",
    log_dir: Path | str = "logs",
    enable_file: bool = True,
) -> None:
    """Configure bounded rotating file logging and console logging with secret redaction."""
    root = logging.getLogger()
    root.setLevel(getattr(logging, level.upper(), logging.INFO))

    redactor = SecretRedactionFilter()
    formatter = StructuredJsonFormatter()

    # Avoid duplicating handlers across reloads/tests
    for existing in list(root.handlers):
        if getattr(existing, "_tradosphere_managed", False):
            root.removeHandler(existing)

    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(formatter)
    stream_handler.addFilter(redactor)
    setattr(stream_handler, "_tradosphere_managed", True)
    root.addHandler(stream_handler)

    if enable_file:
        try:
            path = Path(log_dir)
            path.mkdir(parents=True, exist_ok=True)
            file_handler = RotatingFileHandler(
                path / "tradosphere.log",
                maxBytes=10 * 1024 * 1024,
                backupCount=5,
                encoding="utf-8",
            )
            file_handler.setFormatter(formatter)
            file_handler.addFilter(redactor)
            setattr(file_handler, "_tradosphere_managed", True)
            root.addHandler(file_handler)
        except OSError:
            pass
