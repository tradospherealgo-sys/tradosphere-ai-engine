"""Modular multi-provider LLM registry with secret isolation, timeouts, and health checks."""

from __future__ import annotations

from datetime import datetime, timezone
import asyncio
import json
import logging
import time
from typing import TYPE_CHECKING, Any, Literal, Protocol, runtime_checkable

import httpx
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from app.ai.schemas import AiProviderResponse, AiProviderStatusItem
from app.ai.url_security import (
    STANDARD_CLOUD_PROVIDERS,
    AiProviderUrlError,
    build_secure_provider_http_client,
    validate_provider_base_url,
)
from app.core.logging import redact_secrets
from app.config import Settings
from app.database.models import RuntimeSettingRecord

if TYPE_CHECKING:
    from app.database.session import DatabaseManager

logger = logging.getLogger(__name__)


AiErrorCategory = Literal[
    "auth_error",
    "rate_limited",
    "timeout",
    "network_error",
    "invalid_request",
    "model_unavailable",
    "server_error",
    "redirect_blocked",
    "malformed_response",
    "config_error",
    "unknown",
]


def _classify_http_status(status_code: int) -> AiErrorCategory:
    if status_code in (401, 403):
        return "auth_error"
    if status_code == 404:
        return "model_unavailable"
    if status_code == 429:
        return "rate_limited"
    if status_code in (400, 422):
        return "invalid_request"
    if status_code >= 500:
        return "server_error"
    return "unknown"


# Reference per-1M-token USD pricing (input, output) for standard cloud models.
# Unknown, custom, or local models return None (never guessed).
_MODEL_PRICING_PER_1M_USD: dict[str, tuple[float, float]] = {
    "gpt-4o-mini": (0.15, 0.60),
    "gpt-4o": (2.50, 10.00),
    "gemini-2.5-flash-lite": (0.10, 0.40),
    "gemini-2.5-flash": (0.30, 2.50),
    "gemini-3.5-flash-lite": (0.10, 0.40),
    "llama-3.3-70b-versatile": (0.59, 0.79),
    "claude-3-5-haiku-latest": (0.80, 4.00),
    "claude-3-5-sonnet-latest": (3.00, 15.00),
}


def estimate_token_cost_usd(
    model: str, *, prompt_tokens: int, completion_tokens: int
) -> float | None:
    """Return estimated USD cost for known standard models, or None if unknown/local."""
    key = model.strip().lower()
    if "/" in key:
        key = key.split("/", 1)[-1]
    rates = _MODEL_PRICING_PER_1M_USD.get(key)
    if rates is None:
        return None
    in_rate, out_rate = rates
    cost = (max(0, prompt_tokens) * in_rate + max(0, completion_tokens) * out_rate) / 1_000_000.0
    return round(cost, 8)


class AiProviderError(Exception):
    """Sanitized LLM provider failure (never contains API keys)."""

    def __init__(
        self,
        message: str,
        *,
        category: AiErrorCategory = "unknown",
        status_code: int | None = None,
    ) -> None:
        super().__init__(message)
        self.category: AiErrorCategory = category
        self.status_code = status_code


@runtime_checkable
class BaseAiProvider(Protocol):
    """Minimal protocol decoupling research logic from concrete LLM vendors."""

    @property
    def provider_name(self) -> str: ...

    @property
    def model_name(self) -> str: ...

    async def generate_structured_explanation(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        max_output_tokens: int,
        temperature: float,
    ) -> AiProviderResponse: ...


def _extract_json_block(text: str) -> str:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        cleaned = "\n".join(lines).strip()
    return cleaned


# Transient-failure retry policy shared by every provider adapter.
_PROVIDER_MAX_RETRIES = 2
_PROVIDER_RETRY_BACKOFF = (1.0, 2.0)
_PROVIDER_MAX_RETRY_DELAY = 10.0
_RETRYABLE_STATUS = frozenset({408, 409, 425, 429, 500, 502, 503, 504, 529})

