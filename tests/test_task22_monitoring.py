"""Task 22 monitoring: F5 memory reporting, recovery notifications, real local webhook delivery."""

from __future__ import annotations

import http.server
import json
import os
import sys
import threading

import httpx
import pytest

from app.alerts.notifier import AlertNotifier
from app.alerts.service import AlertService
from app.config import Settings
from app.core.telemetry import SystemTelemetryService


def test_current_and_peak_memory_are_distinct_and_consistent() -> None:
    """F5: rss_mb is current memory; rss_peak_mb is the peak; both reported on every OS."""
    tel = SystemTelemetryService(settings=Settings(_env_file=None))
    before = tel.sample_process_resources()
    blob = bytearray(64 * 1024 * 1024)
    for i in range(0, len(blob), 4096):
        blob[i] = 1
    during = tel.sample_process_resources()
    assert during.rss_mb >= before.rss_mb + 40  # current memory follows a 64 MB allocation
    assert during.rss_peak_mb is not None and during.rss_peak_mb >= during.rss_mb
    del blob
    after = tel.sample_process_resources()
    assert after.rss_peak_mb is not None and after.rss_peak_mb >= during.rss_mb - 1
    if sys.platform != "win32":
        assert during.threads is not None and during.threads >= 1
        assert during.open_handles is not None and during.open_handles >= 0
    if sys.platform.startswith("linux") or sys.platform == "darwin":
        # current memory must not be the peak counter in disguise (the old macOS behaviour)
        import subprocess

        ps_kb = int(subprocess.run(["ps", "-o", "rss=", "-p", str(os.getpid())],
                                   capture_output=True, text=True).stdout.strip() or 0)
        if ps_kb:
            now = tel.sample_process_resources()
            assert abs(now.rss_mb - ps_kb / 1024.0) < max(16.0, 0.1 * now.rss_mb)


class _Receiver:
    """Throwaway local webhook endpoint (the safe test destination)."""

    def __init__(self) -> None:
        self.payloads: list[dict] = []
        receiver = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):  # noqa: D401
                pass

            def do_POST(self):  # noqa: N802
                n = int(self.headers.get("Content-Length") or 0)
                receiver.payloads.append(json.loads(self.rfile.read(n)))
                self.send_response(200)
                self.end_headers()

        self.server = http.server.HTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/hook"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.server.shutdown()


@pytest.fixture()
def receiver():
    r = _Receiver()
    yield r
    r.close()


def _notifier(url: str) -> AlertNotifier:
    # trust_env=False: deliver straight to the local receiver, never via a system proxy.
    return AlertNotifier(webhook_url=url, cooldown_seconds=0.0, retry_backoff_seconds=0.01,
                         http_client=httpx.Client(timeout=5.0, trust_env=False))


def test_warning_alert_and_its_recovery_are_delivered_over_http(receiver) -> None:
    notifier = _notifier(receiver.url)
    alerts = AlertService(notifier=notifier)
    alerts.raise_alert(alert_key="worker:ws_consumer", category="WORKER", severity="WARNING",
                       title="WS consumer restarted", message="worker crashed; restarted")
    alerts.raise_alert(alert_key="signal:x", category="SIGNAL", severity="INFO",
                       title="info only", message="not pushed")
    alerts.resolve_alert("worker:ws_consumer")
    alerts.resolve_alert("worker:ws_consumer")  # already resolved: no second notice
    notifier.flush(5.0)
    notifier.close()
    titles = [p["title"] for p in receiver.payloads]
    assert titles == ["WS consumer restarted", "Resolved: WS consumer restarted"]
    assert receiver.payloads[1]["severity"] == "INFO"


def test_failed_delivery_is_retried_then_counted_without_leaking_url(caplog) -> None:
    secret_url = "http://127.0.0.1:9/secret-token-abc123"
    notifier = _notifier(secret_url)
    notifier.notify(key="k", severity="ERROR", title="t", message="m")
    notifier.flush(10.0)
    notifier.close()
    assert notifier.failed_total == 1
    assert "secret-token-abc123" not in caplog.text


# ---------------------------------------------------------------- P2-08 AI budget
@pytest.mark.asyncio
async def test_daily_ai_token_budget_stops_provider_calls_and_resets_next_day() -> None:
    import json as _json
    from datetime import datetime, timedelta, timezone
    from typing import Any

    from app.ai.schemas import AiProviderResponse
    from app.ai.service import AiResearchService

    clock = {"now": datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)}
    settings = Settings(_env_file=None, market_data_enabled=False, database_enabled=False,
                        ai_enabled=True, ai_provider="openai_compatible", ai_api_key="sk-test",
                        ai_model="mock", ai_daily_token_budget=250)

    class Counting:
        provider_name = "mock"
        model_name = "mock"
        calls = 0

        async def generate_structured_explanation(self, **kwargs: Any):  # type: ignore[no-untyped-def]
            Counting.calls += 1
            return AiProviderResponse(
                provider="mock", model="mock",
                content=_json.dumps({"summary": "s", "bull_case_notes": [], "bear_case_notes": [],
                                     "risk_considerations": [], "uncertainty_statement": "u"}),
                prompt_tokens=100, completion_tokens=30, total_tokens=130,
            )

    svc = AiResearchService(settings=settings, provider=Counting(), utc_now_fn=lambda: clock["now"])
    r1 = await svc.analyze_symbol("BTCUSD", trigger_timeframe="15m")
    r2 = await svc.analyze_symbol("BTCUSD", trigger_timeframe="15m")
    r3 = await svc.analyze_symbol("BTCUSD", trigger_timeframe="15m")
    assert [r1.analysis_mode, r2.analysis_mode] == ["ai_assisted", "ai_assisted"]
    assert r3.analysis_mode == "degraded_ai_fallback"
    assert "budget" in (r3.ai_provider_error or "")
    assert Counting.calls == 2  # the third request never reached the provider
    assert svc.budget_status() == {"daily_token_budget": 250, "tokens_used_today": 260,
                                   "budget_exhausted": True}

    clock["now"] += timedelta(days=1)
    r4 = await svc.analyze_symbol("BTCUSD", trigger_timeframe="15m")
    assert r4.analysis_mode == "ai_assisted" and Counting.calls == 3
