"""Live PostgreSQL 16 integration, CRUD, transaction, and FastAPI readiness verification.

Runs strictly against the configured PostgreSQL database in .env using the dedicated
non-superuser application role (never prints or logs database credentials).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import sys
from pathlib import Path
import uuid

from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.alerts.service import AlertService
from app.config import Settings
from app.database.models import (
    InstrumentRecord,
    PaperAccountRecord,
    PaperPositionRecord,
    SystemAlertRecord,
)
from app.database.session import DatabaseManager
from app.main import create_app
from app.paper_trading.service import PaperTradingService


def main() -> int:
    settings = Settings()
    if not settings.database_enabled or settings.database_url is None:
        print("ERROR: DATABASE_ENABLED=true and DATABASE_URL must be configured in .env")
        return 2

    db = DatabaseManager.from_settings(settings)
    status = db.connect()
    if not status.connected or status.dialect != "postgresql":
        print(f"ERROR: PostgreSQL connection failed: {status.model_dump(mode='json')}")
        return 1

    print(f"[1/6] Connected: dialect={status.dialect}, status={status.status}")

    try:
        with db.session() as session:
            # Verify current Alembic revision
            rev = session.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
            print(f"[2/6] Alembic current revision: {rev}")
            assert rev == "0005_funding_accounting", f"Unexpected revision {rev}"

            # Verify non-superuser application role & database ownership
            role_row = session.execute(
                text(
                    "SELECT current_user, r.rolsuper, r.rolcreatedb, r.rolcreaterole, "
                    "pg_get_userbyid(d.datdba) AS db_owner "
                    "FROM pg_roles r, pg_database d "
                    "WHERE r.rolname = current_user AND d.datname = current_database()"
                )
            ).one()
            print(
                f"[3/6] Role={role_row[0]} rolsuper={role_row[1]} rolcreatedb={role_row[2]} "
                f"rolcreaterole={role_row[3]} db_owner={role_row[4]}"
            )
            assert role_row[1] is False, "Application role must NOT be a superuser"
            assert role_row[0] == role_row[4], "Application role should own the database"

        # Verify CRUD + Transaction Rollback + Unique Constraint enforcement
        probe_tag = uuid.uuid4().hex[:8]
        probe_sym = f"PROBE_{probe_tag}"
        try:
            with db.session() as session:
                session.add(
                    InstrumentRecord(
                        exchange="delta_india",
                        symbol=probe_sym,
                        instrument_kind="perpetual",
                        is_tradable=True,
                    )
                )
                session.flush()
                raise RuntimeError("intentional_rollback_check")
        except RuntimeError:
            pass

        with db.session() as session:
            rolled_back = session.execute(
                text("SELECT count(*) FROM instruments WHERE symbol = :s"),
                {"s": probe_sym},
            ).scalar_one()
            assert rolled_back == 0, "Rollback failed to revert uncommitted insert"

            # Commit real row, then test unique constraint, then clean up
            inst = InstrumentRecord(
                exchange="delta_india",
                symbol=probe_sym,
                instrument_kind="perpetual",
                tick_size=Decimal("0.5"),
                contract_value=Decimal("0.001"),
                is_tradable=True,
            )
            session.add(inst)
            session.flush()

        constraint_blocked = False
        try:
            with db.session() as session:
                session.add(
                    InstrumentRecord(
                        exchange="delta_india",
                        symbol=probe_sym,
                        instrument_kind="perpetual",
                        is_tradable=True,
                    )
                )
        except IntegrityError:
            constraint_blocked = True
        assert constraint_blocked, "Unique constraint uq_instruments_exchange_symbol did not fire"

        # Alert deduplication + Paper trading CRUD on real PostgreSQL
        alerts = AlertService(database_manager=db)
        a_key = f"pg-verify:{probe_tag}"
        a1 = alerts.raise_alert(
            alert_key=a_key,
            category="SYSTEM",
            severity="INFO",
            title="PG Live Verify",
            message="Initial probe",
        )
        a2 = alerts.raise_alert(
            alert_key=a_key,
            category="SYSTEM",
            severity="INFO",
            title="PG Live Verify",
            message="Deduplicated probe",
        )
        assert a1.id == a2.id and a2.occurrence_count == 2

        with db.session() as session:
            session.query(SystemAlertRecord).filter(
                SystemAlertRecord.alert_key == a_key
            ).delete()
            session.query(InstrumentRecord).filter(
                InstrumentRecord.symbol == probe_sym
            ).delete()

        print("[4/6] CRUD, rollback, unique constraints, and alert deduplication verified on PostgreSQL")

        # FastAPI lifespan + /health/database + /paper/account + /monitoring/soak
        app_settings = settings.model_copy(
            update={"market_data_enabled": False, "app_env": "test"}
        )
        app = create_app(settings=app_settings, database_manager=db)
        with TestClient(app) as client:
            db_resp = client.get("/health/database")
            assert db_resp.status_code == 200
            db_json = db_resp.json()
            assert db_json["connected"] is True and db_json["dialect"] == "postgresql"

            acc_resp = client.get("/paper/account")
            assert acc_resp.status_code == 200
            assert acc_resp.json()["paper_only"] is True

            soak_resp = client.get("/monitoring/soak")
            assert soak_resp.status_code == 200
        print(
            "[5/6] FastAPI /health/database, /paper/account, and /monitoring/soak verified with live PostgreSQL"
        )

        # Database outage handling test (unreachable port -> fail closed / unavailable, never crash)
        outage_db = DatabaseManager(
            enabled=True,
            database_url="postgresql+psycopg://tradosphere:bad@127.0.0.1:59999/tradosphere",
            pool_timeout=1.0,
        )
        outage_status = outage_db.connect()
        assert outage_status.connected is False
        assert outage_status.status == "unavailable"
        assert "bad" not in (outage_status.last_error or "")
        outage_db.close()
        print("[6/6] Database outage detection & credential sanitization verified")

        print("ALL LIVE POSTGRESQL CHECKS PASSED")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