async def _post_provider_json(
    *,
    url: str,
    headers: dict[str, str],
    body: dict[str, Any],
    timeout: float,
    provider_id: str,
    allow_non_loopback: bool = False,
    http_client: httpx.AsyncClient | None = None,
) -> httpx.Response:
    """Send a JSON POST to an AI provider safely without redirects, SSRF, or secret leaks."""
    base_url = url.rsplit("/", 1)[0]
    try:
        validate_provider_base_url(
            base_url,
            provider_id=provider_id,
            allow_non_loopback=allow_non_loopback,
            resolve_dns=False,
        )
    except AiProviderUrlError as exc:
        raise AiProviderError(str(exc)) from exc

    owns_client = http_client is None
    client = http_client or build_secure_provider_http_client(
        timeout=timeout,
        provider_id=provider_id,
        allow_non_loopback=allow_non_loopback,
    )
    try:
        attempt = 0
        while True:
            retry_after: float | None = None
            try:
                resp = await client.post(
                    url,
                    headers=headers,
                    json=body,
                    timeout=timeout,
                    follow_redirects=False,
                )
            except httpx.InvalidURL as exc:
                raise AiProviderError(
                    "Malformed AI provider base_url", category="config_error"
                ) from exc
            except httpx.TimeoutException as exc:
                if attempt >= _PROVIDER_MAX_RETRIES:
                    raise AiProviderError(
                        "AI provider request timed out", category="timeout"
                    ) from exc
            except httpx.TransportError as exc:
                if isinstance(exc.__cause__, AiProviderUrlError):
                    raise AiProviderError(
                        str(exc.__cause__), category="config_error"
                    ) from exc
                if attempt >= _PROVIDER_MAX_RETRIES:
                    raise AiProviderError(
                        f"AI provider network error ({type(exc).__name__})",
                        category="network_error",
                    ) from exc
            except AiProviderUrlError as exc:
                raise AiProviderError(str(exc), category="config_error") from exc
            else:
                if 300 <= resp.status_code < 400:
                    raise AiProviderError(
                        "AI provider redirects are not allowed for security",
                        category="redirect_blocked",
                        status_code=resp.status_code,
                    )
                retryable = resp.status_code in _RETRYABLE_STATUS or resp.status_code >= 500
                if resp.status_code < 400:
                    return resp
                if not retryable or attempt >= _PROVIDER_MAX_RETRIES:
                    detail = ""
                    try:
                        err_json = resp.json()
                        if isinstance(err_json, dict):
                            err_obj = err_json.get("error")
                            if isinstance(err_obj, dict):
                                msg = err_obj.get("message") or err_obj.get("type")
                                if msg:
                                    detail = f": {redact_secrets(str(msg))[:160]}"
                            elif isinstance(err_obj, str) and err_obj:
                                detail = f": {redact_secrets(err_obj)[:160]}"
                    except Exception:
                        pass
                    raise AiProviderError(
                        f"AI provider returned HTTP {resp.status_code}{detail}",
                        category=_classify_http_status(resp.status_code),
                        status_code=resp.status_code,
                    )
                raw_ra = resp.headers.get("retry-after")
                try:
                    retry_after = float(raw_ra) if raw_ra is not None else None
                except ValueError:
                    retry_after = None
            # Transient failure: bounded backoff, then retry.
            delay = retry_after if retry_after is not None else _PROVIDER_RETRY_BACKOFF[attempt]
            attempt += 1
            logger.warning(
                "AI provider %s transient failure; retry %d/%d in %.1fs",
                provider_id,
                attempt,
                _PROVIDER_MAX_RETRIES,
                min(delay, _PROVIDER_MAX_RETRY_DELAY),
            )
            await asyncio.sleep(min(delay, _PROVIDER_MAX_RETRY_DELAY))
    finally:
        if owns_client:
            await client.aclose()


