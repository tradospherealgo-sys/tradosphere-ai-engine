"""Outbound failure notifications (generic JSON webhook and/or Telegram).

Alerts otherwise only live in the local database and dashboard, so nobody hears
about a failure on an unattended laptop. This notifier pushes WARNING and above
alerts, and health transitions, to an external channel.

Design constraints:
* never blocks the caller: a bounded queue drained by one daemon thread;
* deduplicates by key inside a cool-down window so a flapping feed cannot spam;
* never logs or returns the webhook URL or bot token;
* disabled (no-op) unless a channel is configured.
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
import logging
import queue
import threading
import time
from typing import Any

import httpx

logger = logging.getLogger(__name__)

_NOTIFIER_THREAD_NAME = "alert-notifier"


def _drop_notifier_http_logs(record: logging.LogRecord) -> bool:
    # httpx logs full request URLs at INFO; webhook URLs and Telegram bot tokens are
    # secrets, so requests made by the notifier thread are never logged.
    return threading.current_thread().name != _NOTIFIER_THREAD_NAME


logging.getLogger("httpx").addFilter(_drop_notifier_http_logs)
logging.getLogger("httpcore").addFilter(_drop_notifier_http_logs)

_SEVERITY_RANK = {"INFO": 0, "WARNING": 1, "ERROR": 2, "CRITICAL": 3}


@dataclass(frozen=True)
class Notification:
    key: str
    severity: str
    title: str
    message: str


class AlertNotifier:
    """Fire-and-forget outbound notifier with dedup and bounded memory."""

    def __init__(
        self,
        *,
        webhook_url: str | None = None,
        telegram_bot_token: str | None = None,
        telegram_chat_id: str | None = None,
        min_severity: str = "WARNING",
        cooldown_seconds: float = 900.0,
        app_label: str = "Tradosphere AI Engine",
        http_client: httpx.Client | None = None,
        max_queue: int = 100,
        monotonic_fn: Any = time.monotonic,
        retry_backoff_seconds: float = 2.0,
    ) -> None:
        self._retry_backoff = retry_backoff_seconds
        self._webhook_url = (webhook_url or "").strip() or None
        self._tg_token = (telegram_bot_token or "").strip() or None
        self._tg_chat = (telegram_chat_id or "").strip() or None
        self._min_rank = _SEVERITY_RANK.get(min_severity.upper(), 1)
        self._cooldown = cooldown_seconds
        self._label = app_label
        self._client = http_client
        self._owns_client = http_client is None
        self._queue: queue.Queue[Notification | None] = queue.Queue(maxsize=max_queue)
        self._last_sent: OrderedDict[str, float] = OrderedDict()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._now = monotonic_fn
        self.sent_total = 0
        self.failed_total = 0
        self.dropped_total = 0
        self.suppressed_total = 0
        self.last_error: str | None = None

    @property
    def enabled(self) -> bool:
        return self._webhook_url is not None or (self._tg_token is not None and self._tg_chat is not None)

    @property
    def channels(self) -> list[str]:
        out = []
        if self._webhook_url:
            out.append("webhook")
        if self._tg_token and self._tg_chat:
            out.append("telegram")
        return out

    # ------------------------------------------------------------------ public
    def notify(self, *, key: str, severity: str, title: str, message: str, force: bool = False) -> bool:
        """Queue a notification. Returns True if queued (False if filtered/deduped/full)."""
        if not self.enabled:
            return False
        if _SEVERITY_RANK.get(severity.upper(), 0) < self._min_rank and not force:
            return False
        now = self._now()
        with self._lock:
            last = self._last_sent.get(key)
            if last is not None and (now - last) < self._cooldown and not force:
                self.suppressed_total += 1
                return False
            self._last_sent[key] = now
            self._last_sent.move_to_end(key)
            while len(self._last_sent) > 2000:
                self._last_sent.popitem(last=False)
        try:
            self._queue.put_nowait(Notification(key=key, severity=severity.upper(), title=title, message=message))
        except queue.Full:
            self.dropped_total += 1
            return False
        self._ensure_worker()
        return True

    def flush(self, timeout: float = 5.0) -> None:
        """Wait (bounded) until queued notifications have been attempted."""
        deadline = time.monotonic() + timeout
        while not self._queue.empty() and time.monotonic() < deadline:
            time.sleep(0.02)
        # allow the in-flight item to finish
        with self._lock:
            pass

    def close(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            try:
                self._queue.put_nowait(None)
            except queue.Full:
                pass
            self._thread.join(timeout=5.0)
        if self._owns_client and self._client is not None:
            self._client.close()
            self._client = None

    # ----------------------------------------------------------------- worker
    def _ensure_worker(self) -> None:
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._run, name=_NOTIFIER_THREAD_NAME, daemon=True)
                self._thread.start()

    def _http(self) -> httpx.Client:
        if self._client is None:
            self._client = httpx.Client(timeout=10.0, follow_redirects=False)
        return self._client

    def _run(self) -> None:
        while True:
            item = self._queue.get()
            if item is None:
                return
            self._deliver(item)

    def _deliver(self, item: Notification) -> None:
        text = f"[{item.severity}] {self._label}: {item.title}\n{item.message}"[:3500]
        ok = True
        if self._webhook_url:
            ok &= self._post(
                self._webhook_url,
                {
                    "source": self._label,
                    "key": item.key,
                    "severity": item.severity,
                    "title": item.title,
                    "message": item.message,
                    # Slack / Discord compatible fields
                    "text": text,
                    "content": text[:1900],
                },
                channel="webhook",
            )
        if self._tg_token and self._tg_chat:
            ok &= self._post(
                f"https://api.telegram.org/bot{self._tg_token}/sendMessage",
                {"chat_id": self._tg_chat, "text": text, "disable_web_page_preview": True},
                channel="telegram",
            )
        if ok:
            self.sent_total += 1

    def _post(self, url: str, payload: dict[str, Any], *, channel: str) -> bool:
        for attempt in range(3):
            try:
                resp = self._http().post(url, json=payload)
                if resp.status_code < 300:
                    return True
                retryable = resp.status_code == 429 or resp.status_code >= 500
                self.last_error = f"{channel} HTTP {resp.status_code}"
                if not retryable:
                    break
            except httpx.HTTPError as exc:
                self.last_error = f"{channel} {type(exc).__name__}"
            time.sleep(min(self._retry_backoff * (attempt + 1), 5.0))
        self.failed_total += 1
        # Never log the URL / token: only the channel and status.
        logger.warning("Outbound alert notification failed (%s)", self.last_error)
        return False

    def status(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "channels": self.channels,
            "sent_total": self.sent_total,
            "failed_total": self.failed_total,
            "dropped_total": self.dropped_total,
            "suppressed_total": self.suppressed_total,
            "last_error": self.last_error,
        }
