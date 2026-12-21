"""Upgrade gate for the installed Hermes MemoryProvider contract."""

from __future__ import annotations

import importlib
import importlib.util
import inspect
import os
import sys
import types
from pathlib import Path
from typing import Any

import pytest


PLUGIN_PATH = Path(__file__).resolve().parents[1] / "integrations" / "hermes" / "__init__.py"
DEFAULT_HERMES_APP_DIR = Path("/home/jack/hermes-home/app")

# Hermes 1.0.8 public MemoryProvider API. Keep this explicit so an upgrade shows
# precisely which methods or parameters need review before changing the baseline.
HOST_API_108 = {
    "name": ("self",),
    "is_available": ("self",),
    "initialize": ("self", "session_id", "**kwargs"),
    "bind_store": ("self", "store"),
    "unavailable_reason": ("self",),
    "system_prompt_block": ("self",),
    "prefetch": ("self", "query", "*", "session_id"),
    "queue_prefetch": ("self", "query", "*", "session_id"),
    "recall_status": ("self",),
    "sync_turn": ("self", "user_content", "assistant_content", "*", "session_id", "messages", "turn_author"),
    "get_tool_schemas": ("self",),
    "handle_tool_call": ("self", "tool_name", "args", "**kwargs"),
    "shutdown": ("self",),
    "on_turn_start": ("self", "turn_number", "message", "**kwargs"),
    "identity_signature": ("self",),
    "on_session_end": ("self", "messages"),
    "on_session_switch": ("self", "new_session_id", "*", "parent_session_id", "reset", "rewound", "**kwargs"),
    "on_pre_compress": ("self", "messages"),
    "on_delegation": ("self", "task", "result", "*", "child_session_id", "**kwargs"),
    "get_config_schema": ("self",),
    "save_config": ("self", "values", "hermes_home"),
    "on_memory_write": ("self", "action", "target", "content", "metadata"),
    "backup_paths": ("self",),
    "on_profile_created": ("self", "profile_name", "hermes_home"),
    "on_profile_renamed": ("self", "old_name", "new_name", "hermes_home"),
    "read_config_fields": ("self", "hermes_home"),
    "write_config_fields": ("self", "values", "hermes_home"),
}
SCOPE_VERSION_BASELINE = "scope_version"


def _shape(callable_obj: Any) -> tuple[str, ...]:
    result = []
    keyword_only_started = False
    for parameter in inspect.signature(callable_obj).parameters.values():
        if parameter.kind is inspect.Parameter.VAR_KEYWORD:
            result.append("**" + parameter.name)
        elif parameter.kind is inspect.Parameter.VAR_POSITIONAL:
            result.append("*" + parameter.name)
        elif parameter.kind is inspect.Parameter.KEYWORD_ONLY:
            if not keyword_only_started:
                result.append("*")
                keyword_only_started = True
            result.append(parameter.name)
        else:
            result.append(parameter.name)
    return tuple(result)


def _load_host_provider():
    app_dir = Path(os.environ.get("HERMES_APP_DIR", str(DEFAULT_HERMES_APP_DIR)))
    provider_path = app_dir / "agent" / "memory_provider.py"
    if not provider_path.is_file():
        pytest.skip(f"Hermes 安装目录不存在: {provider_path}")

    # Do not let importing the installed, read-only tree create __pycache__ files.
    old_dont_write_bytecode = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    app = str(app_dir.resolve())
    old_agent = sys.modules.get("agent")
    old_provider = sys.modules.get("agent.memory_provider")
    sys.modules.pop("agent.memory_provider", None)
    sys.modules.pop("agent", None)
    sys.path.insert(0, app)
    try:
        return importlib.import_module("agent.memory_provider")
    except Exception as exc:
        pytest.skip(f"Hermes memory_provider 导入失败（环境缺依赖）: {exc}")
    finally:
        sys.path.remove(app)
        sys.modules.pop("agent.memory_provider", None)
        sys.modules.pop("agent", None)
        if old_agent is not None:
            sys.modules["agent"] = old_agent
        if old_provider is not None:
            sys.modules["agent.memory_provider"] = old_provider
        sys.dont_write_bytecode = old_dont_write_bytecode


