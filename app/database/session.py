"""Database connection pool management, session transactions, and non-blocking helpers."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
import logging
import threading
from typing import Any, Literal, TypeVar

from pydantic import BaseModel
from sqlalchemy import Engine, create_engine, event, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DataError, IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import Settings
from app.core.log_throttle import LogThrottle

logger = logging.getLogger(__name__)
_T = TypeVar("_T")


class DatabaseUnavailableError(RuntimeError):
    """Raised cleanly when database persistence is required but PostgreSQL is unreachable."""


class DatabaseStatus(BaseModel):
    """Sanitized database readiness status (never contains URL credentials)."""

    enabled: bool
    connected: bool
    status: Literal["disabled", "connected", "unavailable", "not_initialized"]
    dialect: str | None = None
    last_checked_at: datetime | None = None
    last_error: str | None = None


def to_sync_sqlalchemy_url(raw_url: str) -> str:
    """Ensure SQLAlchemy uses explicit driver schemes safely."""
    url = make_url(raw_url)
    if url.drivername == "postgresql":
        return str(url.set(drivername="postgresql+psycopg"))
    return raw_url


def _safe_dialect_name(raw_url: str | None) -> str | None:
    if not raw_url:
        return None
    try:
        return make_url(raw_url).get_backend_name()
    except Exception:
        return None


def _sanitize_db_error(exc: BaseException) -> str:
    # Avoid leaking connection strings or embedded passwords from underlying driver messages
    return f"{type(exc).__name__}"


class DatabaseManager:
    """Lifecycle-managed SQLAlchemy Engine + Session factory with async thread bridge."""

    def __init__(
        self,
        *,
        enabled: bool,
        database_url: str | None,
        pool_size: int = 5,
        max_overflow: int = 10,
        pool_timeout: float = 10.0,
        echo: bool = False,
        utc_now_fn: Callable[[], datetime] | None = None,
        connect_timeout_seconds: int = 5,
        statement_timeout_seconds: int = 30,
    ) -> None:
        self.enabled = enabled
        self._raw_url = database_url
        self._pool_size = pool_size
        self._max_overflow = max_overflow
        self._pool_timeout = pool_timeout
        self._echo = echo
        self._connect_timeout = connect_timeout_seconds
        self._statement_timeout_ms = statement_timeout_seconds * 1000
        self._utc_now = utc_now_fn or (lambda: datetime.now(timezone.utc))

        self._lock = threading.RLock()
        self._engine: Engine | None = None
        self._session_factory: sessionmaker[Session] | None = None
        self._connected: bool = False
        self._last_checked_at: datetime | None = None
        self._last_error: str | None = None
        self._dialect: str | None = _safe_dialect_name(database_url)
        # Task 27A-C: outage logs are rate-limited; recovery is logged once.
        self._log_throttle = LogThrottle(60.0)
        self._in_outage = False

    def _log_failure(self, kind: str, message: str) -> None:
        self._in_outage = True
        emit, suppressed = self._log_throttle.allow("db_" + kind)
        if emit:
            logger.warning("%s (%s); %d repeats suppressed", message, self._last_error, suppressed)

    def _log_recovered(self) -> None:
        if self._in_outage:
            self._in_outage = False
            self._log_throttle.reset("db_ping")
            self._log_throttle.reset("db_connect")
            logger.info("Database connectivity recovered")

    @classmethod
    def from_settings(cls, settings: Settings) -> DatabaseManager:
        raw_url = (
            settings.database_url.get_secret_value()
            if settings.database_url is not None
            else None
        )
        return cls(
            enabled=settings.database_enabled,
            database_url=raw_url,
            pool_size=settings.database_pool_size,
            max_overflow=settings.database_max_overflow,
            pool_timeout=settings.database_pool_timeout_seconds,
            echo=settings.database_echo,
            connect_timeout_seconds=settings.database_connect_timeout_seconds,
            statement_timeout_seconds=settings.database_statement_timeout_seconds,
        )

    @property
    def engine(self) -> Engine | None:
        return self._engine

    def _build_engine(self) -> Engine:
        if not self._raw_url:
            raise ValueError("database_url is required when database persistence is enabled")

        resolved = to_sync_sqlalchemy_url(self._raw_url)
        parsed = make_url(resolved)
        backend = parsed.get_backend_name()
        self._dialect = backend

        kwargs: dict[str, Any] = {
            "echo": self._echo,
            "future": True,
        }
        if backend == "sqlite":
            is_memory = parsed.database in (None, "", ":memory:")
            kwargs["connect_args"] = {"check_same_thread": False}
            if is_memory:
                kwargs["poolclass"] = StaticPool
            engine = create_engine(resolved, **kwargs)

            @event.listens_for(engine, "connect")
            def _enable_sqlite_fks(dbapi_conn: Any, _: Any) -> None:
                cursor = dbapi_conn.cursor()
                cursor.execute("PRAGMA foreign_keys=ON")
                cursor.close()

            return engine

        kwargs["pool_pre_ping"] = True
        kwargs["pool_size"] = self._pool_size
        kwargs["max_overflow"] = self._max_overflow
        kwargs["pool_timeout"] = self._pool_timeout
        # Recycle connections so a laptop sleep / server restart never leaves stale ones.
        kwargs["pool_recycle"] = 1800
        if backend == "postgresql":
            # Bound every failure mode: unreachable server, runaway query, and a
            # transaction left open by a crashed worker thread.
            kwargs["connect_args"] = {
                "connect_timeout": self._connect_timeout,
                "options": (
                    f"-c statement_timeout={self._statement_timeout_ms} "
                    f"-c idle_in_transaction_session_timeout={self._statement_timeout_ms * 2}"
                ),
                "application_name": "tradosphere-ai-engine",
            }
        return create_engine(resolved, **kwargs)

    def connect(self) -> DatabaseStatus:
        """Initialize the SQLAlchemy engine and probe database connectivity."""
        if not self.enabled:
            return self.get_status()

        try:
            with self._lock:
                if self._engine is None:
                    self._engine = self._build_engine()
                    self._session_factory = sessionmaker(
                        bind=self._engine,
                        autoflush=False,
                        expire_on_commit=False,
                        future=True,
                    )
            # Network probe runs outside the lock so status reads never wait on it.
            return self.ping()
        except Exception as exc:
            with self._lock:
                self._connected = False
                self._last_checked_at = self._utc_now()
                self._last_error = _sanitize_db_error(exc)
            self._log_failure("connect", "Database connection failed")
            return self.get_status()

    async def aconnect(self) -> DatabaseStatus:
        """Connect without blocking the asyncio event loop."""
        return await asyncio.to_thread(self.connect)

    def ping(self) -> DatabaseStatus:
        """Verify live connectivity using a lightweight SELECT 1 probe."""
        if not self.enabled:
            return self.get_status()

        with self._lock:
            if self._engine is None:
                return self.connect()
            engine = self._engine

        try:
            with engine.connect() as conn:
                conn.execute(text("SELECT 1"))
            with self._lock:
                self._connected = True
                self._last_checked_at = self._utc_now()
                self._last_error = None
        except SQLAlchemyError as exc:
            with self._lock:
                self._connected = False
                self._last_checked_at = self._utc_now()
                self._last_error = _sanitize_db_error(exc)
            self._log_failure("ping", "Database health ping failed")
            return self.get_status()
        self._log_recovered()
        return self.get_status()

    async def aping(self) -> DatabaseStatus:
        """Probe database readiness without blocking the asyncio event loop."""
        return await asyncio.to_thread(self.ping)

    def ensure_connected(self, *, min_probe_interval_seconds: float = 5.0) -> DatabaseStatus:
        """Return status, automatically re-probing boundedly if currently disconnected."""
        if not self.enabled:
            return self.get_status()
        with self._lock:
            if self._connected and self._session_factory is not None:
                return self.get_status()
            now = self._utc_now()
            last = self._last_checked_at
            if (
                last is not None
                and self._engine is not None
                and (now - last).total_seconds() < min_probe_interval_seconds
            ):
                return self.get_status()
        return self.connect()

    async def aensure_connected(
        self, *, min_probe_interval_seconds: float = 5.0
    ) -> DatabaseStatus:
        """Async non-blocking wrapper around ensure_connected."""
        return await asyncio.to_thread(
            self.ensure_connected,
            min_probe_interval_seconds=min_probe_interval_seconds,
        )

    @contextmanager
    def session(self) -> Iterator[Session]:
        """Yield a transactional SQLAlchemy session with automatic rollback on error."""
        if not self.enabled:
            raise RuntimeError("Database persistence is disabled")
        with self._lock:
            session_factory = self._session_factory
            connected = self._connected
        if session_factory is None:
            status = self.connect()
            with self._lock:
                session_factory = self._session_factory
                connected = status.connected
            if session_factory is None or not connected:
                raise DatabaseUnavailableError(
                    f"Database is unavailable ({status.last_error or 'not initialized'})"
                )

        db_session = session_factory()
        try:
            yield db_session
            db_session.commit()
            with self._lock:
                self._connected = True
                self._last_checked_at = self._utc_now()
                self._last_error = None
        except (IntegrityError, DataError):
            # Constraint/data errors do not mean PostgreSQL connection is down
            db_session.rollback()
            raise
        except SQLAlchemyError as exc:
            db_session.rollback()
            with self._lock:
                self._connected = False
                self._last_checked_at = self._utc_now()
                self._last_error = _sanitize_db_error(exc)
            raise DatabaseUnavailableError(
                f"Database connection failure ({type(exc).__name__})"
            ) from exc
        except Exception:
            db_session.rollback()
            raise
        finally:
            db_session.close()

    async def run_in_thread(
        self, fn: Callable[..., _T], *args: Any, **kwargs: Any
    ) -> _T:
        """Run a synchronous database operation off the asyncio event loop."""
        return await asyncio.to_thread(fn, *args, **kwargs)

    def close(self) -> None:
        """Dispose the database engine and release connection pool resources."""
        with self._lock:
            if self._engine is not None:
                self._engine.dispose()
                self._engine = None
            self._session_factory = None
            self._connected = False

    async def aclose(self) -> None:
        """Dispose database pool off the asyncio event loop."""
        await asyncio.to_thread(self.close)

    def get_status(self) -> DatabaseStatus:
        with self._lock:
            if not self.enabled:
                return DatabaseStatus(
                    enabled=False,
                    connected=False,
                    status="disabled",
                    dialect=self._dialect,
                    last_checked_at=self._last_checked_at,
                    last_error=None,
                )
            if self._last_checked_at is None and self._engine is None:
                return DatabaseStatus(
                    enabled=True,
                    connected=False,
                    status="not_initialized",
                    dialect=self._dialect,
                )
            return DatabaseStatus(
                enabled=True,
                connected=self._connected,
                status="connected" if self._connected else "unavailable",
                dialect=self._dialect,
                last_checked_at=self._last_checked_at,
                last_error=self._last_error,
            )
