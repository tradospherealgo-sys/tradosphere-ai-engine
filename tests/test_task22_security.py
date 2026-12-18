"""Task 22: auto-provisioned local API token and the supervisor shutdown endpoint."""

from __future__ import annotations

from pathlib import Path
import signal
import stat
import os

from fastapi.testclient import TestClient
import pytest

from app.config import Settings
from app.core.api_token import resolve_local_api_token
from app.main import create_app


def _settings(tmp_path: Path, **overrides) -> Settings:
    base = dict(
        app_env="development",
        database_enabled=False,
        market_data_enabled=False,
        strategy_monitor_enabled=False,
        health_watchdog_enabled=False,
        local_api_token_auto=True,
        local_api_token_file=str(tmp_path / "runtime" / "local_api_token"),
        log_dir=str(tmp_path / "logs"),
    )
    base.update(overrides)
    return Settings(**base)


def test_auto_token_is_created_once_with_owner_only_permissions(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    first = resolve_local_api_token(settings)
    second = resolve_local_api_token(settings)
    assert first and len(first) >= 32
    assert first == second  # stable across restarts
    path = Path(settings.local_api_token_file)
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_explicit_token_wins_and_auto_can_be_disabled(tmp_path: Path) -> None:
    assert resolve_local_api_token(_settings(tmp_path, local_api_token="explicit-token-value-123456")) == "explicit-token-value-123456"
    assert resolve_local_api_token(_settings(tmp_path, local_api_token_auto=False)) is None
    assert resolve_local_api_token(_settings(tmp_path, app_env="test")) is None
    assert not Path(_settings(tmp_path).local_api_token_file).exists()


def test_mutations_require_the_auto_token_reads_do_not(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    app = create_app(settings=settings)
    token = Path(settings.local_api_token_file).read_text().strip()
    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        assert client.get("/health/live").status_code == 200
        denied = client.post("/paper/orders", json={})
        assert denied.status_code == 401
        allowed = client.post("/paper/orders", json={}, headers={"X-Tradosphere-Token": token})
        assert allowed.status_code != 401  # passes auth; validation/service errors are fine
        assert token not in denied.text and token not in allowed.text


def test_shutdown_endpoint_hidden_without_supervisor_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TRADOSPHERE_SUPERVISOR_TOKEN", raising=False)
    app = create_app(settings=_settings(tmp_path, local_api_token_auto=False))
    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        assert client.post("/internal/shutdown", headers={"X-Supervisor-Token": ""}).status_code == 404


def test_shutdown_endpoint_requires_exact_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    raised: list[int] = []
    monkeypatch.setattr(signal, "raise_signal", lambda sig: raised.append(sig))
    monkeypatch.setenv("TRADOSPHERE_SUPERVISOR_TOKEN", "per-run-secret-abcdefghijklmnop")
    app = create_app(settings=_settings(tmp_path))  # API token on: shutdown uses its own token
    with TestClient(app, base_url="http://127.0.0.1:8000", client=("127.0.0.1", 50000)) as client:
        assert client.post("/internal/shutdown", headers={"X-Supervisor-Token": "wrong"}).status_code == 404
        ok = client.post("/internal/shutdown", headers={"X-Supervisor-Token": "per-run-secret-abcdefghijklmnop"})
        assert ok.status_code == 202
        import time
        time.sleep(0.4)
    assert raised == [signal.SIGINT]
