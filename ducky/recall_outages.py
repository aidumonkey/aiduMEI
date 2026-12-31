"""Process-local rolling diagnostics for final empty degraded searches only."""
import json
import re
import threading
import time
from collections import Counter, deque
from datetime import datetime, timezone

_DAY = 86400
_LIMIT = 65536
_HTTP = re.compile(r"embedding_http_([1-5][0-9]{2})")
_REASONS = {
    "embedding_timeout", "embedding_disconnect", "embedding_invalid_response",
    "embedding_unconfigured", "embedding_empty_response", "embedding_unavailable",
    "embedding_probe_budget", "embedding_probe_queued",
}


def _utc(timestamp):
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat(timespec="seconds")


def _reason(value):
    if isinstance(value, str) and (value in _REASONS or _HTTP.fullmatch(value)):
        return value
    return "unknown"


class OutageWindow:
    """Keep (now - 24h, now]; on overflow report an explicit lower bound."""

    def __init__(self, clock=time.time):
        self._clock = clock
        self._lock = threading.Lock()
        self._events = deque(maxlen=_LIMIT)
        self._last_report = None
        self._evicted = None

    def record(self, reason, elapsed_ms):
        with self._lock:
            now = self._clock()
            events = self._events
            if events and now < events[-1][0]:
                # A backwards wall-clock step invalidates expiry order.
                events.clear()
                self._evicted = self._last_report = None
            while events and events[0][0] <= now - _DAY:
                events.popleft()
            if len(events) == _LIMIT:
                self._evicted = events[0][0]
            events.append((now, reason, elapsed_ms))
            if len(events) <= 20:
                self._last_report = None
                return None
            if self._last_report is not None and now - self._last_report < 3600:
                return None
            self._last_report = now
            snapshot = list(events)
            truncated = self._evicted is not None and self._evicted > now - _DAY

        timings = [ms for _, _, ms in snapshot if ms is not None]
        codes = Counter()
        reasons = Counter()
        for _, error, _ in snapshot:
            match = _HTTP.fullmatch(error)
            codes[match[1] if match else "unknown"] += 1
            reasons["http" if match else error] += 1
        return {
            "from_utc": _utc(snapshot[0][0]), "to_utc": _utc(now),
            "count": len(snapshot), "truncated": truncated,
            "avg_embedding_ms": round(sum(timings) / len(timings), 2) if timings else None,
            "timed_count": len(timings), "upstream_status": dict(codes),
            "reasons": dict(reasons),
        }


_window = OutageWindow()


def log_degraded(logger, basis, telemetry):
    reason = _reason(telemetry.get("degradation_reason") or telemetry.get("error"))
    ms = telemetry.get("embedding_ms")
    if type(ms) not in (float, int) or not 0 <= ms <= 86400000:
        ms = None
    logger.warning("召回判语 degraded：%s（vector_leg=%s） embedding_ms=%s",
                   basis, reason, round(ms, 2) if ms is not None else "unknown")
    if basis == "empty_after_leg_failure":
        report = _window.record(reason, ms)
        if report:
            logger.warning("recall_empty_24h %s", json.dumps(report, sort_keys=True))
