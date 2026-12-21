"""Durable write-queue contracts for the Hermes provider."""

import importlib.util
import json
import sys
import types
from pathlib import Path
from unittest import mock


PLUGIN_PATH = Path(__file__).resolve().parents[1] / "integrations" / "hermes" / "__init__.py"


def load_plugin():
    agent = types.ModuleType("agent")
    agent.__path__ = []
    provider = types.ModuleType("agent.memory_provider")
    provider.MemoryProvider = type("MemoryProvider", (), {})
    provider.RecallStatus = type("RecallStatus", (), {})
    provider.spawn_context_thread = lambda *args, **kwargs: None
    with mock.patch.dict(sys.modules, {"agent": agent, "agent.memory_provider": provider}):
        spec = importlib.util.spec_from_file_location("hermes_w7e_under_test", PLUGIN_PATH)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module


def test_enqueue_survives_restart_flush_and_clears_file(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    module = load_plugin()
    first = module.AiduMEIProvider()
    first._enqueue(json.dumps([{"role": "user", "content": "durable"}]), "turn", {"source": "test"})
    path = tmp_path / ".aidumei-hermes" / "write-queue.jsonl"
    record = json.loads(path.read_text(encoding="utf-8"))
    assert record["payload"][0]["content"] == "durable"
    assert "enqueued_at" in record

    restarted = module.AiduMEIProvider()
    with mock.patch.object(restarted, "_request", return_value={}) as request:
        restarted.initialize("s")
    request.assert_called_once()
    assert path.read_text(encoding="utf-8") == ""


def test_corrupt_line_is_skipped_and_valid_line_is_flushed(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("HOME", str(tmp_path))
    path = tmp_path / ".aidumei-hermes" / "write-queue.jsonl"
    path.parent.mkdir()
    valid = {"id": "one", "payload": [], "kind": "turn", "meta": {}, "enqueued_at": 1}
    path.write_text("{broken\n" + json.dumps(valid) + "\n", encoding="utf-8")
    module = load_plugin()
    provider = module.AiduMEIProvider()
    with mock.patch.object(provider, "_request", return_value={}) as request:
        provider.initialize("s")
    request.assert_called_once()
    assert "corrupt" in caplog.text
    assert path.read_text(encoding="utf-8") == ""


def test_queue_persistence_failure_does_not_escape_write_hook(tmp_path):
    module = load_plugin()
    provider = module.AiduMEIProvider()
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("x", encoding="utf-8")
    provider._queue_path = blocker / "queue.jsonl"
    provider.sync_turn("user", "assistant")
    assert len(provider._pending) == 1
