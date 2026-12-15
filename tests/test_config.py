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