def _load_plugin(host_module):
    # Load against the real host base class so non-overridden hooks are inherited
    # with their actual runtime implementations and signatures.
    agent_module = types.ModuleType("agent")
    agent_module.__path__ = []
    prior_agent = sys.modules.get("agent")
    prior_provider = sys.modules.get("agent.memory_provider")
    sys.modules["agent"] = agent_module
    sys.modules["agent.memory_provider"] = host_module
    try:
        spec = importlib.util.spec_from_file_location("hermes_aidumei_w7f", PLUGIN_PATH)
        module = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(module)
        return module
    finally:
        if prior_provider is None:
            sys.modules.pop("agent.memory_provider", None)
        else:
            sys.modules["agent.memory_provider"] = prior_provider
        if prior_agent is None:
            sys.modules.pop("agent", None)
        else:
            sys.modules["agent"] = prior_agent


def test_installed_host_matches_108_api_snapshot():
    host = _load_host_provider()
    actual = {
        name: _shape(value.fget if isinstance(value, property) else value)
        for name, value in vars(host.MemoryProvider).items()
        if not name.startswith("_") and (callable(value) or isinstance(value, property))
    }
    added = {name: shape for name, shape in actual.items() if name not in HOST_API_108}
    removed = sorted(set(HOST_API_108) - set(actual))
    changed = {
        name: {"expected": HOST_API_108[name], "actual": actual[name]}
        for name in HOST_API_108.keys() & actual.keys()
        if HOST_API_108[name] != actual[name]
    }
    assert not (added or removed or changed), (
        "Hermes MemoryProvider 相对 1.0.8 快照发生变化；请人工审阅并决定适配/更新基线。"
        f" 新增方法/参数: {added}; 缺失方法: {removed}; 变更签名: {changed}"
    )
    assert "bind_store" in actual, "Hermes 1.0.8 基线要求 MemoryProvider.bind_store(store)"
    assert SCOPE_VERSION_BASELINE in inspect.getdoc(host.MemoryProvider.on_memory_write)


def test_plugin_overrides_accept_installed_host_calls():
    host = _load_host_provider()
    plugin = _load_plugin(host)
    host_type = host.MemoryProvider
    plugin_type = plugin.AiduMEIProvider

    overridden = {
        name: value for name, value in vars(plugin_type).items()
        if not name.startswith("_") and (callable(value) or isinstance(value, property))
    }
    for method_name, plugin_method in overridden.items():
        if method_name not in HOST_API_108:
            continue
        host_method = getattr(host_type, method_name)
        if isinstance(plugin_method, property):
            plugin_method = plugin_method.fget
            host_method = host_method.fget
        host_sig = inspect.signature(host_method)
        plugin_sig = inspect.signature(plugin_method)
        host_params = [
            param for param in host_sig.parameters.values()
            if param.name != "self" and param.kind not in (param.VAR_POSITIONAL, param.VAR_KEYWORD)
        ]
        plugin_names = set(plugin_sig.parameters)
        accepts_extra_keywords = any(
            param.kind is param.VAR_KEYWORD for param in plugin_sig.parameters.values()
        )
        missing = [param.name for param in host_params if param.name not in plugin_names]
        assert accepts_extra_keywords or not missing, (
            f"宿主 {method_name} 新增/改名参数 {missing}，插件无法接收；需要过 W7a。"
        )

    assert _shape(getattr(host_type, "bind_store")) == HOST_API_108["bind_store"]
    assert SCOPE_VERSION_BASELINE in inspect.getsource(plugin_type.on_memory_write)
    assert "**kwargs" in _shape(plugin_type.on_memory_write), (
        "宿主未来新增 on_memory_write 关键字参数时插件必须容忍；需要过 W7a。"
    )
