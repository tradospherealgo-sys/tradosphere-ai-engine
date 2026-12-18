"""Alembic migration environment loading DB URL safely from config or overrides."""

from __future__ import annotations

from logging.config import fileConfig
import os

from alembic import context
from sqlalchemy import engine_from_config, pool

from app.config import get_settings
from app.database.models import Base
from app.database.session import to_sync_sqlalchemy_url

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = Base.metadata


def _resolve_sqlalchemy_url() -> str:
    # Precedence: an explicit ALEMBIC_DATABASE_URL, then a URL set programmatically
    # on the Alembic config (tests do this), then DATABASE_URL / settings.
    # alembic.ini sets no URL, so a programmatic URL must never be overridden by an
    # ambient DATABASE_URL: that would migrate the real database from a test run.
    alembic_override = os.getenv("ALEMBIC_DATABASE_URL")
    if alembic_override and alembic_override.strip():
        return to_sync_sqlalchemy_url(alembic_override.strip())

    configured = config.get_main_option("sqlalchemy.url")
    if configured and configured.strip():
        return to_sync_sqlalchemy_url(configured.strip())

    env_url = os.getenv("DATABASE_URL")
    if env_url and env_url.strip():
        return to_sync_sqlalchemy_url(env_url.strip())

    settings = get_settings()
    if settings.database_url is not None:
        return to_sync_sqlalchemy_url(settings.database_url.get_secret_value())

    raise RuntimeError(
        "Database URL must be configured via DATABASE_URL, ALEMBIC_DATABASE_URL, or sqlalchemy.url"
    )


def run_migrations_offline() -> None:
    url = _resolve_sqlalchemy_url()
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    configuration = config.get_section(config.config_ini_section, {})
    configuration["sqlalchemy.url"] = _resolve_sqlalchemy_url()
    connectable = engine_from_config(
        configuration,
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            compare_type=True,
        )
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
