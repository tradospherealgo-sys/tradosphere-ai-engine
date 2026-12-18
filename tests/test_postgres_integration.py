"""Genuine PostgreSQL integration tests (opt-in, isolated database only).

Run against a disposable database, for example:

    docker run -d --rm --name tradosphere-test-pg -e POSTGRES_USER=tradosphere_test \\
        -e POSTGRES_PASSWORD=test_only_pw -e POSTGRES_DB=tradosphere_test \\
        --tmpfs /var/lib/postgresql/data -p 127.0.0.1:55432:5432 postgres:16-alpine
    TEST_DATABASE_URL=postgresql+psycopg://tradosphere_test:test_only_pw@127.0.0.1:55432/tradosphere_test \\
        pytest tests/test_postgres_integration.py

Safety: the tests refuse any URL whose database name does not contain "test",
and they drop and recreate the ``public`` schema, so never point them at real data.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from decimal import Decimal
import os

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config as AlembicConfig
from alembic.migration import MigrationContext
import pytest
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.engine import make_url

from app.database.models import Base, PaperOrderRecord, PaperPositionRecord
from app.database.session import DatabaseManager, DatabaseUnavailableError, to_sync_sqlalchemy_url
from app.paper_trading.service import PaperTradingService
from app.risk.schemas import RiskConfig
from tests.test_pre_soak_remediation import _btc_product

_RAW_URL = os.environ.get("TEST_DATABASE_URL", "").strip()

pytestmark = pytest.mark.skipif(
    not _RAW_URL, reason="TEST_DATABASE_URL not set (PostgreSQL integration tests are opt-in)"
)


def _safe_url() -> str:
    url = to_sync_sqlalchemy_url(_RAW_URL)
    parsed = make_url(url)
    if parsed.get_backend_name() != "postgresql":
        pytest.fail("TEST_DATABASE_URL must be a PostgreSQL URL")
    if "test" not in (parsed.database or "").lower():
        pytest.fail("Refusing to run: TEST_DATABASE_URL database name must contain 'test'")
    return url


@pytest.fixture(scope="module")
def pg_url() -> str:
    url = _safe_url()
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(text("DROP SCHEMA public CASCADE"))
        conn.execute(text("CREATE SCHEMA public"))
    engine.dispose()
    cfg = AlembicConfig("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "head")
    return url


def test_migrations_reach_head_and_match_orm_models(pg_url: str) -> None:
    engine = create_engine(pg_url)
    try:
        with engine.connect() as conn:
            version = conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
            assert version
            ctx = MigrationContext.configure(conn, opts={"compare_type": True})
            diffs = compare_metadata(ctx, Base.metadata)
    finally:
        engine.dispose()
    assert diffs == [], f"ORM models and migrations disagree on PostgreSQL: {diffs}"


def test_statement_timeout_is_enforced(pg_url: str) -> None:
    db = DatabaseManager(enabled=True, database_url=pg_url, statement_timeout_seconds=1)
    try:
        assert db.connect().connected
        with pytest.raises(DatabaseUnavailableError):
            with db.session() as session:
                session.execute(text("SELECT pg_sleep(3)"))
        # The pool recovers: the next query works.
        with db.session() as session:
            assert session.execute(text("SELECT 1")).scalar_one() == 1
    finally:
        db.close()


def test_unreachable_postgres_fails_fast_and_reports_unavailable() -> None:
    parsed = make_url(_safe_url())
    bad = parsed.set(host="127.0.0.1", port=1)
    db = DatabaseManager(
        enabled=True,
        database_url=bad.render_as_string(hide_password=False),
        connect_timeout_seconds=2,
    )
    started = datetime.now(timezone.utc)
    status = db.connect()
    elapsed = (datetime.now(timezone.utc) - started).total_seconds()
    assert status.connected is False and status.status == "unavailable"
    assert elapsed < 10
    assert "test_only_pw" not in (status.last_error or "")
    db.close()


def test_paper_idempotency_holds_under_concurrent_postgres_writers(pg_url: str) -> None:
    db = DatabaseManager(enabled=True, database_url=pg_url)
    assert db.connect().connected
    now = datetime(2026, 9, 5, 9, 0, tzinfo=timezone.utc)
    services = [
        PaperTradingService(
            database_manager=db,
            risk_config=RiskConfig(max_exposure_per_instrument_pct=Decimal("0.80")),
            utc_now_fn=lambda: now,
        )
        for _ in range(4)
    ]

    def submit(svc: PaperTradingService):
        return svc.execute_proposal(
            idempotency_key="pg-concurrency-1",
            symbol="BTCUSD",
            direction="LONG",
            entry_price=Decimal("50050"),
            stop_loss=Decimal("49500"),
            targets=[{"label": "tp_1", "price": "51000"}],
            product=_btc_product(),
            market_price=Decimal("50000"),
        )

    try:
        with ThreadPoolExecutor(max_workers=4) as pool:
            outcomes = list(pool.map(submit, services))
        executed = [o for o in outcomes if o.executed]
        assert executed, [o.message for o in outcomes]
        with db.session() as session:
            orders = session.scalar(
                select(func.count())
                .select_from(PaperOrderRecord)
                .where(PaperOrderRecord.idempotency_key == "pg-concurrency-1")
            )
            positions = session.scalar(select(func.count()).select_from(PaperPositionRecord))
        assert orders == 1
        assert positions == 1
        # Every caller sees the same order (one created, the rest replays or a
        # clean unique-key rejection), never a second position.
        order_ids = {o.order.id for o in outcomes if o.order is not None}
        assert len(order_ids) == 1
    finally:
        db.close()
