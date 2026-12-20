"""TASK-27A-C: DatabaseManager outage logging is throttled; recovery is logged."""

from __future__ import annotations

import logging

import pytest
from sqlalchemy.exc import OperationalError

from app.database.session import DatabaseManager


@pytest.fixture
def mgr(tmp_path):
    m = DatabaseManager(enabled=True, database_url=f"sqlite:///{tmp_path / 'p.db'}")
    assert m.connect().connected
    yield m
    m.close()


def _break(mgr, monkeypatch):
    def boom(*a, **k):
        raise OperationalError("SELECT 1", {}, Exception("conn refused"))

    monkeypatch.setattr(mgr._engine, "connect", boom)


def test_repeated_ping_failures_log_once(mgr, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="app.database.session")
    _break(mgr, monkeypatch)
    for _ in range(100):
        assert mgr.ping().connected is False
    fails = [r for r in caplog.records if "health ping failed" in r.getMessage()]
    assert len(fails) == 1
    assert mgr.get_status().connected is False  # state still tracked, only logging is throttled


def test_logging_resumes_after_interval_and_reports_suppressed(mgr, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="app.database.session")
    t = [0.0]
    mgr._log_throttle._clock = lambda: t[0]
    _break(mgr, monkeypatch)
    for _ in range(5):
        mgr.ping()
    t[0] = 61
    mgr.ping()
    msgs = [r.getMessage() for r in caplog.records if "health ping failed" in r.getMessage()]
    assert len(msgs) == 2 and "4 repeats suppressed" in msgs[1]


def test_recovery_logged_once_and_normal_logging_resumes(mgr, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="app.database.session")
    _break(mgr, monkeypatch)
    for _ in range(3):
        mgr.ping()
    monkeypatch.undo()
    assert mgr.ping().connected is True
    assert mgr.ping().connected is True
    assert sum("connectivity recovered" in r.getMessage() for r in caplog.records) == 1
    # a NEW outage after recovery logs immediately again (throttle was reset)
    _break(mgr, monkeypatch)
    mgr.ping()
    assert sum("health ping failed" in r.getMessage() for r in caplog.records) == 2


def test_no_log_when_healthy(mgr, caplog):
    caplog.set_level(logging.INFO, logger="app.database.session")
    mgr.ping()
    assert [r for r in caplog.records if r.name == "app.database.session"] == []
