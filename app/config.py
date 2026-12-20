"""Validated application configuration loaded from environment variables."""

from __future__ import annotations

import json
import os
from functools import lru_cache
from typing import Annotated, Any, Literal

from pydantic import AliasChoices, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from app.core.security import is_loopback_host


def _parse_str_list(value: Any) -> Any:
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return []
        if stripped.startswith("["):
            decoded = json.loads(stripped)
            if not isinstance(decoded, list):
                raise ValueError("Expected JSON array for list setting")
            return [str(item).strip() for item in decoded if str(item).strip()]
        return [item.strip() for item in stripped.split(",") if item.strip()]
    if isinstance(value, (list, tuple)):
        return [str(item).strip() for item in value if str(item).strip()]
    return value


def _resolve_env_file() -> str | None:
    """Return the dotenv path to load.

    ``TRADOSPHERE_ENV_FILE`` overrides the default ``.env``; set it to an empty
    string (as the test suite does) to load no dotenv file at all.
    """
    override = os.environ.get("TRADOSPHERE_ENV_FILE")
    if override is None:
        return ".env"
    cleaned = override.strip()
    return cleaned or None


class Settings(BaseSettings):
    """Runtime settings for the Tradosphere AI Engine service."""

    model_config = SettingsConfigDict(
        env_file=_resolve_env_file(),
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    app_name: str = Field(default="Tradosphere AI Engine", min_length=1)
    app_description: str = Field(
        default="Delta Exchange trading intelligence", min_length=1
    )
    app_version: str = Field(default="0.1.0", min_length=1)
    app_env: Literal["development", "staging", "production", "test"] = "development"
    debug: bool = False
    host: str = Field(default="127.0.0.1", min_length=1)
    port: int = Field(default=8000, ge=1, le=65535)
    allow_non_loopback_bind: bool = False
    local_api_token: SecretStr | None = None
    # When no LOCAL_API_TOKEN is configured, generate one on first start and keep it
    # in ``local_api_token_file`` (owner-only permissions). Mutating requests then
    # need it; the Vite dev/preview proxy reads the same file and adds the header,
    # so the browser UI keeps working without any manual setup.
    local_api_token_auto: bool = True
    local_api_token_file: str = Field(default=".runtime/local_api_token", min_length=1)
    rate_limit_enabled: bool = True
    rate_limit_ai_per_minute: int = Field(default=12, ge=1, le=600)
    rate_limit_backtest_per_minute: int = Field(default=6, ge=1, le=300)
    rate_limit_options_per_minute: int = Field(default=30, ge=1, le=600)
    rate_limit_mutations_per_minute: int = Field(default=30, ge=1, le=600)
    rate_limit_max_buckets: int = Field(default=1024, ge=16, le=10000)
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    log_dir: str = Field(default="logs", min_length=1)
    backtest_executor: Literal["process", "thread"] = "process"
    alert_webhook_url: SecretStr | None = None
    alert_telegram_bot_token: SecretStr | None = None
    alert_telegram_chat_id: str | None = None
    alert_notify_min_severity: Literal["WARNING", "ERROR", "CRITICAL"] = "WARNING"
    alert_notify_cooldown_seconds: float = Field(default=900.0, ge=0, le=86400)
    health_watchdog_enabled: bool = True
    # Live Delta order-flow feed (Task 27A: moved from raw os.environ reads into
    # Settings so .env is honoured).  Legacy TRADOSPHERE_* names remain accepted.
    live_order_flow_enabled: bool = Field(
        default=True,
        validation_alias=AliasChoices("LIVE_ORDER_FLOW_ENABLED", "TRADOSPHERE_LIVE_ORDER_FLOW"),
    )
    intelligence_annotation_enabled: bool = True  # read-only advisory annotations on evaluations
    live_order_flow_symbols: str = Field(
        default="BTCUSD,ETHUSD",
        validation_alias=AliasChoices("LIVE_ORDER_FLOW_SYMBOLS", "TRADOSPHERE_LIVE_SYMBOLS"),
    )
    health_watchdog_interval_seconds: float = Field(default=60.0, ge=5, le=3600)
    database_enabled: bool = False
    database_url: SecretStr | None = None
    database_pool_size: int = Field(default=5, ge=1, le=50)
    database_max_overflow: int = Field(default=10, ge=0, le=100)
    database_pool_timeout_seconds: float = Field(default=10.0, gt=0)
    database_connect_timeout_seconds: int = Field(default=5, ge=1, le=60)
    database_statement_timeout_seconds: int = Field(default=30, ge=1, le=600)
    database_echo: bool = False

    # Managed market-data service configuration (public endpoints only; no credentials)
    market_data_enabled: bool = True
    delta_rest_base_url: str = Field(
        default="https://api.india.delta.exchange", min_length=1
    )
    delta_ws_url: str = Field(
        default="wss://public-socket.india.delta.exchange", min_length=1
    )
    delta_rest_timeout_seconds: float = Field(default=10.0, gt=0)
    # Optional authenticated (read-only) Delta credentials. Absent => public data only.
    delta_api_key: SecretStr | None = None
    delta_api_secret: SecretStr | None = None
    market_data_symbols: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["BTCUSD", "ETHUSD", "XRPUSD"]
    )
    market_data_max_subscriptions: int = Field(default=10, ge=1, le=50)
    market_data_resolutions: Annotated[list[Literal["5m", "15m", "1h", "4h"]], NoDecode] = Field(
        default_factory=lambda: ["5m", "15m", "1h", "4h"]
    )
    market_data_backfill_interval_seconds: float = Field(default=30.0, gt=0)
    market_data_daily_enabled: bool = True
    market_data_daily_lookback_days: int = Field(default=3, ge=1, le=30)
    market_data_daily_refresh_interval_seconds: float = Field(default=300.0, gt=0)
    market_data_max_candles_per_stream: int = Field(default=500, ge=10, le=5000)
    market_data_ws_persist_batch_size: int = Field(default=64, ge=1, le=1000)
    market_data_ws_persist_flush_interval_seconds: float = Field(
        default=2.0, ge=0.05, le=60.0
    )
    market_data_ws_persist_queue_size: int = Field(default=512, ge=16, le=10000)
    ws_heartbeat_interval_seconds: float = Field(default=20.0, gt=0)
    ws_pong_timeout_seconds: float = Field(default=10.0, gt=0)
    ws_stale_feed_timeout_seconds: float | None = Field(default=120.0, gt=0)
    ws_initial_grace_period_seconds: float | None = Field(default=None, ge=0)
    ws_quiet_symbols: Annotated[list[str], NoDecode] = Field(default_factory=list)
    ws_max_reconnect_attempts: int = Field(default=5, ge=0)
    ws_max_queue_size: int = Field(default=1000, ge=1)

    # Personal AI assistant & multi-provider registry (never expose API keys)
    ai_enabled: bool = False
    ai_provider: Literal[
        "disabled",
        "openai",
        "gemini",
        "anthropic",
        "groq",
        "openrouter",
        "openai_compatible",
        "local_openai",
    ] = "disabled"
    ai_api_base_url: str = Field(default="https://api.openai.com/v1", min_length=1)
    ai_api_key: SecretStr | None = None
    ai_model: str = Field(default="gpt-4o-mini", min_length=1)
    ai_timeout_seconds: float = Field(default=15.0, gt=0, le=120.0)
    ai_max_input_tokens: int = Field(default=4000, ge=256, le=32000)
    ai_max_output_tokens: int = Field(default=700, ge=64, le=4096)
    ai_temperature: float = Field(default=0.1, ge=0.0, le=1.0)
    ai_allow_fallback: bool = False
    # Daily cap on AI tokens (prompt + completion, all providers, UTC day). 0 = no cap.
    # Counted from persisted reports at the first call of each day, so restarts do not reset it.
    ai_daily_token_budget: int = Field(default=0, ge=0, le=100_000_000)
    ai_fallback_providers: Annotated[list[str], NoDecode] = Field(default_factory=list)

    # Per-provider independent configuration
    openai_api_key: SecretStr | None = None
    openai_base_url: str = Field(default="https://api.openai.com/v1", min_length=1)
    openai_model: str = Field(default="gpt-4o-mini", min_length=1)

    gemini_api_key: SecretStr | None = None
    gemini_base_url: str = Field(
        default="https://generativelanguage.googleapis.com/v1beta", min_length=1
    )
    gemini_model: str = Field(default="gemini-3.5-flash-lite", min_length=1)

    anthropic_api_key: SecretStr | None = None
    anthropic_base_url: str = Field(default="https://api.anthropic.com/v1", min_length=1)
    anthropic_model: str = Field(default="claude-opus-5-5", min_length=1)

    groq_api_key: SecretStr | None = None
    groq_base_url: str = Field(default="https://api.groq.com/openai/v1", min_length=1)
    groq_model: str = Field(default="llama-3.3-70b-versatile", min_length=1)

    openrouter_api_key: SecretStr | None = None
    openrouter_base_url: str = Field(default="https://openrouter.ai/api/v1", min_length=1)
    openrouter_model: str = Field(default="openai/gpt-4o-mini", min_length=1)

    local_ai_enabled: bool = False
    local_ai_allow_non_loopback: bool = False
    local_ai_base_url: str = Field(default="http://127.0.0.1:11434/v1", min_length=1)
    local_ai_model: str = Field(default="llama3.2", min_length=1)
    local_ai_api_key: SecretStr | None = None

    # Autonomous monitoring, paper trading & retention
    strategy_monitor_enabled: bool = True
    strategy_monitor_poll_seconds: float = Field(default=15.0, gt=0.5, le=3600.0)
    paper_trading_starting_balance: float = Field(default=10000.0, gt=0.0)
    paper_trading_auto_execute: bool = False
    soak_snapshot_interval_seconds: float = Field(default=60.0, ge=5.0, le=3600.0)
    retention_soak_days: int = Field(default=14, ge=1, le=365)
    retention_resolved_alerts_days: int = Field(default=30, ge=1, le=365)
    retention_provisional_candle_hours: int = Field(default=24, ge=1, le=720)
    retention_no_trade_evaluations_days: int = Field(default=7, ge=1, le=365)
    retention_batch_size: int = Field(default=500, ge=50, le=5000)
    retention_interval_hours: float = Field(default=6.0, ge=0.5, le=168.0)

    # Backtesting execution & resource bounds
    backtest_max_lookback_days: int = Field(default=90, ge=2, le=365)
    backtest_max_candles_per_timeframe: int = Field(default=26000, ge=100, le=100000)
    backtest_db_page_size: int = Field(default=2000, ge=100, le=10000)
    cors_allowed_origins: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: [
            "http://127.0.0.1:5173",
            "http://localhost:5173",
            "http://127.0.0.1:4173",
            "http://localhost:4173",
        ]
    )

    rag_chunk_size_chars: int = Field(default=800, ge=200, le=4000)
    rag_chunk_overlap_chars: int = Field(default=120, ge=0, le=1000)
    rag_max_retrieved_chunks: int = Field(default=5, ge=1, le=20)

    # Options intelligence safety thresholds
    options_max_quote_age_seconds: int = Field(default=120, ge=5, le=3600)
    options_max_spread_pct: float = Field(default=0.08, gt=0.0, le=0.5)
    options_min_oi_contracts: int = Field(default=1, ge=0)
    options_risk_free_rate: float = Field(default=0.0, ge=0.0, le=0.25)

    @field_validator(
        "market_data_symbols",
        "ws_quiet_symbols",
        "ai_fallback_providers",
        "cors_allowed_origins",
        mode="before",
    )
    @classmethod
    def _normalize_symbol_list(cls, value: Any) -> Any:
        parsed = _parse_str_list(value)
        if isinstance(parsed, list):
            seen: set[str] = set()
            deduped: list[str] = []
            for sym in parsed:
                if sym not in seen:
                    seen.add(sym)
                    deduped.append(sym)
            return deduped
        return parsed

    @field_validator("market_data_resolutions", mode="before")
    @classmethod
    def _normalize_resolutions(cls, value: Any) -> Any:
        parsed = _parse_str_list(value)
        if isinstance(parsed, list):
            seen: set[str] = set()
            deduped: list[str] = []
            for res in parsed:
                if res not in seen:
                    seen.add(res)
                    deduped.append(res)
            return deduped
        return parsed

    @field_validator("cors_allowed_origins", mode="after")
    @classmethod
    def _validate_cors_origins(cls, value: list[str]) -> list[str]:
        for origin in value:
            if origin == "*":
                raise ValueError("Wildcard '*' CORS origin is not permitted")
            if not (origin.startswith("http://") or origin.startswith("https://")):
                raise ValueError(f"Invalid CORS origin {origin!r}")
        return value

    @model_validator(mode="after")
    def _validate_ws_staleness_window(self) -> Settings:
        if not is_loopback_host(self.host):
            if not self.allow_non_loopback_bind or self.local_api_token is None:
                raise ValueError(
                    "Non-loopback host binding requires allow_non_loopback_bind=True and a configured local_api_token"
                )
        if (
            self.ws_stale_feed_timeout_seconds is not None
            and self.ws_stale_feed_timeout_seconds <= self.ws_heartbeat_interval_seconds
        ):
            raise ValueError(
                "ws_stale_feed_timeout_seconds must exceed ws_heartbeat_interval_seconds"
            )
        if self.database_enabled and self.database_url is None:
            raise ValueError(
                "database_url must be configured when database_enabled is True"
            )
        if self.ai_enabled and self.ai_provider != "disabled":
            provider_key_map = {
                "openai": self.openai_api_key or self.ai_api_key,
                "gemini": self.gemini_api_key or self.ai_api_key,
                "anthropic": self.anthropic_api_key or self.ai_api_key,
                "groq": self.groq_api_key or self.ai_api_key,
                "openrouter": self.openrouter_api_key or self.ai_api_key,
                "openai_compatible": self.ai_api_key,
                "local_openai": self.local_ai_api_key or self.ai_api_key,
            }
            if (
                self.ai_provider != "local_openai"
                and provider_key_map.get(self.ai_provider) is None
            ):
                raise ValueError(
                    "ai_api_key (or provider-specific API key) must be configured when ai_enabled is True"
                )
        if self.rag_chunk_overlap_chars >= self.rag_chunk_size_chars:
            raise ValueError(
                "rag_chunk_overlap_chars must be strictly less than rag_chunk_size_chars"
            )
        return self

    @field_validator("app_env", mode="before")
    @classmethod
    def _normalize_app_env(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip().lower()
        return value

    @field_validator("log_level", mode="before")
    @classmethod
    def _normalize_log_level(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip().upper()
        return value

    @field_validator(
        "database_url",
        "local_api_token",
        "ai_api_key",
        "openai_api_key",
        "gemini_api_key",
        "anthropic_api_key",
        "groq_api_key",
        "openrouter_api_key",
        "local_ai_api_key",
        "alert_webhook_url",
        "alert_telegram_bot_token",
        "delta_api_key",
        "delta_api_secret",
        mode="before",
    )
    @classmethod
    def _empty_string_to_none(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value


@lru_cache
def get_settings() -> Settings:
    """Return cached application settings instance."""
    return Settings()
