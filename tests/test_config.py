import pytest
from pydantic import ValidationError

from app.config import Settings


def test_settings_defaults() -> None:
    settings = Settings(_env_file=None)
    assert settings.app_name == "Tradosphere AI Engine"
    assert settings.app_env == "development"
    assert settings.port == 8000
    assert settings.log_level == "INFO"
    assert settings.database_url is None


def test_settings_normalizes_env_and_log_level() -> None:
    settings = Settings(_env_file=None, app_env="  Production ", log_level="debug")
    assert settings.app_env == "production"
    assert settings.log_level == "DEBUG"


def test_settings_rejects_invalid_port() -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, port=70000)


def test_settings_masks_database_url_and_handles_empty_string() -> None:
    empty_db = Settings(_env_file=None, database_url="   ")
    assert empty_db.database_url is None

    secret_db = Settings(
        _env_file=None,
        database_url="postgresql+psycopg://user:super_secret_pw@localhost:5432/db",
    )
    assert "super_secret_pw" not in repr(secret_db)
    assert "super_secret_pw" not in str(secret_db)


def test_ai_settings_secret_masking_and_validation() -> None:
    disabled = Settings(_env_file=None, ai_enabled=False, ai_api_key="   ")
    assert disabled.ai_api_key is None
    assert disabled.ai_provider == "disabled"

    with pytest.raises(ValidationError, match="ai_api_key"):
        Settings(_env_file=None, ai_enabled=True, ai_provider="openai_compatible")

    with pytest.raises(ValidationError, match="ai_provider"):
        Settings(
            _env_file=None,
            ai_enabled=True,
            ai_provider="unsupported",  # type: ignore[arg-type]
            ai_api_key="sk-secret-key-12345",
        )

    configured = Settings(
        _env_file=None,
        ai_enabled=True,
        ai_provider="openai_compatible",
        ai_api_key="sk-secret-key-98765",
    )
    assert "sk-secret-key-98765" not in repr(configured)
    assert "sk-secret-key-98765" not in str(configured)
    assert configured.ai_api_key is not None
    assert configured.ai_api_key.get_secret_value() == "sk-secret-key-98765"


def test_dotenv_list_fields_parse_empty_csv_and_json_arrays(tmp_path) -> None:
    empty_env = tmp_path / "empty.env"
    empty_env.write_text(
        "AI_FALLBACK_PROVIDERS=\nMARKET_DATA_SYMBOLS=BTCUSD,ETHUSD\n",
        encoding="utf-8",
    )
    s_empty = Settings(_env_file=empty_env)
    assert s_empty.ai_fallback_providers == []
    assert s_empty.market_data_symbols == ["BTCUSD", "ETHUSD"]

    json_env = tmp_path / "json.env"
    json_env.write_text(
        'AI_FALLBACK_PROVIDERS=["groq", "openrouter"]\n'
        'CORS_ALLOWED_ORIGINS=["http://127.0.0.1:5173"]\n',
        encoding="utf-8",
    )
    s_json = Settings(_env_file=json_env)
    assert s_json.ai_fallback_providers == ["groq", "openrouter"]
    assert s_json.cors_allowed_origins == ["http://127.0.0.1:5173"]

    csv_env = tmp_path / "csv.env"
    csv_env.write_text("AI_FALLBACK_PROVIDERS=groq, openai, groq\n", encoding="utf-8")
    s_csv = Settings(_env_file=csv_env)
    assert s_csv.ai_fallback_providers == ["groq", "openai"]

    bad_json_env = tmp_path / "bad.env"
    bad_json_env.write_text("AI_FALLBACK_PROVIDERS=[not-json\n", encoding="utf-8")
    with pytest.raises(ValidationError):
        Settings(_env_file=bad_json_env)