class OpenAiCompatibleProvider:
    """Async OpenAI-compatible chat completions adapter (OpenAI, Groq, OpenRouter, local)."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        model: str,
        base_url: str = "https://api.openai.com/v1",
        timeout_seconds: float = 15.0,
        provider_id: str = "openai_compatible",
        requires_api_key: bool = True,
        allow_non_loopback: bool = False,
        extra_headers: dict[str, str] | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        clean_key = (api_key or "").strip()
        if requires_api_key and not clean_key:
            raise ValueError("api_key must be non-empty")
        self._api_key = clean_key or None
        self._model = model.strip()
        self._provider_id = provider_id
        self._allow_non_loopback = allow_non_loopback
        self._base_url = validate_provider_base_url(
            base_url,
            provider_id=provider_id,
            allow_non_loopback=allow_non_loopback,
            resolve_dns=False,
        )
        self._timeout = timeout_seconds
        self._extra_headers = dict(extra_headers or {})
        self._http_client = http_client

    @property
    def provider_name(self) -> str:
        return self._provider_id

    @property
    def model_name(self) -> str:
        return self._model

    async def generate_structured_explanation(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        max_output_tokens: int,
        temperature: float,
    ) -> AiProviderResponse:
        started = time.monotonic()
        url = f"{self._base_url}/chat/completions"
        headers: dict[str, str] = {"Content-Type": "application/json", **self._extra_headers}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"

        body: dict[str, Any] = {
            "model": self._model,
            "temperature": temperature,
            "max_tokens": max_output_tokens,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }

        resp = await _post_provider_json(
            url=url,
            headers=headers,
            body=body,
            timeout=self._timeout,
            provider_id=self._provider_id,
            allow_non_loopback=self._allow_non_loopback,
            http_client=self._http_client,
        )

        try:
            payload = resp.json()
            choices = payload["choices"]
            content = str(choices[0]["message"]["content"])
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise AiProviderError(
                "Malformed JSON response from AI provider", category="malformed_response"
            ) from exc

        usage = payload.get("usage") if isinstance(payload, dict) else {}
        if not isinstance(usage, dict):
            usage = {}
        p_tok = int(usage.get("prompt_tokens", 0) or 0)
        c_tok = int(usage.get("completion_tokens", 0) or 0)
        latency = (time.monotonic() - started) * 1000.0
        return AiProviderResponse(
            provider=self.provider_name,
            model=self._model,
            content=_extract_json_block(content),
            prompt_tokens=p_tok,
            completion_tokens=c_tok,
            total_tokens=int(usage.get("total_tokens", 0) or 0),
            latency_ms=latency,
            estimated_cost_usd=estimate_token_cost_usd(
                self._model, prompt_tokens=p_tok, completion_tokens=c_tok
            ),
        )


class AnthropicProvider:
    """Async Anthropic Messages API adapter."""

    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        base_url: str = "https://api.anthropic.com/v1",
        timeout_seconds: float = 15.0,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        if not api_key.strip():
            raise ValueError("api_key must be non-empty")
        self._api_key = api_key.strip()
        self._model = model.strip()
        self._base_url = validate_provider_base_url(
            base_url, provider_id="anthropic", resolve_dns=False
        )
        self._timeout = timeout_seconds
        self._http_client = http_client

    @property
    def provider_name(self) -> str:
        return "anthropic"

    @property
    def model_name(self) -> str:
        return self._model

    async def generate_structured_explanation(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        max_output_tokens: int,
        temperature: float,
    ) -> AiProviderResponse:
        started = time.monotonic()
        url = f"{self._base_url}/messages"
        headers = {
            "x-api-key": self._api_key,
            "anthropic-version": "2023-06-01",
            "Content-Type": "application/json",
        }
        legacy_model = self._model.startswith(("claude-3", "claude-2", "claude-instant"))
        body: dict[str, Any] = {
            "model": self._model,
            "system": system_prompt,
            "messages": [{"role": "user", "content": user_prompt}],
        }
        if legacy_model:
            body["max_tokens"] = max_output_tokens
            body["temperature"] = temperature
        else:
            # Current Claude models reject sampling parameters (400) and always think;
            # low effort keeps this short grounded explanation cheap, and max_tokens
            # leaves room for thinking so the JSON answer is never cut off.
            body["max_tokens"] = max(max_output_tokens, 4096)
            body["output_config"] = {"effort": "low"}

        resp = await _post_provider_json(
            url=url,
            headers=headers,
            body=body,
            timeout=self._timeout,
            provider_id="anthropic",
            http_client=self._http_client,
        )

        try:
            payload = resp.json()
            blocks = payload["content"]
            text_parts = [
                str(b.get("text", ""))
                for b in blocks
                if isinstance(b, dict) and b.get("type") == "text"
            ]
            content = "\n".join(text_parts)
        except (ValueError, KeyError, TypeError) as exc:
            raise AiProviderError(
                "Malformed JSON response from AI provider", category="malformed_response"
            ) from exc
        stop_reason = payload.get("stop_reason") if isinstance(payload, dict) else None
        if stop_reason == "refusal":
            raise AiProviderError(
                "Anthropic declined the request (stop_reason=refusal)",
                category="invalid_request",
            )
        if not content.strip():
            raise AiProviderError(
                f"Anthropic returned no text (stop_reason={stop_reason})",
                category="malformed_response",
            )

        usage = payload.get("usage") if isinstance(payload, dict) else {}
        if not isinstance(usage, dict):
            usage = {}
        p_tok = int(usage.get("input_tokens", 0) or 0)
        c_tok = int(usage.get("output_tokens", 0) or 0)
        latency = (time.monotonic() - started) * 1000.0
        return AiProviderResponse(
            provider=self.provider_name,
            model=self._model,
            content=_extract_json_block(content),
            prompt_tokens=p_tok,
            completion_tokens=c_tok,
            total_tokens=p_tok + c_tok,
            latency_ms=latency,
            estimated_cost_usd=estimate_token_cost_usd(
                self._model, prompt_tokens=p_tok, completion_tokens=c_tok
            ),
        )


class GeminiProvider:
    """Async Google Gemini native generateContent API adapter."""

    def __init__(
        self,
        *,
        api_key: str,
        model: str = "gemini-3.5-flash-lite",
        base_url: str = "https://generativelanguage.googleapis.com/v1beta",
        timeout_seconds: float = 15.0,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        if not api_key.strip():
            raise ValueError("api_key must be non-empty")
        self._api_key = api_key.strip()
        self._model = model.strip()
        self._base_url = validate_provider_base_url(
            base_url, provider_id="gemini", resolve_dns=False
        )
        self._timeout = timeout_seconds
        self._http_client = http_client

    @property
    def provider_name(self) -> str:
        return "gemini"

    @property
    def model_name(self) -> str:
        return self._model

    async def generate_structured_explanation(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        max_output_tokens: int,
        temperature: float,
    ) -> AiProviderResponse:
        started = time.monotonic()
        url = f"{self._base_url}/models/{self._model}:generateContent"
        headers = {
            "x-goog-api-key": self._api_key,
            "Content-Type": "application/json",
        }
        body: dict[str, Any] = {
            "systemInstruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": {
                "temperature": temperature,
                "maxOutputTokens": max_output_tokens,
                "responseMimeType": "application/json",
            },
        }

        resp = await _post_provider_json(
            url=url,
            headers=headers,
            body=body,
            timeout=self._timeout,
            provider_id="gemini",
            http_client=self._http_client,
        )

        try:
            payload = resp.json()
            candidates = payload["candidates"]
            parts = candidates[0]["content"]["parts"]
            text_parts = [str(p.get("text", "")) for p in parts if isinstance(p, dict)]
            content = "\n".join(text_parts)
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise AiProviderError(
                "Malformed JSON response from AI provider", category="malformed_response"
            ) from exc

        usage = payload.get("usageMetadata") if isinstance(payload, dict) else {}
        if not isinstance(usage, dict):
            usage = {}
        p_tok = int(usage.get("promptTokenCount", 0) or 0)
        c_tok = int(usage.get("candidatesTokenCount", 0) or 0)
        t_tok = int(usage.get("totalTokenCount", p_tok + c_tok) or (p_tok + c_tok))
        latency = (time.monotonic() - started) * 1000.0
        return AiProviderResponse(
            provider=self.provider_name,
            model=self._model,
            content=_extract_json_block(content),
            prompt_tokens=p_tok,
            completion_tokens=c_tok,
            total_tokens=t_tok,
            latency_ms=latency,
            estimated_cost_usd=estimate_token_cost_usd(
                self._model, prompt_tokens=p_tok, completion_tokens=c_tok
            ),
        )


def parse_structured_interpretation(raw_content: str) -> dict[str, Any]:
    """Validate JSON object strictly before constructing AiStructuredInterpretation."""
    try:
        parsed = json.loads(_extract_json_block(raw_content))
    except ValueError as exc:
        raise AiProviderError(
            "AI provider did not return valid JSON", category="malformed_response"
        ) from exc
    if not isinstance(parsed, dict):
        raise AiProviderError(
            "AI provider JSON root must be an object", category="malformed_response"
        )
    return parsed


_PROVIDER_CATALOGUE: tuple[dict[str, Any], ...] = (
    {
        "provider_id": "openai",
        "display_name": "OpenAI GPT",
        "adapter_type": "openai_chat",
        "requires_api_key": True,
    },
    {
        "provider_id": "gemini",
        "display_name": "Google Gemini",
        "adapter_type": "gemini_native",
        "requires_api_key": True,
    },
    {
        "provider_id": "anthropic",
        "display_name": "Anthropic Claude",
        "adapter_type": "anthropic_messages",
        "requires_api_key": True,
    },
    {
        "provider_id": "groq",
        "display_name": "Groq",
        "adapter_type": "openai_compatible",
        "requires_api_key": True,
    },
    {
        "provider_id": "openrouter",
        "display_name": "OpenRouter",
        "adapter_type": "openai_compatible",
        "requires_api_key": True,
    },
    {
        "provider_id": "openai_compatible",
        "display_name": "Custom OpenAI-Compatible",
        "adapter_type": "openai_compatible",
        "requires_api_key": True,
    },
    {
        "provider_id": "local_openai",
        "display_name": "Local OpenAI-Compatible",
        "adapter_type": "openai_compatible",
        "requires_api_key": False,
    },
)


class AiProviderRegistry:
    """Centralized registry managing 7 provider adapters, health checks, and usage telemetry."""

    def __init__(
        self,
        settings: Settings,
        *,
        http_client: httpx.AsyncClient | None = None,
        database_manager: DatabaseManager | None = None,
    ) -> None:
        self._settings = settings
        self._http_client = http_client
        self._db = database_manager
        self._loaded_from_db = False
        self._default_active_provider: str = (
            settings.ai_provider if settings.ai_enabled else "disabled"
        )
        self._active_provider: str = self._default_active_provider
        self._model_overrides: dict[str, str] = {}
        self._base_url_overrides: dict[str, str] = {}
        self._telemetry: dict[str, dict[str, Any]] = {
            item["provider_id"]: {
                "last_health_ok": None,
                "last_checked_at": None,
                "last_latency_ms": None,
                "last_error": None,
                "last_error_category": None,
                "total_requests": 0,
                "total_tokens": 0,
                "total_cost_usd": None,
            }
            for item in _PROVIDER_CATALOGUE
        }
        if self._db is not None and self._db.enabled and self._db.ensure_connected().connected:
            try:
                self.load_persisted_selection_sync()
            except Exception as exc:
                logger.warning(
                    "Unable to hydrate persisted AI provider selection (%s); using configured default",
                    type(exc).__name__,
                )

    @property
    def active_provider_id(self) -> str:
        return self._active_provider

    def _pick_provider_value(
        self,
        provider_id: str,
        *,
        specific_field: str,
        specific_value: str,
        legacy_field: str,
        legacy_value: str,
    ) -> str:
        fields_set = self._settings.model_fields_set
        if specific_field in fields_set:
            return specific_value
        if self._settings.ai_provider == provider_id and legacy_field in fields_set:
            return legacy_value
        return specific_value

    def _resolve_credentials(self, provider_id: str) -> tuple[str | None, str, str]:
        s = self._settings
        fallback_key = s.ai_api_key.get_secret_value() if s.ai_api_key else None
        if provider_id == "openai":
            key = s.openai_api_key.get_secret_value() if s.openai_api_key else (
                fallback_key if s.ai_provider == "openai" else None
            )
            base_url = self._base_url_overrides.get(
                provider_id,
                self._pick_provider_value(
                    provider_id,
                    specific_field="openai_base_url",
                    specific_value=s.openai_base_url,
                    legacy_field="ai_api_base_url",
                    legacy_value=s.ai_api_base_url,
                ),
            )
            model = self._model_overrides.get(
                provider_id,
                self._pick_provider_value(
                    provider_id,
                    specific_field="openai_model",
                    specific_value=s.openai_model,
                    legacy_field="ai_model",
                    legacy_value=s.ai_model,
                ),
            )
            return key, base_url, model
        if provider_id == "gemini":
            key = s.gemini_api_key.get_secret_value() if s.gemini_api_key else (
                fallback_key if s.ai_provider == "gemini" else None
            )
            base_url = self._base_url_overrides.get(
                provider_id,
                self._pick_provider_value(
                    provider_id,
                    specific_field="gemini_base_url",
                    specific_value=s.gemini_base_url,
                    legacy_field="ai_api_base_url",
                    legacy_value=s.ai_api_base_url,
                ),
            )
            model = self._model_overrides.get(
                provider_id,
                self._pick_provider_value(
                    provider_id,
                    specific_field="gemini_model",
                    specific_value=s.gemini_model,
                    legacy_field="ai_model",
                    legacy_value=s.ai_model,
                ),
            )
            return key, base_url, model
        if provider_id == "anthropic":
            key = s.anthropic_api_key.get_secret_value() if s.anthropic_api_key else (
                fallback_key if s.ai_provider == "anthropic" else None
            )
            base_url = self._base_url_overrides.get(
                provider_id,
                self._pick_provider_value(
                    provider_id,
                    specific_field="anthropic_base_url",
                    specific_value=s.anthropic_base_url,
                    legacy_field="ai_api_base_url",
                    legacy_value=s.ai_api_base_url,
                ),
            )
            model = self._model_overrides.get(
                provider_id,
                self._pick_provider_value(
                    provider_id,
                    specific_field="anthropic_model",
                    specific_value=s.anthropic_model,
                    legacy_field="ai_model",
                    legacy_value=s.ai_model,
                ),
            )
            return key, base_url, model
        if provider_id == "groq":
            key = s.groq_api_key.get_secret_value() if s.groq_api_key else (
                fallback_key if s.ai_provider == "groq" else None
            )
            base_url = self._base_url_overrides.get(provider_id, s.groq_base_url)
            model = self._model_overrides.get(
                provider_id,
                self._pick_provider_value(
                    provider_id,
                    specific_field="groq_model",
                    specific_value=s.groq_model,
                    legacy_field="ai_model",
                    legacy_value=s.ai_model,
                ),
            )
            return key, base_url, model
        if provider_id == "openrouter":
            key = s.openrouter_api_key.get_secret_value() if s.openrouter_api_key else (
                fallback_key if s.ai_provider == "openrouter" else None
            )
            base_url = self._base_url_overrides.get(provider_id, s.openrouter_base_url)
            model = self._model_overrides.get(
                provider_id,
                self._pick_provider_value(
                    provider_id,
                    specific_field="openrouter_model",
                    specific_value=s.openrouter_model,
                    legacy_field="ai_model",
                    legacy_value=s.ai_model,
                ),
            )
            return key, base_url, model
        if provider_id == "local_openai":
            key = s.local_ai_api_key.get_secret_value() if s.local_ai_api_key else (
                fallback_key if s.ai_provider == "local_openai" else None
            )
            base_url = self._base_url_overrides.get(provider_id, s.local_ai_base_url)
            model = self._model_overrides.get(
                provider_id,
                self._pick_provider_value(
                    provider_id,
                    specific_field="local_ai_model",
                    specific_value=s.local_ai_model,
                    legacy_field="ai_model",
                    legacy_value=s.ai_model,
                ),
            )
            return key, base_url, model
        # openai_compatible
        key = fallback_key
        base_url = self._base_url_overrides.get(provider_id, s.ai_api_base_url)
        model = self._model_overrides.get(provider_id, s.ai_model)
        return key, base_url, model

    def is_configured(self, provider_id: str) -> bool:
        key, _, _ = self._resolve_credentials(provider_id)
        if provider_id == "local_openai":
            return self._settings.local_ai_enabled
        return bool(key and key.strip())

    def get_secret_for_provider(self, provider_id: str) -> str | None:
        key, _, _ = self._resolve_credentials(provider_id)
        return key

    def build_provider(self, provider_id: str | None = None) -> BaseAiProvider | None:
        target = provider_id or self._active_provider
        if target == "disabled":
            return None
        key, base_url, model = self._resolve_credentials(target)
        timeout = self._settings.ai_timeout_seconds

        if target in {"openai", "groq", "openrouter", "openai_compatible"}:
            if not key:
                return None
            validate_provider_base_url(
                base_url,
                provider_id=target,
                resolve_dns=False,
            )
            extra_headers = (
                {"X-Title": "Tradosphere AI"} if target == "openrouter" else None
            )
            return OpenAiCompatibleProvider(
                api_key=key,
                model=model,
                base_url=base_url,
                timeout_seconds=timeout,
                provider_id=target,
                requires_api_key=True,
                extra_headers=extra_headers,
                http_client=self._http_client,
            )
        if target == "local_openai":
            if not self.is_configured("local_openai"):
                return None
            validate_provider_base_url(
                base_url,
                provider_id="local_openai",
                allow_non_loopback=self._settings.local_ai_allow_non_loopback,
                resolve_dns=(self._http_client is None),
            )
            return OpenAiCompatibleProvider(
                api_key=key,
                model=model,
                base_url=base_url,
                timeout_seconds=timeout,
                provider_id="local_openai",
                requires_api_key=False,
                allow_non_loopback=self._settings.local_ai_allow_non_loopback,
                http_client=self._http_client,
            )
        if target == "anthropic":
            if not key:
                return None
            validate_provider_base_url(base_url, provider_id="anthropic", resolve_dns=False)
            return AnthropicProvider(
                api_key=key,
                model=model,
                base_url=base_url,
                timeout_seconds=timeout,
                http_client=self._http_client,
            )
        if target == "gemini":
            if not key:
                return None
            validate_provider_base_url(base_url, provider_id="gemini", resolve_dns=False)
            return GeminiProvider(
                api_key=key,
                model=model,
                base_url=base_url,
                timeout_seconds=timeout,
                http_client=self._http_client,
            )
        return None

    def get_execution_chain(self) -> list[str]:
        """Return active provider followed by explicit fallbacks ONLY when allowed."""
        if self._active_provider == "disabled":
            return []
        chain = [self._active_provider]
        if self._settings.ai_allow_fallback:
            for fb in self._settings.ai_fallback_providers:
                if fb != self._active_provider and fb not in chain and self.is_configured(fb):
                    chain.append(fb)
        return chain

    _SETTING_KEY = "ai_provider_selection"

    def load_persisted_selection_sync(self) -> bool:
        """Load non-secret runtime AI provider selection from database if available."""
        if self._db is None or not self._db.enabled:
            self._loaded_from_db = True
            return False
        with self._db.session() as session:
            rec = session.scalar(
                select(RuntimeSettingRecord).where(
                    RuntimeSettingRecord.setting_key == self._SETTING_KEY
                )
            )
            if rec is None or not isinstance(rec.value_json, dict):
                self._loaded_from_db = True
                return False

            payload = rec.value_json
            known = {item["provider_id"] for item in _PROVIDER_CATALOGUE} | {"disabled"}
            persisted_provider = str(payload.get("active_provider") or "").strip()
            raw_models = payload.get("model_overrides") or {}
            raw_urls = payload.get("base_url_overrides") or {}

            if persisted_provider not in known:
                logger.warning(
                    "Ignoring unknown persisted AI provider %r; keeping configured primary %r",
                    persisted_provider,
                    self._default_active_provider,
                )
                self._loaded_from_db = True
                return False

            if persisted_provider != "disabled" and not self.is_configured(persisted_provider):
                logger.warning(
                    "Persisted AI provider %r is not configured/available; preserving primary provider %r",
                    persisted_provider,
                    self._default_active_provider,
                )
                self._loaded_from_db = True
                return False

            next_models: dict[str, str] = {}
            if isinstance(raw_models, dict):
                for pid, mod in raw_models.items():
                    if (
                        isinstance(pid, str)
                        and pid in known
                        and pid != "disabled"
                        and isinstance(mod, str)
                        and mod.strip()
                    ):
                        next_models[pid] = mod.strip()

            next_urls: dict[str, str] = {}
            if isinstance(raw_urls, dict):
                for pid, burl in raw_urls.items():
                    if (
                        isinstance(pid, str)
                        and pid in known
                        and pid not in STANDARD_CLOUD_PROVIDERS
                        and pid != "disabled"
                        and isinstance(burl, str)
                        and burl.strip()
                    ):
                        try:
                            next_urls[pid] = validate_provider_base_url(
                                burl.strip(),
                                provider_id=pid,
                                allow_non_loopback=self._settings.local_ai_allow_non_loopback,
                                resolve_dns=False,
                            )
                        except AiProviderUrlError:
                            continue

            self._model_overrides = next_models
            self._base_url_overrides = next_urls
            self._active_provider = persisted_provider
            self._loaded_from_db = True
            return True

    def save_persisted_selection_sync(self) -> None:
        """Persist non-secret AI provider selection and overrides to database."""
        if self._db is None or not self._db.enabled:
            return
        now = datetime.now(timezone.utc)
        # Never persist secrets or standard cloud URL overrides
        data: dict[str, Any] = {
            "active_provider": self._active_provider,
            "model_overrides": dict(self._model_overrides),
            "base_url_overrides": {
                k: v
                for k, v in self._base_url_overrides.items()
                if k not in STANDARD_CLOUD_PROVIDERS
            },
        }
        with self._db.session() as session:
            rec = session.scalar(
                select(RuntimeSettingRecord).where(
                    RuntimeSettingRecord.setting_key == self._SETTING_KEY
                )
            )
            if rec is None:
                rec = RuntimeSettingRecord(
                    setting_key=self._SETTING_KEY,
                    value_json=data,
                    updated_at=now,
                )
                session.add(rec)
            else:
                rec.value_json = data
                rec.updated_at = now
            session.flush()

    def snapshot_selection_state(self) -> tuple[str, dict[str, str], dict[str, str]]:
        return (
            self._active_provider,
            dict(self._model_overrides),
            dict(self._base_url_overrides),
        )

    def restore_selection_state(
        self, state: tuple[str, dict[str, str], dict[str, str]]
    ) -> None:
        active, models, urls = state
        self._active_provider = active
        self._model_overrides = dict(models)
        self._base_url_overrides = dict(urls)

    def select_provider(
        self,
        *,
        provider_id: str,
        model: str | None = None,
        base_url: str | None = None,
        persist: bool = True,
    ) -> list[AiProviderStatusItem]:
        known = {item["provider_id"] for item in _PROVIDER_CATALOGUE} | {"disabled"}
        if provider_id not in known:
            raise ValueError(f"Unsupported AI provider '{provider_id}'")

        validated_base_url: str | None = None
        clean_model: str | None = None
        if provider_id != "disabled":
            if not self.is_configured(provider_id):
                raise ValueError(
                    f"AI provider '{provider_id}' is not configured or unavailable; keeping active provider '{self._active_provider}'"
                )
            if base_url and base_url.strip():
                candidate_url = base_url.strip()
                if provider_id in STANDARD_CLOUD_PROVIDERS:
                    _, configured_base_url, _ = self._resolve_credentials(provider_id)
                    normalized_override = validate_provider_base_url(
                        candidate_url,
                        provider_id=provider_id,
                        resolve_dns=False,
                    )
                    if normalized_override.lower() != configured_base_url.rstrip("/").lower():
                        raise AiProviderUrlError(
                            f"Runtime base_url override is not allowed for provider '{provider_id}'; configure it via environment settings"
                        )
                else:
                    validated_base_url = validate_provider_base_url(
                        candidate_url,
                        provider_id=provider_id,
                        allow_non_loopback=self._settings.local_ai_allow_non_loopback,
                        resolve_dns=(self._http_client is None),
                    )
            if model is not None:
                stripped_model = model.strip()
                if not stripped_model:
                    raise ValueError("model must be non-empty when provided")
                clean_model = stripped_model

        prev_state = self.snapshot_selection_state()
        if validated_base_url is not None:
            self._base_url_overrides[provider_id] = validated_base_url
        if clean_model is not None:
            self._model_overrides[provider_id] = clean_model
        self._active_provider = provider_id

        if persist and self._db is not None and self._db.enabled:
            try:
                self.save_persisted_selection_sync()
            except Exception:
                self.restore_selection_state(prev_state)
                raise
        return self.list_statuses()

    def record_usage(
        self,
        provider_id: str,
        *,
        ok: bool,
        latency_ms: float | None = None,
        tokens: int = 0,
        cost_usd: float | None = None,
        error: str | None = None,
        error_category: str | None = None,
    ) -> None:
        t = self._telemetry.get(provider_id)
        if t is None:
            return
        t["last_checked_at"] = datetime.now(timezone.utc)
        t["last_health_ok"] = ok
        if latency_ms is not None:
            t["last_latency_ms"] = latency_ms
        t["last_error"] = error
        t["last_error_category"] = None if ok else (error_category or ("unknown" if error else None))
        t["total_requests"] += 1
        t["total_tokens"] += max(0, tokens)
        if cost_usd is not None:
            prev = t["total_cost_usd"] or 0.0
            t["total_cost_usd"] = round(prev + max(0.0, cost_usd), 8)

    async def check_health(self, provider_id: str) -> AiProviderStatusItem:
        """Perform a lightweight bounded structured ping against the selected provider."""
        known = {item["provider_id"] for item in _PROVIDER_CATALOGUE}
        if provider_id not in known:
            raise ValueError(f"Unknown provider '{provider_id}'")
        try:
            provider = self.build_provider(provider_id)
        except (AiProviderUrlError, ValueError, httpx.InvalidURL) as exc:
            self.record_usage(
                provider_id, ok=False, error=str(exc), error_category="config_error"
            )
            provider = None
        else:
            if provider is None:
                self.record_usage(
                    provider_id,
                    ok=False,
                    error="Provider credentials or local endpoint not configured",
                    error_category="config_error",
                )
            else:
                try:
                    resp = await provider.generate_structured_explanation(
                        system_prompt='Return ONLY JSON: {"ok": true}',
                        user_prompt='{"ping": true}',
                        max_output_tokens=32,
                        temperature=0.0,
                    )
                    self.record_usage(
                        provider_id,
                        ok=True,
                        latency_ms=resp.latency_ms,
                        tokens=resp.total_tokens,
                        cost_usd=resp.estimated_cost_usd,
                        error=None,
                    )
                except (AiProviderError, AiProviderUrlError, httpx.InvalidURL, ValueError) as exc:
                    cat = exc.category if isinstance(exc, AiProviderError) else "config_error"
                    self.record_usage(
                        provider_id, ok=False, error=str(exc), error_category=cat
                    )

        for status in self.list_statuses():
            if status.provider_id == provider_id:
                return status
        raise ValueError(f"Unknown provider '{provider_id}'")

    def list_statuses(self) -> list[AiProviderStatusItem]:
        statuses: list[AiProviderStatusItem] = []
        for meta in _PROVIDER_CATALOGUE:
            pid = meta["provider_id"]
            _, base_url, model = self._resolve_credentials(pid)
            tel = self._telemetry[pid]
            statuses.append(
                AiProviderStatusItem(
                    provider_id=pid,
                    display_name=meta["display_name"],
                    adapter_type=meta["adapter_type"],
                    configured=self.is_configured(pid),
                    active=self._active_provider == pid,
                    requires_api_key=meta["requires_api_key"],
                    base_url=base_url,
                    model=model,
                    last_health_ok=tel["last_health_ok"],
                    last_checked_at=tel["last_checked_at"],
                    last_latency_ms=tel["last_latency_ms"],
                    last_error=tel["last_error"],
                    last_error_category=tel["last_error_category"],
                    total_requests=tel["total_requests"],
                    total_tokens=tel["total_tokens"],
                    total_cost_usd=tel["total_cost_usd"],
                    supports_structured_json=True,
                    supports_streaming=False,
                    supports_tools=False,
                )
            )
        return statuses


def build_ai_provider(
    settings: Settings,
    *,
    http_client: httpx.AsyncClient | None = None,
) -> BaseAiProvider | None:
    """Create configured AI provider when enabled; returns None when disabled."""
    if not settings.ai_enabled or settings.ai_provider == "disabled":
        return None
    registry = AiProviderRegistry(settings, http_client=http_client)
    return registry.build_provider(settings.ai_provider)
