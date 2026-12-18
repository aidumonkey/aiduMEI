"""Offline contract tests for the current Hermes aiduMEI provider."""

import importlib.util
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

    with mock.patch.dict(sys.modules, {
        "agent": agent_module,
        "agent.memory_provider": provider_module,
    }):
        spec = importlib.util.spec_from_file_location("hermes_aidumei_under_test", PLUGIN_PATH)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module


def test_prefetch_formats_results_and_uses_cache():
    module = load_plugin()
    provider = module.AiduMEIProvider()
    with mock.patch.object(provider, "_request", return_value={
        "results": [{"memory": "甲"}, {"memory": "乙"}],
    }) as request:
        first = provider.prefetch("查询")
        second = provider.prefetch("查询")

    assert first.startswith("aiduMEI 召回：")
    assert "- 甲" in first
    assert "- 乙" in first
    assert second == first
    request.assert_called_once()


def test_prefetch_returns_empty_string_on_request_error():
    module = load_plugin()
    provider = module.AiduMEIProvider()
    with mock.patch.object(provider, "_request", side_effect=RuntimeError("offline")):
        assert provider.prefetch("查询") == ""


def test_read_entries_discards_empty_entries():
    module = load_plugin()
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "memory.md"
        path.write_text("a\n§\nb\n§\n\n", encoding="utf-8")
        assert module.AiduMEIProvider._read_entries(path) == ["a", "b"]


def test_tool_schemas_contain_expected_names():
    module = load_plugin()
    provider = module.AiduMEIProvider()
    names = {schema["name"] for schema in provider.get_tool_schemas()}
    assert names == {"aidumei_search", "aidumei_remember", "aidumei_distill"}


def test_default_identity_is_sanitized():
    module = load_plugin()
    assert "dudu" not in module.DEFAULT_KEY_FILE.lower()
    assert module.DEFAULT_USER == "default"
    assert module.DEFAULT_BANK == "default"
