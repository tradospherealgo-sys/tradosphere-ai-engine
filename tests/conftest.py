"""Test-suite isolation from developer and production configuration.

This module runs before any test imports ``app``. It guarantees that:

* no ``.env`` file is loaded (``TRADOSPHERE_ENV_FILE`` is set to empty),
* no shell environment variable that maps to a ``Settings`` field leaks in
  (for example a real ``GEMINI_API_KEY`` or ``DATABASE_URL``),
* every log file is written to a throwaway directory, never ``logs/``.

PostgreSQL integration tests opt in through ``TEST_DATABASE_URL`` only; see
``tests/test_postgres_integration.py``.
"""

from __future__ import annotations

import os
import tempfile

# --- Must run before ``app`` is imported anywhere -------------------------------
os.environ["TRADOSPHERE_ENV_FILE"] = ""
_TEST_LOG_DIR = tempfile.mkdtemp(prefix="tradosphere-test-logs-")

from app.config import Settings  # noqa: E402  (import after env isolation on purpose)

_SETTINGS_ENV_NAMES = {name.upper() for name in Settings.model_fields} | {"ALEMBIC_DATABASE_URL"}
for _name in list(os.environ):
    if _name.upper() in _SETTINGS_ENV_NAMES:
        del os.environ[_name]

os.environ["LOG_DIR"] = _TEST_LOG_DIR
# The auto-provisioned API token would write .runtime/ in the repo; tests opt in explicitly.
os.environ["LOCAL_API_TOKEN_AUTO"] = "false"
# ------------------------------------------------------------------------------

import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _forbid_settings_env_leaks(monkeypatch: pytest.MonkeyPatch) -> None:
    """Re-strip settings variables a previous test may have exported."""
    for name in list(os.environ):
        if name.upper() in _SETTINGS_ENV_NAMES and name.upper() not in {"LOG_DIR", "LOCAL_API_TOKEN_AUTO"}:
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LOG_DIR", _TEST_LOG_DIR)
    monkeypatch.setenv("LOCAL_API_TOKEN_AUTO", "false")
