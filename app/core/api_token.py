"""Local API token resolution: explicit LOCAL_API_TOKEN, else an auto-provisioned file token.

Mutating endpoints (paper orders, risk settings, backtests, AI calls) must not be open to
any process or browser tab that can reach 127.0.0.1. The token is never logged.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
import secrets

from app.config import Settings

logger = logging.getLogger(__name__)

_MIN_TOKEN_LENGTH = 24


def _token_path(settings: Settings) -> Path:
    path = Path(settings.local_api_token_file)
    if not path.is_absolute():
        path = Path(__file__).resolve().parents[2] / path
    return path


def resolve_local_api_token(settings: Settings) -> str | None:
    """Return the token mutating requests must carry, or None when auth is disabled.

    Order: an explicit ``LOCAL_API_TOKEN`` wins; otherwise, unless
    ``LOCAL_API_TOKEN_AUTO=false`` or ``APP_ENV=test``, a random token is read from
    (or created in) ``LOCAL_API_TOKEN_FILE``. If the file cannot be written the app
    still starts, logs a warning and falls back to loopback-only protection.
    """
    if settings.local_api_token is not None:
        value = settings.local_api_token.get_secret_value().strip()
        if value:
            return value
    if not settings.local_api_token_auto or settings.app_env == "test":
        return None
    path = _token_path(settings)
    try:
        if path.is_file():
            existing = path.read_text(encoding="utf-8").strip()
            if len(existing) >= _MIN_TOKEN_LENGTH:
                return existing
        path.parent.mkdir(parents=True, exist_ok=True)
        token = secrets.token_urlsafe(32)
        tmp = path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(token)
        os.replace(tmp, path)
        logger.info("Generated local API token file at %s (mutating requests now require it)", path)
        return token
    except OSError as exc:
        logger.warning(
            "Could not read or create the local API token file (%s); mutations are protected "
            "by loopback binding and origin checks only", type(exc).__name__,
        )
        return None
