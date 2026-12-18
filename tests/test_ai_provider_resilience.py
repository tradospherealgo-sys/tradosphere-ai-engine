"""AI provider transport: bounded retries and current Claude request shape."""

from __future__ import annotations

import json

import httpx
import pytest

from app.ai import provider as prov
from app.ai.provider import AiProviderError, AnthropicProvider


@pytest.fixture(autouse=True)
def _fast_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(prov, "_PROVIDER_RETRY_BACKOFF", (0.0, 0.0))


def _anthropic(handler, model: str = "claude-opus-5-5") -> AnthropicProvider:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return AnthropicProvider(api_key="sk-ant-test-key-123456", model=model, http_client=client)


def _ok(text: str = '{"summary": "ok"}') -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "content": [{"type": "thinking", "thinking": ""}, {"type": "text", "text": text}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 120, "output_tokens": 40},
        },
    )


async def _call(p: AnthropicProvider):
    return await p.generate_structured_explanation(
        system_prompt="s", user_prompt="u", max_output_tokens=700, temperature=0.1
    )


@pytest.mark.asyncio
async def test_retries_transient_529_then_succeeds() -> None:
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(529, headers={"retry-after": "0"}) if len(calls) < 3 else _ok()

    resp = await _call(_anthropic(handler))
    assert len(calls) == 3
    assert resp.prompt_tokens == 120 and resp.completion_tokens == 40


@pytest.mark.asyncio
async def test_gives_up_after_bounded_retries_and_does_not_retry_auth_errors() -> None:
    calls: list[int] = []

    def always_503(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(503)

    with pytest.raises(AiProviderError, match="HTTP 503"):
        await _call(_anthropic(always_503))
    assert len(calls) == 1 + prov._PROVIDER_MAX_RETRIES

    calls.clear()

    def unauthorized(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(401)

    with pytest.raises(AiProviderError, match="HTTP 401"):
        await _call(_anthropic(unauthorized))
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_current_claude_request_has_no_sampling_params_and_room_to_think() -> None:
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return _ok()

    resp = await _call(_anthropic(handler))
    body = seen[0]
    assert body["model"] == "claude-opus-5-5"
    assert "temperature" not in body
    assert body["max_tokens"] >= 4096
    assert body["output_config"] == {"effort": "low"}
    assert resp.content  # text block parsed past the thinking block


@pytest.mark.asyncio
async def test_refusal_and_empty_text_become_provider_errors() -> None:
    def refusal(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"content": [], "stop_reason": "refusal", "usage": {}})

    with pytest.raises(AiProviderError, match="refusal"):
        await _call(_anthropic(refusal))


@pytest.mark.asyncio
async def test_error_classification_cost_tracking_and_model_override_persistence(tmp_path) -> None:
    from pathlib import Path
    from alembic import command
    from alembic.config import Config as AlembicConfig
    from app.ai.provider import AiProviderRegistry, estimate_token_cost_usd
    from app.config import Settings
    from app.database.session import DatabaseManager

    def rate_limited(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"retry-after": "0"})

    with pytest.raises(AiProviderError) as exc_rl:
        await _call(_anthropic(rate_limited))
    assert exc_rl.value.category == "rate_limited"

    def missing_model(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404)

    with pytest.raises(AiProviderError) as exc_404:
        await _call(_anthropic(missing_model))
    assert exc_404.value.category == "model_unavailable"

    assert estimate_token_cost_usd("gpt-4o-mini", prompt_tokens=1000, completion_tokens=500) == pytest.approx(0.00045)
    assert estimate_token_cost_usd("local-custom-llama", prompt_tokens=1000, completion_tokens=500) is None

    db_url = f"sqlite:///{(Path(tmp_path) / 'ai_reg.db').as_posix()}"
    cfg = AlembicConfig("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", db_url)
    command.upgrade(cfg, "head")
    db = DatabaseManager(enabled=True, database_url=db_url)
    db.connect()
    try:
        settings = Settings(
            _env_file=None,
            ai_enabled=True,
            ai_provider="openai",
            openai_api_key="sk-test-openai-123456",
            gemini_api_key="AIzaSyTestKey1234567890",
            database_enabled=True,
            database_url=db_url,
        )
        reg1 = AiProviderRegistry(settings, database_manager=db)
        reg1.select_provider(provider_id="gemini", model="gemini-2.5-flash")
        reg2 = AiProviderRegistry(settings, database_manager=db)
        assert reg2.active_provider_id == "gemini"
        gem = next(s for s in reg2.list_statuses() if s.provider_id == "gemini")
        assert gem.model == "gemini-2.5-flash"
        assert gem.supports_structured_json is True
    finally:
        db.close()


@pytest.mark.asyncio
async def test_http_400_extracts_sanitized_upstream_message_without_secret_leak() -> None:
    def bad_request(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={
                "error": {
                    "type": "invalid_request_error",
                    "message": "Your credit balance is too low for key sk-ant-test-key-123456.",
                }
            },
        )

    with pytest.raises(AiProviderError) as exc_400:
        await _call(_anthropic(bad_request))
    msg = str(exc_400.value)
    assert exc_400.value.category == "invalid_request"
    assert "Your credit balance is too low" in msg
    assert "sk-ant-test-key-123456" not in msg
