"""Session isolation and lifecycle contracts for the Hermes provider."""

import importlib.util
import json
import logging
import sys
import types
from pathlib import Path
from unittest import mock


PLUGIN_PATH = Path(__file__).resolve().parents[1] / "integrations" / "hermes" / "__init__.py"


def load_plugin():
    agent = types.ModuleType("agent")
    agent.__path__ = []
    provider = types.ModuleType("agent.memory_provider")

    class RecallStatus:
        def __init__(self, provider_label, count):
            self.provider_label = provider_label
            self.count = count

    provider.MemoryProvider = type("MemoryProvider", (), {})
    provider.RecallStatus = RecallStatus
    provider.spawn_context_thread = lambda *args, **kwargs: None
    with mock.patch.dict(sys.modules, {"agent": agent, "agent.memory_provider": provider}):
        spec = importlib.util.spec_from_file_location("hermes_u1_under_test", PLUGIN_PATH)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module


def test_switch_updates_session_clears_cache_and_recall():
    module = load_plugin()
    provider = module.AiduMEIProvider()
    provider._session_id = provider._active_recall_session = "old"
    provider._prefetch_cache[("old", "q")] = ("result", 1, 0, 0)
    provider._last_recall_by_session["old"] = module.RecallStatus("aiduMEI", 1)
    provider.on_session_switch("new", reset=False, rewound=True, extra=True)
    assert provider._session_id == "new"
    assert provider._prefetch_cache == {}
    assert provider.recall_status() is None


def test_reset_persists_volatile_items_before_switch(tmp_path):
    provider = load_plugin().AiduMEIProvider()
    provider._queue_path = tmp_path / "queue.jsonl"
    item = {"id": "volatile", "payload": [], "kind": "turn", "meta": {}, "enqueued_at": 1}
    provider._pending.append(item)
    provider._volatile_ids.add(item["id"])
    provider.on_session_switch("next", reset=True)
    assert json.loads(provider._queue_path.read_text().strip())["id"] == "volatile"
    assert provider._session_id == "next"
    assert item["id"] not in provider._volatile_ids


def test_cache_isolated_by_session_and_search_body_has_session():
    provider = load_plugin().AiduMEIProvider()
    provider._session_id = provider._active_recall_session = "A"
    with mock.patch.object(provider, "_request", return_value={"results": [{"memory": "one"}]}) as request:
        first = provider.prefetch("same")
        provider.prefetch("same", session_id="B")
    assert request.call_count == 2
    assert request.call_args_list[0].args[2]["session_id"] == "A"
    assert request.call_args_list[1].args[2]["session_id"] == "B"
    assert first


def test_cache_count_matches_and_expires_after_300_seconds(monkeypatch):
    module = load_plugin()
    provider = module.AiduMEIProvider()
    provider._session_id = provider._active_recall_session = "A"
    now = [1000.0]
    monkeypatch.setattr(module.time, "time", lambda: now[0])
    with mock.patch.object(provider, "_request", return_value={"results": [
        {"memory": "one"}, {"memory": "two"}, {"memory": "three"},
    ]}) as request:
        provider.prefetch("q", session_id="A")
        first_count = provider.recall_status().count
        provider.prefetch("q", session_id="A")
        assert provider.recall_status().count == first_count == 3
        now[0] += 301
        provider.prefetch("q", session_id="A")
    assert request.call_count == 2


def test_recall_status_does_not_leak_after_switch():
    provider = load_plugin().AiduMEIProvider()
    provider._session_id = provider._active_recall_session = "A"
    with mock.patch.object(provider, "_request", return_value={"results": [{"memory": "a"}]}):
        provider.prefetch("q")
    assert provider.recall_status().count == 1
    provider.on_session_switch("B")
    assert provider.recall_status() is None


def test_cross_session_logging_counts_top_level_and_metadata(caplog):
    provider = load_plugin().AiduMEIProvider()
    provider._session_id = provider._active_recall_session = "current-session"
    with mock.patch.object(provider, "_request", return_value={"results": [
        {"memory": "one", "session_id": "other"},
        {"memory": "two", "metadata": {"session_id": "elsewhere"}},
        {"memory": "three", "metadata": {"session_id": "current-session"}},
    ]}):
        with caplog.at_level(logging.INFO, logger="hermes.memory.aidumei"):
            provider.prefetch("q")
    assert "hits=3 session=current- cross_session=2" in caplog.text


def test_recall_status_follows_last_completed_prefetch_when_switch_is_async():
    # Host queues on_session_switch on a background worker; a turn can call
    # prefetch(session_id=...) before the switch hook runs. recall_status must
    # describe that latest prefetch, never a stale active-session entry.
    provider = load_plugin().AiduMEIProvider()
    provider._session_id = provider._active_recall_session = "A"
    with mock.patch.object(provider, "_request", return_value={"results": [{"memory": "a"}, {"memory": "b"}]}):
        provider.prefetch("qA", session_id="A")
    with mock.patch.object(provider, "_request", return_value={"results": [{"memory": "b1"}]}):
        provider.prefetch("qB", session_id="B")
    # _session_id intentionally NOT switched yet (async hook pending):
    assert provider._session_id == "A"
    assert provider.recall_status().count == 1
