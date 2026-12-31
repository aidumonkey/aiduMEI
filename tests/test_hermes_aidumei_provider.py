"""Offline contract tests for the current Hermes aiduMEI provider."""

import ast
import importlib.util
import json
import os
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


def test_registration_and_display_identity_are_stable():
    module = load_plugin()
    captured = []
    module.register(types.SimpleNamespace(register_memory_provider=captured.append))
    assert len(captured) == 1
    provider = captured[0]
    manifest = (PLUGIN_PATH.parent / "plugin.yaml").read_text(encoding="utf-8")
    assert provider.name == "aidumei"
    assert 'name: aidumei' in manifest
    assert 'label: aiduMEI' in manifest
    names = {schema["name"] for schema in provider.get_tool_schemas()}
    assert names == {"aidumei_search", "aidumei_remember", "aidumei_distill"}
    assert module.DEFAULT_USER == "default"
    assert module.DEFAULT_BANK == "default"


def assert_secret_scope_request(path):
    """Verify Hermes scoped credentials and namespace reach the real HTTP request."""
    assert path == PLUGIN_PATH
    with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {
        "HOME": home,
        "USERPROFILE": home,
        "AIDUMEI_API_KEY": "process-fixture",
    }, clear=True):
        (Path(home) / "config.yaml").write_text(json.dumps({
            "memory": {"aidumei": {"user_id": "profile-user", "bank_id": "profile-bank"}}
        }), encoding="utf-8")
        module = load_plugin()
        provider = module.AiduMEIProvider()
        with mock.patch.object(module, "_get_scoped_secret", return_value="scope-fixture"), \
                mock.patch.object(module.urllib.request, "urlopen") as send:
            send.return_value.__enter__.return_value.read.return_value = b"{}"
            provider.initialize("profile-session", hermes_home=home)
            provider._add_memory("fixture")
            send.assert_called_once()
            request = send.call_args.args[0]
            assert request.get_header("Authorization") == "Bearer scope-fixture"
            body = json.loads(request.data)
            assert body["user_id"] == body["caller_user_id"] == "profile-user"
            assert body["bank_id"] == "profile-bank"
            assert provider._memory_path("user") == Path(home) / "memories" / "USER.md"
            assert send.call_args.kwargs["timeout"] > 0
        with mock.patch.object(module, "_get_scoped_secret", None), \
                mock.patch.object(module.urllib.request, "urlopen") as send:
            send.return_value.__enter__.return_value.read.return_value = b"{}"
            fallback = module.AiduMEIProvider()
            fallback.initialize("fallback-session", hermes_home=home)
            fallback._add_memory("fallback fixture")
            assert send.call_args.args[0].get_header("Authorization") == "Bearer process-fixture"


def test_missing_key_degrades_without_crashing_or_sending_request(caplog):
    module = load_plugin()
    provider = module.AiduMEIProvider()
    with mock.patch.object(module, "_get_scoped_secret", None), mock.patch.dict(
        os.environ, {}, clear=True
    ), mock.patch.object(module.urllib.request, "urlopen") as send:
        provider.initialize("missing-key-session", hermes_home="/tmp/hermes-test")
        assert provider.is_available() is False
        assert "AIDUMEI_API_KEY is missing" in caplog.text
        assert json.loads(provider.handle_tool_call("aidumei_search", {"query": "test"}))[
            "error"
        ] == "RuntimeError"
        assert provider.prefetch("test query") == ""
        send.assert_not_called()


def test_plugin_source_has_no_secret_file_reads():
    assert_hermes_secret_contract(PLUGIN_PATH)


def assert_hermes_secret_contract(path):
    source = Path(path).read_text(encoding="utf-8")
    tree = ast.parse(source)
    calls = []
    forbidden_markers = (".env", "key_file", "agent.key", "dudu-hermes.key")
    for node in ast.walk(tree):
        value = None
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            value = node.value
        elif isinstance(node, ast.Name):
            value = node.id
        if value and any(marker in value.lower() for marker in forbidden_markers):
            calls.append(value)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        target = ast.unparse(node.func)
        is_file_read = target == "open" or (
            isinstance(node.func, ast.Attribute)
            and node.func.attr in {"open", "read_text", "read_bytes"}
        )
        if not is_file_read:
            continue
        expression = ast.unparse(node)
        if any(marker in expression.lower() for marker in forbidden_markers):
            calls.append(expression)
    assert not calls, "对齐 Hermes 插件目录规则 11：插件源码不得读取 .env 或钥匙文件"
    assert "agent.secret_scope" in source and "get_secret" in source, (
        "对齐 Hermes 插件目录规则 11：必须通过宿主 secret_scope 获取 AIDUMEI_API_KEY"
    )
