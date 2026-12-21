import sqlite3

import pytest
import requests

from ducky import consolidate, llm_client


def _llm_config(monkeypatch, fallbacks):
    monkeypatch.setattr(llm_client, "get_llm_config", lambda: {
        "api_key": "test", "model": "primary", "fallbacks": fallbacks, "base_url": "http://local/v1",
    })
    monkeypatch.setattr("ducky.engine_mode.cloud_egress_allowed", lambda _which: True)


@pytest.mark.parametrize("failure_count,expected_sleeps", [(2, [2, 8]), (3, [2, 8, 30])])
def test_call_llm_retries_same_model_with_schedule(monkeypatch, failure_count, expected_sleeps):
    _llm_config(monkeypatch, [])
    calls, sleeps = [], []

    def completion(endpoint, api_key, model, messages, max_tokens, temperature, timeout, effort, stage):
        calls.append(model)
        if len(calls) <= failure_count:
            raise requests.ConnectionError("offline")
        return "recovered", False

    monkeypatch.setattr(llm_client, "_completion_attempt", completion)
    monkeypatch.setattr(llm_client, "_RETRY_SLEEP", sleeps.append)
    assert llm_client.call_llm("prompt") == "recovered"
    assert calls == ["primary"] * (failure_count + 1)
    assert sleeps == expected_sleeps


def test_call_llm_tries_each_fallback_after_four_network_failures(monkeypatch):
    chain = ["backup1", "backup2"]
    _llm_config(monkeypatch, chain)
    calls, sleeps = [], []

    def completion(endpoint, api_key, model, messages, max_tokens, temperature, timeout, effort, stage):
        calls.append(model)
        raise requests.Timeout("offline")

    monkeypatch.setattr(llm_client, "_completion_attempt", completion)
    monkeypatch.setattr(llm_client, "_RETRY_SLEEP", sleeps.append)
    assert llm_client.call_llm("prompt") is None
    assert calls == [m for m in ["primary", *chain] for _ in range(4)]
    assert sleeps == [2, 8, 30] * 3


def _scope_databases():
    memory = sqlite3.connect(":memory:")
    memory.executescript("""
    CREATE TABLE memories(mid INTEGER PRIMARY KEY, id TEXT, content TEXT, user_id TEXT,
        bank_id TEXT, memory_type TEXT, metadata TEXT, created_at TEXT, session_id TEXT);
    CREATE TABLE memory_vectors(mid INTEGER PRIMARY KEY, embedding BLOB);
    """)
    for mid in range(1, 8):
        memory.execute("INSERT INTO memories VALUES(?,?,?,?,?,?,?,?,?)",
                       (mid, f"m{mid}", f"Memory content number {mid}", "u", "default", "FACTS", "{}",
                        f"2026-01-0{mid}T00:00:00+00:00", ""))
    facts = sqlite3.connect(":memory:")
    consolidate.ensure_schema(facts)
    return memory, facts


def test_run_scope_aborts_after_five_failures_and_keeps_watermark(monkeypatch):
    memory, facts = _scope_databases()
    monkeypatch.setattr(consolidate, "build_clusters", lambda rows, seeds, threshold: [[i] for i in range(7)])
    calls = []

    def failed(_members, _llm):
        calls.append(1)
        return None

    monkeypatch.setattr(consolidate, "judge_cluster", failed)
    first = consolidate.run_scope(memory, facts, "u", use_llm=True, llm=lambda *_: None)
    assert first["aborted"] is True
    assert first["aborted_reason"] == "five_consecutive_llm_failures"
    assert len(calls) == 5
    assert first["watermark_to"] == first["watermark_from"] == 0
    assert facts.execute("SELECT aborted, watermark_to FROM consolidation_runs").fetchone() == (1, 0)

    # Exact copies are committed once even when the same incremental window is rerun.
    memory.execute("UPDATE memories SET content='A shared exact memory text' WHERE mid IN (1,2)")
    again = consolidate.run_scope(memory, facts, "u", use_llm=True, llm=lambda *_: None)
    assert again["watermark_to"] == 0
    assert facts.execute("SELECT COUNT(*) FROM consolidation_links").fetchone()[0] == 1
    assert facts.execute("SELECT COUNT(DISTINCT superseded_id) FROM consolidation_links").fetchone()[0] == 1


def test_background_loop_runs_up_to_three_catchups(monkeypatch):
    monkeypatch.setattr(consolidate, "consolidate_mode", lambda: "shadow")
    monkeypatch.setattr(consolidate, "run_hour", lambda: 3)
    run_calls, sleeps = [], []

    def run_all():
        run_calls.append(1)
        return [{"aborted": True}]

    def shutdown_sleep(seconds):
        sleeps.append(seconds)
        return len(sleeps) < 5  # initial run and three catch-ups, then exit at normal cadence

    monkeypatch.setattr(consolidate, "run_all", run_all)
    monkeypatch.setattr("ducky.shutdown.sleep", shutdown_sleep)
    consolidate.consolidate_background_loop()
    assert len(run_calls) == 4
    assert sleeps.count(1800) == 3
    assert sleeps[-1] == 120

