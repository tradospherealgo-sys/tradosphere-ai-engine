"""Process supervisor for unattended Tradosphere operation (Windows, macOS, Linux).

Runs the FastAPI backend as a child process and keeps it alive:

* single instance: an exclusive lock file refuses a second supervisor, and the
  port is checked so a stray backend is never doubled up (duplicate trading tasks);
* crash recovery: the child is polled every second, so an exit is seen at once,
  and restarted with exponential backoff (2 s .. 60 s);
* hang detection: ``GET /health/live`` must answer; 3 consecutive misses mean the
  process is frozen, so it is force-killed at once (no graceful wait it cannot use);
* graceful stop for a healthy child: ``POST /internal/shutdown`` with a per-run
  token (works on Windows, where console signals do not reach a windowless child),
  falling back to SIGTERM / CTRL_BREAK, then a forced kill of the whole process tree;
* sleep / hibernation: a wall-clock jump between loop turns is treated as a resume,
  not a hang; probes get a fresh grace period;
* recovery notification once a restarted backend reports ready again;
* backend stdout/stderr captured to ``logs/backend-console.log`` (startup
  tracebacks are otherwise lost under pythonw.exe);
* crash-loop protection: more than 5 restarts in 10 min pauses for 10 min;
* off-box notification of crashes and crash loops (the app cannot report its own
  death) through the same ALERT_WEBHOOK_URL / ALERT_TELEGRAM_* settings;
* graceful shutdown: SIGINT/SIGTERM (Ctrl+C, Task Scheduler stop) stop the child
  cleanly, then force-kill after a timeout.

Usage (from the repository root, inside the virtualenv):

    python scripts/supervisor.py              # run in the foreground
    python scripts/supervisor.py --once-check # verify environment and exit

Logs: logs/supervisor.log (rotating). Autostart on Windows:
scripts/install_autostart.ps1.
"""

from __future__ import annotations

import argparse
from collections import deque
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

IS_WINDOWS = os.name == "nt"
BACKOFF_STEPS = (2, 5, 15, 30, 60)
STABLE_RESET_SECONDS = 600
CRASH_LOOP_WINDOW = 600
CRASH_LOOP_MAX_RESTARTS = 5
CRASH_LOOP_PAUSE = 600
LIVENESS_INTERVAL = 15
LIVENESS_TIMEOUT = 5
LIVENESS_FAILURES_TO_RESTART = 3
STARTUP_GRACE = 90
SHUTDOWN_TIMEOUT = 25
POLL_INTERVAL = 1.0
RESUME_GAP_SECONDS = 60
CONSOLE_LOG_MAX_BYTES = 5 * 1024 * 1024

log = logging.getLogger("tradosphere.supervisor")


