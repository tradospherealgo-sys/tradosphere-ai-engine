"""Supervisor: single-instance lock, crash restart, crash-loop pause."""

from __future__ import annotations

import argparse
import importlib.util
from pathlib import Path
import sys
import threading
import time

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "tradosphere_supervisor", Path(__file__).resolve().parent.parent / "scripts" / "supervisor.py"
)
assert _SPEC is not None and _SPEC.loader is not None
supervisor = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(supervisor)


def test_instance_lock_refuses_second_holder(tmp_path: Path) -> None:
    first = supervisor.InstanceLock(tmp_path / "supervisor.lock")
    second = supervisor.InstanceLock(tmp_path / "supervisor.lock")
    assert first.acquire() is True
    try:
        assert second.acquire() is False
    finally:
        first.release()
    assert second.acquire() is True
    second.release()


def _sup(port: int) -> object:
    args = argparse.Namespace(host="127.0.0.1", port=port)
    sup = supervisor.Supervisor(args, notifier=None)
    sup.liveness_interval = 0.2
    sup.startup_grace = 1000.0  # child is not an HTTP server; only exit detection
    return sup


def test_crash_loop_pauses_after_too_many_restarts(monkeypatch: pytest.MonkeyPatch) -> None:
    sup = _sup(1)
    delays = [sup._next_backoff() for _ in range(supervisor.CRASH_LOOP_MAX_RESTARTS)]
    assert delays == [2.0, 5.0, 15.0, 30.0, 60.0]
    assert sup._next_backoff() == float(supervisor.CRASH_LOOP_PAUSE)


