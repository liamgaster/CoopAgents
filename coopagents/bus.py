"""In-process wakeups for event long-polling (durable events live in SQLite)."""

from __future__ import annotations

import threading
import time


class EventBus:
    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._last: dict[str, int] = {}

    def publish(self, topic: str, event: dict) -> None:
        seq = int(event.get("seq") or 0)
        with self._cond:
            if seq > self._last.get(topic, 0):
                self._last[topic] = seq
            self._cond.notify_all()

    def wait(self, topic: str, since: int, timeout: float) -> None:
        """Block until the topic has an event newer than `since` (or timeout)."""
        deadline = time.monotonic() + max(0.0, float(timeout))
        with self._cond:
            while self._last.get(topic, 0) <= since:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return
                self._cond.wait(remaining)
