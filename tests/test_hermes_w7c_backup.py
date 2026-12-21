"""Pre-compaction backups for Hermes builtin memories."""

import importlib.util
import sys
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
        spec = importlib.util.spec_from_file_location("hermes_w7c_under_test", PLUGIN_PATH)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module


def prepare(tmp_path, module):
    provider = module.AiduMEIProvider()
    provider._user = "test-user"
    provider._bank = "test-bank"
    path = tmp_path / "MEMORY.md"
    source = "fact alpha\n§\nfact beta\n§\nfact gamma"
    path.write_text(source, encoding="utf-8")
    return provider, path, source.split("\n§\n"), source


def test_backup_matches_original_before_compaction(tmp_path):
    module = load_plugin()
    provider, path, entries, original = prepare(tmp_path, module)
    with mock.patch.object(provider, "_add_memory", return_value={"write_outcome": "stored"}), \
         mock.patch.object(module.time, "strftime", return_value="20261222-120000"):
        provider._spill_and_compact(path, "memory", entries, 1000)

    backup = tmp_path / "backups" / "MEMORY.md.bak-20261222-120000"
    assert backup.read_text(encoding="utf-8") == original
    assert path.read_text(encoding="utf-8") != original
    assert (tmp_path / "backups").stat().st_mode & 0o777 == 0o700


def test_retains_seven_newest_backups(tmp_path):
    module = load_plugin()
    provider, path, entries, _ = prepare(tmp_path, module)
    stamps = [f"20261222-1200{minute:02d}" for minute in range(9)]
    def controlled_strftime(fmt):
        if fmt == "%Y%m%d-%H%M%S":
            return stamps.pop(0)
        return "2026-12-22T12:00:00+0800"

    with mock.patch.object(provider, "_add_memory", return_value={"write_outcome": "stored"}), \
         mock.patch.object(module.time, "strftime", side_effect=controlled_strftime):
        for _ in range(9):
            provider._spill_and_compact(path, "memory", entries, 1000)

    backups = sorted(p.name for p in (tmp_path / "backups").iterdir())
    assert len(backups) == 7
    assert backups[0] == "MEMORY.md.bak-20261222-120002"
    assert backups[-1] == "MEMORY.md.bak-20261222-120008"


def test_backup_io_failure_aborts_compaction(tmp_path):
    module = load_plugin()
    provider, path, entries, original = prepare(tmp_path, module)
    with mock.patch.object(provider, "_add_memory", return_value={"write_outcome": "stored"}), \
         mock.patch.object(module.shutil, "copyfile", side_effect=OSError("backup denied")):
        try:
            provider._spill_and_compact(path, "memory", entries, 1000)
        except OSError as exc:
            assert str(exc) == "backup denied"
        else:
            raise AssertionError("backup failure must abort compaction")

    assert path.read_text(encoding="utf-8") == original
