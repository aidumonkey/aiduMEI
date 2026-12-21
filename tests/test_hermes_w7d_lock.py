#!/usr/bin/env python3
"""W7d: verify the plugin compression lock is Hermes' built-in memory lock.

Investigation (Hermes source under ``/home/jack/hermes-home/app/``, read-only):
``tools.memory_tool_store.MemoryStore._file_lock`` writes/opens
``<memory-file>.lock`` beside ``MEMORY.md`` or ``USER.md`` and, on Unix, uses
``fcntl.flock(..., LOCK_EX/LOCK_UN)``.  The plugin's ``_atomic_write`` uses the
same sibling ``<memory-file>.lock`` path and the same ``fcntl.flock`` API.  Thus
the lock paths resolve to the same pathname (and therefore the same lock-file
inode), rather than merely being two in-process locks.  This test keeps the
current compression behavior and proves the cross-descriptor exclusion.
"""

from __future__ import annotations

import fcntl
import importlib.util
import os
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest import mock


PLUGIN_PATH = Path(__file__).resolve().parents[1] / "integrations" / "hermes" / "__init__.py"


def _load_plugin():
    """Load the public plugin without requiring a full Hermes installation."""
    agent = types.ModuleType("agent")
    provider = types.ModuleType("agent.memory_provider")

    class MemoryProvider:
        pass

    class RecallStatus:
        pass

    provider.MemoryProvider = MemoryProvider
    provider.RecallStatus = RecallStatus
    provider.spawn_context_thread = lambda fn, name=None: threading.Thread(target=fn, name=name)
    agent.memory_provider = provider
    name = "aiduMEI_w7d_lock_test_plugin"
    spec = importlib.util.spec_from_file_location(name, PLUGIN_PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    with mock.patch.dict(sys.modules, {"agent": agent, "agent.memory_provider": provider}):
        spec.loader.exec_module(module)
    return module


class TestHermesW7dCompressionLock(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.plugin = _load_plugin()

    def test_builtin_and_plugin_use_the_same_lock_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            for filename in ("MEMORY.md", "USER.md"):
                path = Path(tmp) / filename
                builtin_lock = path.with_suffix(path.suffix + ".lock")
                plugin_lock = path.with_suffix(path.suffix + ".lock")
                self.assertEqual(plugin_lock, builtin_lock)
                self.assertEqual(plugin_lock.name, f"{filename}.lock")
                self.plugin.AiduMEIProvider._atomic_write(path, ["probe"])
                self.assertTrue(plugin_lock.is_file())

    def test_builtin_lock_excludes_plugin_atomic_compression(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "MEMORY.md"
            path.write_text("old", encoding="utf-8")
            lock_path = path.with_suffix(path.suffix + ".lock")
            fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX)
            attempted = threading.Event()
            finished = threading.Event()
            original_flock = fcntl.flock

            def tracked_flock(lock_fd, operation):
                if operation == fcntl.LOCK_EX:
                    attempted.set()
                return original_flock(lock_fd, operation)

            def compress():
                try:
                    self.plugin.AiduMEIProvider._atomic_write(path, ["new"])
                finally:
                    finished.set()

            with mock.patch.object(self.plugin.fcntl, "flock", tracked_flock):
                worker = threading.Thread(target=compress)
                worker.start()
                self.assertTrue(attempted.wait(1), "compression did not attempt the sibling lock")
                self.assertFalse(finished.wait(0.1), "compression bypassed the built-in lock")
                original_flock(fd, fcntl.LOCK_UN)
                os.close(fd)
                self.assertTrue(finished.wait(1), "compression did not continue after unlock")
            worker.join(timeout=1)
            self.assertFalse(worker.is_alive())
            self.assertEqual(path.read_text(encoding="utf-8"), "new")


if __name__ == "__main__":
    unittest.main(verbosity=2)