def _setup_logging(log_dir: Path) -> None:
    log_dir.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    fh = RotatingFileHandler(log_dir / "supervisor.log", maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8")
    fh.setFormatter(fmt)
    handlers: list[logging.Handler] = [fh]
    if sys.stderr is not None:  # pythonw.exe (Scheduled Task) has no console
        sh = logging.StreamHandler()
        sh.setFormatter(fmt)
        handlers.append(sh)
    log.handlers[:] = handlers
    log.setLevel(logging.INFO)
    log.propagate = False


def _read_dotenv_keys(path: Path, keys: set[str]) -> dict[str, str]:
    """Read only the named keys from a dotenv file (values are never logged)."""
    out: dict[str, str] = {}
    if not path.is_file():
        return out
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        k = k.strip().upper()
        if k in keys:
            out[k] = v.strip().strip('"').strip("'")
    return out


def _build_notifier(env_file: Path):
    keys = {"ALERT_WEBHOOK_URL", "ALERT_TELEGRAM_BOT_TOKEN", "ALERT_TELEGRAM_CHAT_ID"}
    cfg = _read_dotenv_keys(env_file, keys)
    for k in keys:
        if os.environ.get(k):
            cfg[k] = os.environ[k]
    try:
        from app.alerts.notifier import AlertNotifier
    except Exception as exc:  # supervisor keeps working without notifications
        log.warning("Notifier unavailable (%s); crash notifications disabled", type(exc).__name__)
        return None
    notifier = AlertNotifier(
        webhook_url=cfg.get("ALERT_WEBHOOK_URL"),
        telegram_bot_token=cfg.get("ALERT_TELEGRAM_BOT_TOKEN"),
        telegram_chat_id=cfg.get("ALERT_TELEGRAM_CHAT_ID"),
        cooldown_seconds=300,
        app_label="Tradosphere supervisor",
    )
    log.info("Crash notifications: %s", ",".join(notifier.channels) or "not configured")
    return notifier


class InstanceLock:
    """Exclusive, crash-safe lock file (released by the OS if the process dies)."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._fh = None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = open(self.path, "a+")
        try:
            if IS_WINDOWS:
                import msvcrt

                self._fh.seek(0)
                msvcrt.locking(self._fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self._fh.close()
            self._fh = None
            return False
        self._fh.seek(0)
        self._fh.truncate()
        self._fh.write(str(os.getpid()))
        self._fh.flush()
        return True

    def release(self) -> None:
        if self._fh is not None:
            self._fh.close()
            self._fh = None


def _port_in_use(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(1.0)
        return s.connect_ex((host, port)) == 0


# Loopback probes must never go through a system or environment HTTP proxy
# (macOS/Windows proxy settings would otherwise route 127.0.0.1 through it).
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _http_get(url: str, timeout: float = 5.0, *, method: str = "GET",
              headers: dict[str, str] | None = None) -> tuple[int, dict | None]:
    try:
        req = urllib.request.Request(url, method=method, headers=headers or {},
                                     data=b"" if method == "POST" else None)
        with _OPENER.open(req, timeout=timeout) as resp:  # noqa: S310 (loopback only)
            body = resp.read(65536)
            try:
                return resp.status, json.loads(body)
            except ValueError:
                return resp.status, None
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read(65536))
        except Exception:
            return exc.code, None
    except Exception:
        return 0, None


class Supervisor:
    def __init__(self, args: argparse.Namespace, notifier) -> None:
        self.args = args
        self.notifier = notifier
        self.child: subprocess.Popen | None = None
        self.stop_event = threading.Event()
        self.restart_times: deque[float] = deque()
        self.backoff_index = 0
        self.restarts_total = 0
        self.base_url = f"http://{args.host}:{args.port}"
        self.liveness_interval = float(LIVENESS_INTERVAL)
        self.poll_interval = float(POLL_INTERVAL)
        self.startup_grace = float(STARTUP_GRACE)
        self.shutdown_timeout = float(SHUTDOWN_TIMEOUT)
        self.child_cmd: list[str] | None = None  # tests override the child command
        self.log_dir = Path(getattr(args, "log_dir", REPO_ROOT / "logs"))
        self._shutdown_token = secrets.token_urlsafe(32)
        self._console_fh = None
        self.started_at = time.monotonic()
        self.awaiting_recovery = False
        self.last_kill_reason: str | None = None

    def _command(self) -> list[str]:
        if self.child_cmd is not None:
            return list(self.child_cmd)
        exe = sys.executable
        if IS_WINDOWS and exe.lower().endswith("pythonw.exe"):
            console_exe = exe[: -len("pythonw.exe")] + "python.exe"
            if os.path.isfile(console_exe):
                exe = console_exe
        return [
            exe, "-m", "uvicorn", "app.main:app",
            "--host", self.args.host, "--port", str(self.args.port),
            "--no-access-log", "--timeout-graceful-shutdown", "20",
        ]

    # ----------------------------------------------------------------- child
    def _open_console_log(self):
        try:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            path = self.log_dir / "backend-console.log"
            if path.exists() and path.stat().st_size > CONSOLE_LOG_MAX_BYTES:
                rotated = path.with_suffix(".log.1")
                if rotated.exists():
                    rotated.unlink()
                path.rename(rotated)
            return open(path, "ab")
        except OSError as exc:
            log.warning("Cannot open backend console log (%s); output not captured", type(exc).__name__)
            return None

    def _spawn(self) -> None:
        cmd = self._command()
        env = dict(os.environ)
        env["TRADOSPHERE_SUPERVISOR_TOKEN"] = self._shutdown_token
        kwargs: dict = {"cwd": str(REPO_ROOT), "env": env}
        if IS_WINDOWS:
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        else:
            kwargs["start_new_session"] = True  # own process group: the whole tree can be killed
        if self._console_fh is not None:
            self._console_fh.close()
        self._console_fh = self._open_console_log()
        if self._console_fh is not None:
            kwargs["stdout"] = self._console_fh
            kwargs["stderr"] = subprocess.STDOUT
        log.info("Starting backend: %s", " ".join(cmd[1:]))
        self.child = subprocess.Popen(cmd, **kwargs)
        self.started_at = time.monotonic()

    def _kill_tree(self, child: subprocess.Popen) -> None:
        """Force-kill the child and its descendants (e.g. the backtest worker process)."""
        try:
            if IS_WINDOWS:
                subprocess.run(["taskkill", "/PID", str(child.pid), "/T", "/F"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15, check=False)
            else:
                try:
                    os.killpg(os.getpgid(child.pid), signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
        except Exception as exc:  # fall back to the direct child only
            log.warning("Tree kill failed (%s); killing child only", type(exc).__name__)
        try:
            child.kill()
        except OSError:
            pass
        try:
            child.wait(timeout=10)
        except subprocess.TimeoutExpired:
            log.error("Backend pid=%s did not die after kill", child.pid)

    def _request_graceful_stop(self, child: subprocess.Popen) -> None:
        status, _ = _http_get(f"{self.base_url}/internal/shutdown", timeout=3, method="POST",
                              headers={"X-Supervisor-Token": self._shutdown_token})
        if status == 202:
            return
        if IS_WINDOWS:
            child.send_signal(signal.CTRL_BREAK_EVENT)
        else:
            child.terminate()

    def _stop_child(self, *, force: bool = False) -> None:
        child = self.child
        if child is None:
            return
        if child.poll() is not None:
            if not IS_WINDOWS:  # reap any orphaned grandchildren left in the group
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError, OSError):
                    pass
            return
        if force:
            log.warning("Force-killing unresponsive backend pid=%s (no graceful wait)", child.pid)
            self._kill_tree(child)
            return
        log.info("Stopping backend pid=%s", child.pid)
        try:
            self._request_graceful_stop(child)
            child.wait(timeout=self.shutdown_timeout)
            if not IS_WINDOWS:
                try:
                    os.killpg(child.pid, signal.SIGKILL)  # leftover workers in the group
                except (ProcessLookupError, PermissionError, OSError):
                    pass
        except subprocess.TimeoutExpired:
            log.warning("Backend did not stop in %.0fs; killing", self.shutdown_timeout)
            self._kill_tree(child)
        except Exception as exc:
            log.warning("Error stopping backend (%s); killing", type(exc).__name__)
            self._kill_tree(child)

    def _notify(self, key: str, severity: str, title: str, message: str) -> None:
        if self.notifier is not None:
            self.notifier.notify(key=key, severity=severity, title=title, message=message)

    # ------------------------------------------------------------------ loop
    def _next_backoff(self) -> float:
        now = time.monotonic()
        if self.child is not None and now - getattr(self, "started_at", now) > STABLE_RESET_SECONDS:
            self.backoff_index = 0
        delay = BACKOFF_STEPS[min(self.backoff_index, len(BACKOFF_STEPS) - 1)]
        self.backoff_index += 1
        self.restart_times.append(now)
        while self.restart_times and now - self.restart_times[0] > CRASH_LOOP_WINDOW:
            self.restart_times.popleft()
        if len(self.restart_times) > CRASH_LOOP_MAX_RESTARTS:
            log.error("Crash loop: %d restarts in %ds; pausing %ds", len(self.restart_times), CRASH_LOOP_WINDOW, CRASH_LOOP_PAUSE)
            self._notify("supervisor:crash-loop", "CRITICAL", "Backend crash loop",
                         f"{len(self.restart_times)} restarts in {CRASH_LOOP_WINDOW // 60} min; pausing {CRASH_LOOP_PAUSE // 60} min")
            self.restart_times.clear()
            return float(CRASH_LOOP_PAUSE)
        return float(delay)

    def run(self) -> int:
        if _port_in_use(self.args.host, self.args.port):
            log.error("Port %s:%s already in use: another backend is running; refusing to start a duplicate",
                      self.args.host, self.args.port)
            return 3
        self._spawn()
        liveness_failures = 0
        last_probe = time.monotonic()
        last_ready_log = time.monotonic()
        last_ready_probe = 0.0
        self.awaiting_recovery = True
        last_wall = time.time()
        last_mono = time.monotonic()
        while not self.stop_event.is_set():
            self.stop_event.wait(self.poll_interval)
            if self.stop_event.is_set():
                break
            assert self.child is not None
            now = time.monotonic()
            wall = time.time()
            # Laptop sleep/hibernate: the wall clock jumps while the loop did not run.
            if (wall - last_wall) - (now - last_mono) > RESUME_GAP_SECONDS or (wall - last_wall) > RESUME_GAP_SECONDS + self.poll_interval * 5:
                log.warning("Resumed after ~%.0fs pause (sleep/hibernate); giving the backend a fresh grace period",
                            wall - last_wall)
                liveness_failures = 0
                last_probe = now
                self.started_at = now  # re-enter the startup grace window
            last_wall, last_mono = wall, now

            code = self.child.poll()
            restart_reason = None
            force_kill = False
            if code is not None:
                restart_reason = f"exited with code {code}"
            elif now - last_probe >= self.liveness_interval and now - self.started_at > self.startup_grace:
                last_probe = now
                status, _ = _http_get(f"{self.base_url}/health/live", timeout=LIVENESS_TIMEOUT)
                if status == 200:
                    liveness_failures = 0
                else:
                    liveness_failures += 1
                    log.warning("Liveness probe failed (%d/%d, status=%s)", liveness_failures, LIVENESS_FAILURES_TO_RESTART, status)
                    if liveness_failures >= LIVENESS_FAILURES_TO_RESTART:
                        restart_reason = "unresponsive (liveness probe failed)"
                        force_kill = True
            ready_due = (self.awaiting_recovery and now - last_ready_probe >= 2.0) or now - last_ready_log > 300
            if restart_reason is None and code is None and ready_due and liveness_failures == 0:
                last_ready_probe = now
                r_status, body = _http_get(f"{self.base_url}/health/ready", timeout=LIVENESS_TIMEOUT)
                state = (body or {}).get("status", "unknown") if isinstance(body, dict) else "unknown"
                if now - last_ready_log > 300:
                    log.info("Readiness: http=%s status=%s", r_status, state)
                    last_ready_log = now
                if self.awaiting_recovery and r_status == 200:
                    self.awaiting_recovery = False
                    took = now - self.started_at
                    if self.restarts_total == 0:
                        log.info("Backend ready %.1fs after start", took)
                    else:
                        log.info("Backend recovered: ready %.1fs after restart #%d", took, self.restarts_total)
                    if self.restarts_total > 0:
                        self._notify("supervisor:recovered", "INFO", "Backend recovered",
                                     f"Ready again {took:.0f}s after restart #{self.restarts_total} ({self.last_kill_reason})")

            if restart_reason is not None:
                self.restarts_total += 1
                self.last_kill_reason = restart_reason
                log.error("Backend %s; restart #%d", restart_reason, self.restarts_total)
                self._notify("supervisor:restart", "ERROR", "Backend restarted",
                             f"Backend {restart_reason}; supervisor restart #{self.restarts_total}")
                self._stop_child(force=force_kill)
                delay = self._next_backoff()
                log.info("Restarting in %.0fs", delay)
                if self.stop_event.wait(delay):
                    break
                liveness_failures = 0
                self._spawn()
                last_probe = time.monotonic()
                self.awaiting_recovery = True
                last_wall, last_mono = time.time(), time.monotonic()
        self._stop_child()
        if self._console_fh is not None:
            self._console_fh.close()
            self._console_fh = None
        log.info("Supervisor stopped")
        return 0

    def request_stop(self, *_: object) -> None:
        log.info("Stop requested")
        self.stop_event.set()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--env-file", default=str(REPO_ROOT / ".env"))
    parser.add_argument("--log-dir", default=str(REPO_ROOT / "logs"))
    parser.add_argument("--once-check", action="store_true", help="validate environment and exit")
    args = parser.parse_args(argv)

    _setup_logging(Path(args.log_dir))
    lock = InstanceLock(Path(args.log_dir) / "supervisor.lock")
    if not lock.acquire():
        log.error("Another supervisor already holds %s; exiting", lock.path)
        return 2
    try:
        notifier = _build_notifier(Path(args.env_file))
        if args.once_check:
            import uvicorn  # noqa: F401  (verifies the interpreter can run the backend)

            log.info("Environment OK: python=%s port_free=%s", sys.executable, not _port_in_use(args.host, args.port))
            return 0
        sup = Supervisor(args, notifier)
        signal.signal(signal.SIGINT, sup.request_stop)
        signal.signal(signal.SIGTERM, sup.request_stop)
        if IS_WINDOWS and hasattr(signal, "SIGBREAK"):
            signal.signal(signal.SIGBREAK, sup.request_stop)
        return sup.run()
    finally:
        if "notifier" in locals() and notifier is not None:
            notifier.close()
        lock.release()


if __name__ == "__main__":
    sys.exit(main())
