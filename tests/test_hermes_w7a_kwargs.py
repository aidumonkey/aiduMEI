"""W7a · 插件 on_memory_write 兼容加固（2026-12-21）。

契约：
- 旧签名（action/target/content/metadata）行为不变；
- Hermes 1.0.8 的 metadata.scope_version 透传进写入 metadata；
- 未知关键字参数（宿主未来加参）不抛错，只记 debug；
- 停机检查：宿主 1.0.8 安装目录的真实 MemoryProvider.on_memory_write 签名
  必须能被插件实现吃下（参数覆盖检查）。
"""

import importlib.util
import json
import inspect
import sys
import types
from pathlib import Path
from unittest import mock

import pytest

PLUGIN_PATH = Path(__file__).resolve().parents[1] / "integrations" / "hermes" / "__init__.py"
HERMES_APP_DIR = Path("/home/jack/hermes-home/app")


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
        spec = importlib.util.spec_from_file_location("hermes_aidumei_w7a", PLUGIN_PATH)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module


def _enqueue_capture(provider):
    captured = []
    provider._pending = captured
    return captured


def test_old_signature_unchanged():
    module = load_plugin()
    provider = module.AiduMEIProvider()
    captured = []
    with mock.patch.object(provider, "_enqueue", side_effect=lambda text, kind, meta: captured.append((text, kind, meta))), \
         mock.patch.object(provider, "_spawn"), \
         mock.patch.object(provider, "_check_watermark"):
        provider.on_memory_write("add", "memory", "第一条", {"previous_content": "旧文"})
    assert len(captured) == 1
    text, kind, meta = captured[0]
    assert kind == "memory_write"
    assert "内置记忆 memory add" in json.loads(text)[0]["content"]
    assert meta["action"] == "add" and meta["previous_content"] == "旧文"
    assert "scope_version" not in meta


def test_scope_version_from_hermes_108_is_forwarded():
    module = load_plugin()
    provider = module.AiduMEIProvider()
    captured = []
    with mock.patch.object(provider, "_enqueue", side_effect=lambda text, kind, meta: captured.append((text, kind, meta))), \
         mock.patch.object(provider, "_spawn"), \
         mock.patch.object(provider, "_check_watermark"):
        provider.on_memory_write("replace", "user", "新全文",
                                 {"previous_content": "旧全文", "scope_version": 7})
    meta = captured[0][2]
    assert meta["scope_version"] == "7"
    assert meta["action"] == "replace"


def test_unknown_kwargs_are_tolerated():
    module = load_plugin()
    provider = module.AiduMEIProvider()
    captured = []
    with mock.patch.object(provider, "_enqueue", side_effect=lambda text, kind, meta: captured.append((text, kind, meta))), \
         mock.patch.object(provider, "_spawn"), \
         mock.patch.object(provider, "_check_watermark"):
        provider.on_memory_write("add", "memory", "内容",
                                 {"scope_version": 3}, future_flag=1, another="x")
    assert len(captured) == 1  # 不抛错、照常入队
    assert captured[0][2]["scope_version"] == "3"


def test_scope_version_none_is_not_forwarded():
    module = load_plugin()
    provider = module.AiduMEIProvider()
    captured = []
    with mock.patch.object(provider, "_enqueue", side_effect=lambda text, kind, meta: captured.append((text, kind, meta))), \
         mock.patch.object(provider, "_spawn"), \
         mock.patch.object(provider, "_check_watermark"):
        provider.on_memory_write("add", "memory", "内容", {"scope_version": None})
    assert "scope_version" not in captured[0][2]


def _load_installed_host_provider():
    """只读 import 安装目录的真实 memory_provider（不启动网关、不写宿主目录）。
    宿主不可用（干净 CI 机）→ skip。
    宿主模块依赖 app 目录内其它模块（hermes_scope 等），所以把安装目录
    加进 sys.path 再 import，而不是手工拼 module。"""
    app = Path(HERMES_APP_DIR)
    marker = app / "agent" / "memory_provider.py"
    if not marker.is_file():
        pytest.skip(f"Hermes 安装目录不可用: {marker}")
    app_str = str(app)
    added = app_str not in sys.path
    if added:
        sys.path.insert(0, app_str)
    try:
        try:
            # 与宿主同款 import 方式（import_module），依赖解析交给宿主目录自身
            mod = importlib.import_module("agent.memory_provider")
        except Exception as exc:  # 宿主依赖不全时 skip，不算红
            pytest.skip(f"宿主 memory_provider 导入失败（环境缺依赖）: {exc}")
        return mod
    finally:
        if added:
            sys.path.remove(app_str)
            sys.modules.pop("agent.memory_provider", None)
            sys.modules.pop("agent", None)


def test_plugin_signature_covers_installed_host_108():
    """1.0.8 门禁：宿主 on_memory_write 可能传的全部参数，插件签名必须吃得下。"""
    host_mod = _load_installed_host_provider()
    host_sig = inspect.signature(host_mod.MemoryProvider.on_memory_write)
    plugin = load_plugin()
    plugin_sig = inspect.signature(plugin.AiduMEIProvider.on_memory_write)
    host_params = [p for p in host_sig.parameters.values()
                   if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY)]
    plugin_names = {n for n, p in plugin_sig.parameters.items()
                    if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY)}
    has_var_kw = any(p.kind is p.VAR_KEYWORD for p in plugin_sig.parameters.values())
    missing = [p.name for p in host_params if p.name not in plugin_names]
    assert has_var_kw or not missing, (
        f"宿主新增参数 {missing} 无法被插件签名吃下——需要过 W7a（加 **kwargs）"
    )
    # 1.0.8 已知接口快照：这些参数必须显式或经 **kwargs 兼容
    for known in ("action", "target", "content", "metadata"):
        assert known in plugin_names