def test_supervisor_restarts_crashed_child_and_stops_cleanly(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(supervisor, "BACKOFF_STEPS", (0.1, 0.1, 0.1, 0.1, 0.1))
    sup = _sup(9)  # nothing listens on port 9, so the duplicate-port guard passes
    # Child crashes immediately with exit code 3.
    sup.child_cmd = [sys.executable, "-c", "import sys; sys.exit(3)"]
    runner = threading.Thread(target=sup.run, daemon=True)
    runner.start()
    deadline = time.monotonic() + 10
    while sup.restarts_total < 2 and time.monotonic() < deadline:
        time.sleep(0.05)
    assert sup.restarts_total >= 2
    # Now a long-running child; stop must terminate it.
    sup.child_cmd = [sys.executable, "-c", "import time; time.sleep(60)"]
    time.sleep(1.0)
    sup.request_stop()
    runner.join(timeout=30)
    assert not runner.is_alive()
    assert sup.child is None or sup.child.poll() is not None


# --------------------------------------------------------------------------- Task 22
import os  # noqa: E402
import signal  # noqa: E402
import socket  # noqa: E402
import textwrap  # noqa: E402


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _run_in_thread(sup) -> threading.Thread:
    runner = threading.Thread(target=sup.run, daemon=True)
    runner.start()
    return runner


def _wait(pred, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.02)
    return False


def test_child_exit_detected_within_poll_interval(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """F2: an exit is noticed in ~1 poll, not after a whole liveness interval."""
    monkeypatch.setattr(supervisor, "BACKOFF_STEPS", (30, 30, 30, 30, 30))
    args = argparse.Namespace(host="127.0.0.1", port=_free_port(), log_dir=tmp_path)
    sup = supervisor.Supervisor(args, notifier=None)
    sup.liveness_interval = 15.0
    sup.poll_interval = 0.1
    sup.child_cmd = [sys.executable, "-c", "import time; time.sleep(0.5)"]
    t0 = time.monotonic()
    runner = _run_in_thread(sup)
    assert _wait(lambda: sup.restarts_total >= 1, 5)
    assert time.monotonic() - t0 < 1.5  # 0.5 s child lifetime + < 1 s detection
    sup.request_stop()
    runner.join(timeout=10)


def test_hung_child_is_force_killed_without_graceful_wait(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog) -> None:
    """F1: after the liveness threshold the frozen process is killed at once."""
    caplog.set_level("INFO", logger="tradosphere.supervisor")
    monkeypatch.setattr(supervisor, "BACKOFF_STEPS", (30, 30, 30, 30, 30))
    args = argparse.Namespace(host="127.0.0.1", port=_free_port(), log_dir=tmp_path)
    sup = supervisor.Supervisor(args, notifier=None)
    sup.poll_interval = 0.05
    sup.liveness_interval = 0.1
    sup.startup_grace = 0.0
    sup.shutdown_timeout = 25.0
    # Ignores SIGTERM and never serves HTTP: indistinguishable from a frozen backend.
    sup.child_cmd = [sys.executable, "-c",
                     "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(120)"]
    runner = _run_in_thread(sup)
    assert _wait(lambda: sup.child is not None, 5)
    first = sup.child
    t0 = time.monotonic()
    assert _wait(lambda: sup.restarts_total >= 1 and first.poll() is not None, 10)
    assert time.monotonic() - t0 < 5.0  # 3 probes + immediate kill, far below the 25 s graceful wait
    sup.request_stop()
    runner.join(timeout=10)
    assert "Force-killing unresponsive backend" in caplog.text
    assert "did not stop in" not in caplog.text


_GRACEFUL_CHILD = textwrap.dedent('''
    import http.server, os, sys, threading
    TOKEN = os.environ["TRADOSPHERE_SUPERVISOR_TOKEN"]
    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a): pass
        def do_GET(self):
            self.send_response(200); self.end_headers(); self.wfile.write(b'{"status":"alive"}')
        def do_POST(self):
            ok = self.path == "/internal/shutdown" and self.headers.get("X-Supervisor-Token") == TOKEN
            self.send_response(202 if ok else 404); self.end_headers()
            if ok:
                open(os.environ["MARKER"], "w").write("graceful")
                threading.Thread(target=srv.shutdown).start()
    srv = http.server.HTTPServer(("127.0.0.1", int(sys.argv[1])), H)
    srv.serve_forever()
''')


def test_healthy_child_stops_gracefully_over_http(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Graceful path used on every platform (console signals do not reach a windowless child)."""
    port = _free_port()
    marker = tmp_path / "marker"
    monkeypatch.setenv("MARKER", str(marker))
    args = argparse.Namespace(host="127.0.0.1", port=port, log_dir=tmp_path)
    sup = supervisor.Supervisor(args, notifier=None)
    sup.poll_interval = 0.05
    sup.child_cmd = [sys.executable, "-c", _GRACEFUL_CHILD, str(port)]
    runner = _run_in_thread(sup)
    assert _wait(lambda: supervisor._http_get(f"http://127.0.0.1:{port}/health/live", timeout=0.5)[0] == 200, 10)
    child = sup.child
    sup.request_stop()
    runner.join(timeout=15)
    assert not runner.is_alive()
    assert marker.read_text() == "graceful"
    assert child.returncode == 0  # exited on its own, not killed


def test_wrong_token_does_not_stop_child(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    port = _free_port()
    monkeypatch.setenv("MARKER", str(tmp_path / "m"))
    env = dict(os.environ, TRADOSPHERE_SUPERVISOR_TOKEN="right")
    import subprocess
    proc = subprocess.Popen([sys.executable, "-c", _GRACEFUL_CHILD, str(port)], env=env)
    try:
        assert _wait(lambda: supervisor._http_get(f"http://127.0.0.1:{port}/", timeout=0.5)[0] == 200, 10)
        status, _ = supervisor._http_get(f"http://127.0.0.1:{port}/internal/shutdown", method="POST",
                                         headers={"X-Supervisor-Token": "wrong"})
        assert status == 404
        assert proc.poll() is None
    finally:
        proc.kill()
        proc.wait()


@pytest.mark.skipif(os.name == "nt", reason="POSIX process groups; Windows uses taskkill /T")
def test_force_kill_takes_down_grandchildren(tmp_path: Path) -> None:
    """A hung backend's backtest worker process must not be orphaned."""
    pidfile = tmp_path / "grandchild.pid"
    code = (
        "import subprocess, sys, time;"
        f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)']);"
        f"open(r'{pidfile}', 'w').write(str(p.pid)); time.sleep(120)"
    )
    args = argparse.Namespace(host="127.0.0.1", port=_free_port(), log_dir=tmp_path)
    sup = supervisor.Supervisor(args, notifier=None)
    sup.child_cmd = [sys.executable, "-c", code]
    sup._spawn()
    assert _wait(lambda: pidfile.exists() and pidfile.read_text().strip(), 10)
    grandchild = int(pidfile.read_text())
    sup._stop_child(force=True)

    def gone() -> bool:
        try:
            os.kill(grandchild, 0)
        except ProcessLookupError:
            return True
        # A zombie (killed, not yet reaped by init) counts as gone.
        try:
            out = __import__("subprocess").run(["ps", "-o", "stat=", "-p", str(grandchild)],
                                               capture_output=True, text=True).stdout.strip()
            return out.startswith("Z") or out == ""
        except Exception:
            return False

    assert _wait(gone, 5)


def test_wall_clock_jump_is_treated_as_resume_not_hang(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog) -> None:
    """Laptop sleep: liveness counters reset instead of killing a healthy backend."""
    real_time = time.time
    jump = {"done": False, "after": real_time() + 0.6}

    def fake_time() -> float:
        now = real_time()
        if now > jump["after"]:
            jump["done"] = True
            return now + 3600  # one hour of sleep
        return now

    monkeypatch.setattr(supervisor.time, "time", fake_time)
    args = argparse.Namespace(host="127.0.0.1", port=_free_port(), log_dir=tmp_path)
    sup = supervisor.Supervisor(args, notifier=None)
    sup.poll_interval = 0.05
    sup.child_cmd = [sys.executable, "-c", "import time; time.sleep(60)"]
    caplog.set_level("INFO", logger="tradosphere.supervisor")
    runner = _run_in_thread(sup)
    assert _wait(lambda: "Resumed after" in caplog.text, 5)
    sup.request_stop()
    runner.join(timeout=30)
    assert sup.restarts_total == 0
