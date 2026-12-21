"""Exact write-receipt gate for Hermes builtin-memory compaction."""

import importlib.util
import logging
import sys
import tempfile
import types
from pathlib import Path
from unittest import mock


PLUGIN_PATH = Path(__file__).resolve().parents[1] / "integrations" / "hermes" / "__init__.py"


def load_plugin():
    agent_module = types.ModuleType("agent")
    agent_module.__path__ = []
    provider_module = types.ModuleType("agent.memory_provider")

    class MemoryProvider:
        pass

    class RecallStatus:
        def __init__(self, provider_label, count):
            self.provider_label = provider_label
            self.count = count

    provider_module.MemoryProvider = MemoryProvider
    provider_module.RecallStatus = RecallStatus
    provider_module.spawn_context_thread = lambda *args, **kwargs: None
    with mock.patch.dict(sys.modules, {"agent": agent_module, "agent.memory_provider": provider_module}):
        spec = importlib.util.spec_from_file_location("hermes_w7b_under_test", PLUGIN_PATH)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module


def setup_memory(module, directory):
    provider = module.AiduMEIProvider()
    provider._user = "test-user"
    provider._bank = "test-bank"
    entries = ["fact alpha", "fact beta", "fact gamma"]
    path = Path(directory) / "MEMORY.md"
    path.write_text(module.ENTRY_DELIMITER.join(entries), encoding="utf-8")
    return provider, entries, path


def test_all_exact_add_receipts_allow_compaction():
    module = load_plugin()
    with tempfile.TemporaryDirectory() as directory:
        provider, entries, path = setup_memory(module, directory)
        with mock.patch.object(provider, "_add_memory", return_value={"status": "ok", "write_outcome": "stored"}) as add:
            provider._spill_and_compact(path, "memory", entries, 1000)
        assert add.call_count == len(entries)
        assert module.POINTER_PREFIX in path.read_text(encoding="utf-8")


def test_one_missing_receipt_aborts_and_logs_unconfirmed_entry(caplog):
    module = load_plugin()
    with tempfile.TemporaryDirectory() as directory:
        provider, entries, path = setup_memory(module, directory)
        original = path.read_text(encoding="utf-8")
        receipts = iter([
            {"status": "ok", "write_outcome": "stored"},
            {"status": "ok", "write_outcome": "unknown"},
            {"status": "ok", "write_outcome": "stored"},
        ])
        with mock.patch.object(provider, "_add_memory", side_effect=lambda *a, **k: next(receipts)):
            with caplog.at_level(logging.WARNING):
                provider._spill_and_compact(path, "memory", entries, 1000)
        assert path.read_text(encoding="utf-8") == original
        assert "fact beta" in caplog.text
        assert "keeping builtin memory untouched" in caplog.text


def test_empty_search_during_degradation_cannot_replace_missing_receipt(caplog):
    module = load_plugin()
    with tempfile.TemporaryDirectory() as directory:
        provider, entries, path = setup_memory(module, directory)
        original = path.read_text(encoding="utf-8")
        with mock.patch.object(provider, "_add_memory", return_value={"status": "ok"}), \
             mock.patch.object(provider, "_request", return_value={"results": []}) as request:
            with caplog.at_level(logging.WARNING):
                provider._spill_and_compact(path, "memory", entries, 1000)
        request.assert_not_called()
        assert path.read_text(encoding="utf-8") == original
        assert "fact alpha" in caplog.text
        assert "receipts incomplete" in caplog.text
