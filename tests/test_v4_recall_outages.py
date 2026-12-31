"""Replay final verdict events, never raw requests or unrelated leg logs."""
import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor

import pytest

from ducky import recall_outages as outages


def replay(records):
    """Merge journal exports by cursor; overlapping rotations may be out of order."""
    pattern = re.compile(
        r"\u53ec\u56de\u5224\u8bed degraded\uff1aempty_after_leg_failure"
        r"\uff08vector_leg=([^\uff09]*)\uff09(?: embedding_ms=(\d+(?:\.\d+)?))?")
    events = {}
    for row in records:
        message = row.get("MESSAGE")
        match = pattern.search(message) if isinstance(message, str) else None
        if match:
            stamp = int(row["__REALTIME_TIMESTAMP"]) / 1e6
            events[row["__CURSOR"]] = (stamp, outages._reason(match[1]),
                                        float(match[2]) if match[2] else None)
    window = outages.OutageWindow(lambda: now)
    reports = []
    for now, reason, ms in sorted(events.values(), key=lambda event: event[0]):
        report = window.record(reason, ms)
        if report:
            reports.append(report)
    return len(events), reports


def test_threshold_expiry_and_rate_limit():
    now = 100000
    window = outages.OutageWindow(lambda: now)
    for _ in range(20):
        assert window.record("embedding_timeout", None) is None
    now += 1
    summary = window.record("embedding_http_400", 42)
    assert summary["count"] == 21
    assert summary["avg_embedding_ms"] == 42
    assert summary["timed_count"] == 1
    assert summary["upstream_status"] == {"unknown": 20, "400": 1}
    assert summary["from_utc"] != summary["to_utc"]
    now += 3599
    assert window.record("embedding_timeout", 84) is None
    now += 1
    assert window.record("embedding_timeout", None)["avg_embedding_ms"] == 63
    now = 100000 + 86400
    assert window.record("embedding_timeout", None) is None
    for _ in range(16):
        assert window.record("embedding_timeout", None) is None
    assert window.record("embedding_timeout", None)["count"] == 21


def test_concurrent_count_and_bounded_overflow(monkeypatch):
    now = 100000
    monkeypatch.setattr(outages, "_LIMIT", 30)
    window = outages.OutageWindow(lambda: now)
    with ThreadPoolExecutor(max_workers=4) as pool:
        reports = list(pool.map(lambda _: window.record("embedding_timeout", None), range(40)))
    assert [r["count"] for r in reports if r] == [21]
    now += 3600
    report = window.record("embedding_timeout", None)
    assert report["truncated"] and report["count"] == 30
    assert report["timed_count"] == 0 and report["avg_embedding_ms"] is None


def test_replay_rotations_missing_timing_and_redaction(monkeypatch, caplog):
    logger = logging.getLogger("test.outages")
    monkeypatch.setattr(outages, "_window", outages.OutageWindow())
    outages.log_degraded(logger, "weak_after_leg_failure", {})
    for _ in range(20):
        outages.log_degraded(logger, "empty_after_leg_failure",
                             {"error": "embedding_timeout", "embedding_ms": 123.5})
    assert "recall_empty_24h" not in caplog.text
    outages.log_degraded(logger, "empty_after_leg_failure",
                         {"error": "private input", "embedding_ms": float("nan")})
    assert "private input" not in caplog.text
    lines = caplog.messages
    assert lines[-1].startswith("recall_empty_24h ")
    assert sum("empty_after_leg_failure" in line for line in lines) == 21
    expected = json.loads(lines[-1].split(" ", 1)[1])
    assert expected["reasons"] == {"embedding_timeout": 20, "unknown": 1}
    rows = [{"__CURSOR": str(i), "__REALTIME_TIMESTAMP": "100000000", "MESSAGE": line}
            for i, line in enumerate(lines)]
    rows[1]["MESSAGE"] = rows[1]["MESSAGE"].split(" embedding_ms=")[0]
    total, reports = replay(rows[10:] + rows[:15] + [{"MESSAGE": "native add: embedding_timeout"}])
    assert total == 21 and len(reports) == 1
    assert reports[0]["timed_count"] == 19
    assert reports[0]["avg_embedding_ms"] == 123.5


@pytest.mark.parametrize("bare", [False, True])
def test_search_logs_one_final_event(tmp_path, monkeypatch, caplog, bare):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from ducky import gear
    from ducky.hot import search
    from ducky.memory_kernel.impl_native import NativeMemory

    class Down:
        def embed(self, *args):
            raise TimeoutError("synthetic")

    monkeypatch.setenv("AIDUMEI_ENGINE_MODE", "cloud")
    monkeypatch.setenv("AIDUMEI_MEMORY_KERNEL", "native")
    monkeypatch.setenv("AIDUMEM_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(search, "_try_workspace_route", lambda *a, **kw: None)
    if bare:
        def unavailable():
            raise ImportError("synthetic")
        monkeypatch.setattr(search, "lazy_import_hybrid", unavailable)
    gear._EMBED.reset()
    window = outages.OutageWindow()
    monkeypatch.setattr(outages, "_window", window)
    for _ in range(20):
        window.record("embedding_timeout", None)
    memory = NativeMemory(str(tmp_path / "synthetic.db"), embedder=Down())
    monkeypatch.setattr(search, "get_memory", lambda: memory)
    app = FastAPI()
    search.register_search_routes(app)
    try:
        with TestClient(app) as client:
            body = client.post("/search", json={"query": "synthetic", "user_id": "synthetic"}).json()
        assert body["verdict_basis"] == "empty_after_leg_failure"
        assert "embedding_ms" not in body["_recall_legs"]
        reports = [json.loads(line.split(" ", 1)[1]) for line in caplog.messages
                   if line.startswith("recall_empty_24h ")]
        assert len(reports) == 1 and reports[0]["count"] == 21
        assert reports[0]["timed_count"] == 1
        assert reports[0]["avg_embedding_ms"] >= 0
    finally:
        memory.conn.close()
        gear._EMBED.reset()
