"""Small, in-process, identifier-free telemetry for the third-party identify endpoint."""
import time
from collections import deque
from threading import Lock

WINDOW_MINUTES = 60
_STATUS_GROUPS = ("accepted", "unauthorized", "forbidden", "not_found", "throttled", "server_error", "other_error")


def _group(status):
    return {
        401: "unauthorized", 403: "forbidden", 404: "not_found", 429: "throttled",
    }.get(status, "accepted" if 200 <= status < 300 else "server_error" if status >= 500 else "other_error")


class IdentifyAPIMetrics:
    """Keep at most sixty clock-minute aggregates, no individual request rows."""

    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._buckets = deque(maxlen=WINDOW_MINUTES)
        self._lock = Lock()

    def _current_minute(self):
        now = int(self._clock() // 60)
        while self._buckets and self._buckets[0][0] <= now - WINDOW_MINUTES:
            self._buckets.popleft()
        return now

    def record(self, status):
        group = _group(status)
        with self._lock:
            minute = self._current_minute()
            if not self._buckets or self._buckets[-1][0] != minute:
                self._buckets.append((minute, dict.fromkeys(_STATUS_GROUPS, 0)))
            self._buckets[-1][1][group] += 1

    def snapshot(self):
        with self._lock:
            self._current_minute()
            totals = dict.fromkeys(_STATUS_GROUPS, 0)
            for _, groups in self._buckets:
                for group, count in groups.items():
                    totals[group] += count
        attempts = sum(totals.values())
        failures = attempts - totals["accepted"]
        return {
            "window_seconds": WINDOW_MINUTES * 60,
            "requests": attempts,
            "http_failures": failures,
            "failure_rate": round(failures / attempts, 4) if attempts else None,
            "by_status": totals,
        }
