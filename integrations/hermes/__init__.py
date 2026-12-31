"""aiduMEI memory provider for Hermes Agent.

把 Hermes 的长期记忆接到 aiduMEI 服务：
  · prefetch          → aiduMEI /search 召回注入
  · sync_turn         → aiduMEI /add 落轮写入（后台线程）
  · on_memory_write   → 镜像内置 MEMORY.md/USER.md 写入
  · 水位线            → 内置记忆到 80%（可配）时：先全文搬进 aiduMEI，验证成功后再压缩整理
  · 工具              → aidumei_search / aidumei_remember / aidumei_distill

设计原则：先搬后压、搬失败不压、永不丢原文（压缩前 aiduMEI 必须已确认收下）。
"""

from __future__ import annotations

import json
import logging
import os
import pathlib
import re
import shutil
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any, Optional

from agent.memory_provider import MemoryProvider, RecallStatus, spawn_context_thread

try:
    from agent.secret_scope import get_secret as _get_scoped_secret
except (ImportError, AttributeError):  # Local development outside Hermes.
    _get_scoped_secret = None

try:  # POSIX cross-process queue lock; keep plugin importable on Windows.
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX platform
    fcntl = None

logger = logging.getLogger("hermes.memory.aidumei")

ENTRY_DELIMITER = "\n§\n"
DEFAULT_BASE_URL = "http://127.0.0.1:8767"
DEFAULT_USER = "default"
DEFAULT_BANK = "default"
DEFAULT_SPILL_RATIO = 0.8
POINTER_PREFIX = "[记忆指针]"


def _resolve_api_key() -> str:
    if _get_scoped_secret is not None:
        try:
            return str(_get_scoped_secret("AIDUMEI_API_KEY") or "").strip()
        except Exception as exc:  # noqa: BLE001
            logger.warning("aiduMEI API key is unavailable in the active Hermes secret scope: %s", exc)
            return ""
    return os.environ.get("AIDUMEI_API_KEY", "").strip()


class AiduMEIProvider(MemoryProvider):
    def __init__(self) -> None:
        self._base_url = DEFAULT_BASE_URL
        self._key = ""
        self._user = DEFAULT_USER
        self._bank = DEFAULT_BANK
        self._session_id = ""
        self._hermes_home = ""
        self._spill_ratio = DEFAULT_SPILL_RATIO
        self._memory_limit = 2200
        self._user_limit = 1375
        self._last_recall_by_session: dict[str, Optional[RecallStatus]] = {}
        self._active_recall_session = ""
        self._pending: list[dict] = []
        self._volatile_ids: set[str] = set()
        self._pending_lock = threading.Lock()
        self._drain_lock = threading.Lock()
        self._queue_path = pathlib.Path.home() / ".aidumei-hermes" / "write-queue.jsonl"
        self._drain_file_lock = self._queue_path.with_suffix(".drain.lock")
        self._workers: list[threading.Thread] = []
        self._prefetch_cache: dict[tuple[str, str], tuple[str, int, float, int]] = {}
        self._cache_lock = threading.Lock()

    # ---------- identity ----------

    @property
    def name(self) -> str:
        return "aidumei"

    def is_available(self) -> bool:
        return bool(_resolve_api_key())

    def identity_signature(self) -> dict[str, Any]:
        return {"provider": "aidumei", "base_url": self._base_url,
                "user": self._user, "bank": self._bank}

    # ---------- lifecycle ----------

    def initialize(self, session_id: str, **kwargs) -> None:
        self._session_id = session_id or ""
        self._active_recall_session = self._session_id
        self._hermes_home = str(kwargs.get("hermes_home") or "")
        cfg = self._load_cfg()
        self._base_url = str(cfg.get("base_url") or os.environ.get("AIDUMEI_BASE_URL") or DEFAULT_BASE_URL).rstrip("/")
        self._key = _resolve_api_key()
        if not self._key:
            logger.warning("AIDUMEI_API_KEY is missing; Hermes memory tools will return errors")
        self._user = str(cfg.get("user_id") or DEFAULT_USER)
        self._bank = str(cfg.get("bank_id") or DEFAULT_BANK)
        self._queue_path = pathlib.Path.home() / ".aidumei-hermes" / "write-queue.jsonl"
        self._drain_file_lock = self._queue_path.with_suffix(".drain.lock")
        try:
            self._spill_ratio = float(cfg.get("spill_ratio") or DEFAULT_SPILL_RATIO)
        except (TypeError, ValueError):
            self._spill_ratio = DEFAULT_SPILL_RATIO
        if self._hermes_home:
            mem = self._load_hermes_memory_cfg()
            try:
                self._memory_limit = int(mem.get("memory_char_limit", self._memory_limit))
                self._user_limit = int(mem.get("user_char_limit", self._user_limit))
            except (TypeError, ValueError):
                pass
        self._restore_queue()
        self._drain(time.time() + 90)

    @property
    def _last_recall(self) -> Optional[RecallStatus]:
        return self._last_recall_by_session.get(self._active_recall_session)

    @_last_recall.setter
    def _last_recall(self, value: Optional[RecallStatus]) -> None:
        self._last_recall_by_session[self._active_recall_session] = value

    def on_session_switch(self, new_session_id: str, *, parent_session_id: str = "",
                          reset: bool = False, rewound: bool = False, **kwargs: Any) -> None:
        # Persist only items whose initial queue append failed; durable entries are already on disk.
        if reset:
            try:
                with self._pending_lock:
                    pending = [item for item in self._pending if item["id"] in self._volatile_ids]
                    for item in pending:
                        self._append_queue_item(item)
                        self._volatile_ids.discard(item["id"])
            except OSError as exc:
                logger.warning("aiduMEI write queue persistence failed during session reset: %s", exc)
        previous_session_id = self._active_recall_session
        self._session_id = new_session_id or ""
        self._active_recall_session = self._session_id
        with self._cache_lock:
            self._prefetch_cache.clear()
            self._last_recall_by_session.pop(previous_session_id, None)
            self._last_recall_by_session.pop(self._active_recall_session, None)

    def _load_cfg(self) -> dict:
        if not self._hermes_home:
            return {}
        try:
            import yaml
            p = pathlib.Path(self._hermes_home) / "config.yaml"
            if p.is_file():
                doc = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
                mem = doc.get("memory") or {}
                sub = mem.get("aidumei") or {}
                return sub if isinstance(sub, dict) else {}
        except Exception:
            pass
        return {}

    def _load_hermes_memory_cfg(self) -> dict:
        try:
            import yaml
            p = pathlib.Path(self._hermes_home) / "config.yaml"
            if p.is_file():
                doc = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
                return doc.get("memory") or {}
        except Exception:
            pass
        return {}

    def shutdown(self) -> None:
        deadline = time.time() + 8
        self._drain(deadline)
        for t in list(self._workers):
            t.join(timeout=max(0.0, deadline - time.time()))

    # ---------- HTTP ----------

    def _request(self, method: str, path: str, body: Optional[dict] = None,
                 timeout: float = 30) -> dict:
        if not self._key:
            raise RuntimeError("AIDUMEI_API_KEY is missing from Hermes secret scope and process environment")
        url = self._base_url + path
        data = None
        headers = {"Authorization": f"Bearer {self._key}"}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8") or "{}")

    def _add_memory(self, text: str, metadata: Optional[dict] = None) -> dict:
        body = {
            "messages": [{"role": "user", "content": text}],
            "user_id": self._user,
            "bank_id": self._bank,
            "caller_user_id": self._user,
            "metadata": metadata or {},
        }
        return self._request("POST", "/add", body, timeout=120)

    # ---------- prompt ----------

    def system_prompt_block(self) -> str:
        return (f"长期记忆托管在 aiduMEI（user={self._user}, bank={self._bank}）。"
                "内置 MEMORY.md/USER.md 只放最核心的短条目；"
                "需要历史细节时用 aidumei_search 检索，重要新事实用 aidumei_remember 写入。")

    # ---------- recall ----------

    def prefetch(self, query: str, *, session_id: str = "") -> str:
        if not query or not query.strip():
            return ""
        effective_session_id = session_id or self._session_id or ""
        key = (effective_session_id, query.strip()[:500])
        now = time.time()
        with self._cache_lock:
            cached = self._prefetch_cache.get(key)
            if cached is not None and now - cached[2] < 300:
                # Already holding self._cache_lock (non-reentrant Lock): update directly.
                out, count, _, cross_count = cached
                self._active_recall_session = effective_session_id
                self._last_recall_by_session[effective_session_id] = RecallStatus(provider_label="aiduMEI", count=count)
                sid8 = effective_session_id[:8] or "-"
                logger.info("aiduMEI recall source=auto-inject hits=%d cached=1 session=%s cross_session=%d", count, sid8, cross_count)
                return out
            if cached is not None:
                del self._prefetch_cache[key]
        try:
            res = self._request("POST", "/search", {
                "query": query[:2000], "user_id": self._user, "bank_id": self._bank,
                "limit": 5, "caller_user_id": self._user, "session_id": effective_session_id,
            }, timeout=20)
            hits = res.get("results") or res.get("memories") or []
            lines = []
            for h in hits[:5]:
                text = str(h.get("memory") or h.get("content") or "").strip()
                if not text:
                    continue
                if len(text) > 400:
                    text = text[:400] + "…"
                lines.append("- " + text.replace("\n", " "))
            out = ("aiduMEI 召回：\n" + "\n".join(lines)) if lines else ""
            cross_count = 0
            for hit in hits[:5]:
                metadata = hit.get("metadata")
                hit_session = hit.get("session_id") or (metadata.get("session_id") if isinstance(metadata, dict) else "")
                if hit_session and hit_session != effective_session_id:
                    cross_count += 1
            with self._cache_lock:
                if len(self._prefetch_cache) > 64:
                    self._prefetch_cache.clear()
                self._prefetch_cache[key] = (out, len(lines), time.time(), cross_count)
                self._active_recall_session = effective_session_id
                self._last_recall_by_session[effective_session_id] = RecallStatus(provider_label="aiduMEI", count=len(lines))
            sid8 = effective_session_id[:8] or "-"
            logger.info("aiduMEI recall source=auto-inject hits=%d session=%s cross_session=%d", len(lines), sid8, cross_count)
            return out
        except Exception as exc:  # noqa: BLE001
            logger.debug("aiduMEI prefetch failed: %s", exc)
            with self._cache_lock:
                self._last_recall_by_session[effective_session_id] = None
            return ""

    def recall_status(self) -> Optional[RecallStatus]:
        # The host calls this immediately after prefetch_all; use its current active session.
        return self._last_recall_by_session.get(self._active_recall_session)

    def queue_prefetch(self, query: str, *, session_id: str = "") -> None:
        if not query:
            return
        self._spawn("prefetch", lambda: self.prefetch(query, session_id=session_id))

    # ---------- write ----------

    def sync_turn(self, user_content: str, assistant_content: str, *,
                  session_id: str = "", messages=None, turn_author=None) -> None:
        if not user_content and not assistant_content:
            return
        payload = [
            {"role": "user", "content": str(user_content or "")[:8000]},
            {"role": "assistant", "content": str(assistant_content or "")[:8000]},
        ]
        meta = {"source": "hermes", "session_id": session_id or self._session_id}
        self._enqueue(json.dumps(payload, ensure_ascii=False), "turn", meta)
        self._spawn("sync_turn", self._drain_worker)

    def on_session_end(self, messages) -> None:
        self._spawn("session_end", self._drain_worker)

    def _enqueue(self, text: str, kind: str, meta: dict) -> None:
        item = {"id": uuid.uuid4().hex, "payload": json.loads(text), "kind": kind,
                "meta": meta, "enqueued_at": time.time()}
        with self._pending_lock:
            self._pending.append(item)
        try:
            self._append_queue_item(item)
        except OSError as exc:
            with self._pending_lock:
                self._volatile_ids.add(item["id"])
            logger.warning("aiduMEI write queue persistence failed; keeping in memory: %s", exc)

    def _append_queue_item(self, item: dict) -> None:
        self._queue_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            self._queue_path.parent.chmod(0o700)
        except OSError:
            pass
        with self._queue_path.open("a+", encoding="utf-8") as queue:
            fcntl.flock(queue.fileno(), fcntl.LOCK_EX)
            queue.write(json.dumps(item, ensure_ascii=False) + "\n")
            queue.flush()
            os.fsync(queue.fileno())
            fcntl.flock(queue.fileno(), fcntl.LOCK_UN)

    def _restore_queue(self) -> None:
        if not self._queue_path.exists():
            return
        try:
            with self._queue_path.open("a+", encoding="utf-8") as queue:
                fcntl.flock(queue.fileno(), fcntl.LOCK_EX)
                queue.seek(0)
                restored = []
                for line_no, line in enumerate(queue, 1):
                    try:
                        item = json.loads(line)
                        if not isinstance(item, dict) or not all(k in item for k in
                                                                  ("id", "payload", "kind", "meta", "enqueued_at")):
                            raise ValueError("missing fields")
                        restored.append(item)
                    except (json.JSONDecodeError, ValueError, TypeError) as exc:
                        logger.warning("aiduMEI write queue line %d is corrupt; skipping: %s", line_no, exc)
                queue.seek(0)
                queue.truncate()
                for item in restored:
                    queue.write(json.dumps(item, ensure_ascii=False) + "\n")
                queue.flush()
                os.fsync(queue.fileno())
                fcntl.flock(queue.fileno(), fcntl.LOCK_UN)
            with self._pending_lock:
                self._pending.extend(restored)
                self._volatile_ids.difference_update(item["id"] for item in restored)
        except OSError as exc:
            logger.warning("aiduMEI write queue could not be loaded: %s", exc)

    def _remove_queue_item(self, item_id: str) -> None:
        try:
            with self._queue_path.open("a+", encoding="utf-8") as queue:
                fcntl.flock(queue.fileno(), fcntl.LOCK_EX)
                queue.seek(0)
                keep = []
                for line in queue:
                    try:
                        if json.loads(line).get("id") != item_id:
                            keep.append(line)
                    except (json.JSONDecodeError, AttributeError):
                        logger.warning("aiduMEI write queue contains corrupt line during cleanup; skipping")
                queue.seek(0)
                queue.truncate()
                queue.writelines(keep)
                queue.flush()
                os.fsync(queue.fileno())
                fcntl.flock(queue.fileno(), fcntl.LOCK_UN)
        except OSError as exc:
            logger.warning("aiduMEI write queue cleanup failed: %s", exc)

    def _drain(self, deadline: float) -> None:
        if not self._drain_lock.acquire(blocking=False):
            return
        try:
            self._drain_file_lock.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with self._drain_file_lock.open("a", encoding="utf-8") as process_lock:
                fcntl.flock(process_lock.fileno(), fcntl.LOCK_EX)
                self._refresh_pending_from_disk()
                self._drain_locked(deadline)
                fcntl.flock(process_lock.fileno(), fcntl.LOCK_UN)
        except OSError as exc:
            logger.warning("aiduMEI write queue drain lock failed: %s", exc)
        finally:
            self._drain_lock.release()

    def _refresh_pending_from_disk(self) -> None:
        persisted = []
        if self._queue_path.exists():
            try:
                with self._queue_path.open("a+", encoding="utf-8") as queue:
                    fcntl.flock(queue.fileno(), fcntl.LOCK_EX)
                    queue.seek(0)
                    for line_no, line in enumerate(queue, 1):
                        try:
                            item = json.loads(line)
                            if not isinstance(item, dict) or not all(k in item for k in
                                                                      ("id", "payload", "kind", "meta", "enqueued_at")):
                                raise ValueError("missing fields")
                            persisted.append(item)
                        except (json.JSONDecodeError, ValueError, TypeError) as exc:
                            logger.warning("aiduMEI write queue line %d is corrupt; skipping: %s", line_no, exc)
                    fcntl.flock(queue.fileno(), fcntl.LOCK_UN)
            except OSError as exc:
                logger.warning("aiduMEI write queue refresh failed: %s", exc)
                return
        with self._pending_lock:
            volatile = [item for item in self._pending if item["id"] in self._volatile_ids]
            self._pending[:] = persisted + volatile

    def _drain_locked(self, deadline: float) -> None:
        while time.time() < deadline:
            with self._pending_lock:
                if not self._pending:
                    return
                item = self._pending[0]
            if not self._send_item(item):
                return
            self._remove_queue_item(item["id"])
            with self._pending_lock:
                if self._pending and self._pending[0] is item:
                    self._pending.pop(0)
                self._volatile_ids.discard(item["id"])

    def _send_item(self, item) -> bool:
        body = {"messages": item["payload"], "user_id": self._user, "bank_id": self._bank,
                "caller_user_id": self._user, "metadata": {**item["meta"], "kind": item["kind"]}}
        for attempt in range(2):
            try:
                self._request("POST", "/add", body, timeout=120)
                return True
            except urllib.error.HTTPError as exc:
                logger.warning("aiduMEI write rejected with HTTP %s; retaining queue item", exc.code)
                return False
            except Exception as exc:  # noqa: BLE001
                # A timeout may follow a committed write; one retry is the bounded
                # ambiguity allowance and relies on the server's idempotency/dedup.
                if attempt == 0:
                    logger.warning("aiduMEI write result unknown; retrying once: %s", exc)
                else:
                    logger.debug("aiduMEI write failed (retained for next drain): %s", exc)
        return False

    def _drain_worker(self) -> None:
        self._drain(time.time() + 90)

    def _spawn(self, label: str, fn) -> None:
        try:
            t = spawn_context_thread(fn, name=f"aidumei-{label}")
            t.start()
            self._workers = [w for w in self._workers if w.is_alive()] + [t]
        except Exception as exc:  # noqa: BLE001
            logger.debug("aiduMEI spawn failed: %s", exc)

    # ---------- builtin memory watermark ----------

    def on_memory_write(self, action: str, target: str, content: str,
                        metadata: Optional[dict[str, Any]] = None, **kwargs: Any) -> None:
        # W7a（2026-12-21）：Hermes 1.0.8 起接口还会继续加参（如 future 扩展），
        # 插件必须吃下未知关键字参数而不是抛错——抛错会让宿主的记忆写入回调断链。
        unknown = sorted(kwargs)
        if unknown:
            logger.debug("on_memory_write 忽略未识别参数: %s", ", ".join(unknown))
        meta = {"source": "hermes-memory-write", "target": target, "action": action}
        if metadata:
            for k in ("previous_content",):
                if metadata.get(k):
                    meta[k] = str(metadata[k])[:2000]
            # 1.0.8 新增：metadata["scope_version"] 是目标文件提交后的内容版本号
            # （见宿主 CommittedScopeVersions）。透传给 aiduMEI 便于后续按版本去重；
            # 老调用方不带该字段，保持原行为。
            if metadata.get("scope_version") is not None:
                meta["scope_version"] = str(metadata["scope_version"])
        self._enqueue(json.dumps([
            {"role": "user", "content": f"[内置记忆 {target} {action}] {content}"[:8000]},
        ], ensure_ascii=False), "memory_write", meta)
        self._spawn("memory_write", self._drain_worker)
        self._check_watermark(target)

    def _memory_path(self, target: str) -> pathlib.Path:
        return pathlib.Path(self._hermes_home) / "memories" / ("USER.md" if target == "user" else "MEMORY.md")

    def _check_watermark(self, target: str) -> None:
        if not self._hermes_home:
            return
        path = self._memory_path(target)
        limit = self._user_limit if target == "user" else self._memory_limit
        try:
            entries = self._read_entries(path)
        except OSError:
            return
        total = len(ENTRY_DELIMITER.join(entries))
        if limit <= 0 or total < limit * self._spill_ratio:
            return
        self._spawn(f"watermark-{target}", lambda: self._spill_and_compact(path, target, entries, limit))

    @staticmethod
    def _read_entries(path: pathlib.Path) -> list[str]:
        try:
            raw = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return []
        return [e for e in raw.split(ENTRY_DELIMITER) if e.strip()]

    def _spill_and_compact(self, path: pathlib.Path, target: str,
                           entries: list[str], limit: int) -> None:
        # 1) Require a durable receipt for every source entry before compacting.
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        unconfirmed = []
        for entry in entries:
            try:
                receipt = self._add_memory(
                    f"[Hermes 内置记忆水位线搬运 · {target} · {stamp}] {entry}"[:8000],
                    {"source": "hermes-memory-spill", "target": target, "reason": "watermark"})
                if not isinstance(receipt, dict) or receipt.get("write_outcome") != "stored":
                    unconfirmed.append(entry[:120].replace("\n", " "))
            except Exception as exc:  # noqa: BLE001
                unconfirmed.append(entry[:120].replace("\n", " "))
                logger.debug("aiduMEI spill write failed: %s", exc)
        if unconfirmed:
            logger.warning("aiduMEI spill receipts incomplete (%d/%d confirmed); keeping builtin memory untouched; unconfirmed=%s",
                           len(entries) - len(unconfirmed), len(entries), unconfirmed)
            return
        # 3) compact: keep the most recent entries + exactly one pointer entry
        old_pointer = [e for e in entries if e.startswith(POINTER_PREFIX)]
        body = [e for e in entries if not e.startswith(POINTER_PREFIX)]
        keep = 6
        while keep > 1:
            kept = body[-keep:]
            pointer = (f"{POINTER_PREFIX} 更早 {len(body) - keep} 条已存入 aiduMEI（user={self._user}, bank={self._bank}），"
                       f"需要时用 aidumei_search 找回。")
            candidate = kept + [pointer]
            if len(ENTRY_DELIMITER.join(candidate)) < limit * (self._spill_ratio - 0.1):
                self._backup_before_compact(path)
                self._atomic_write(path, candidate)
                logger.info("builtin %s compacted %d -> %d entries (aiduMEI holds the originals)",
                            path.name, len(entries), len(candidate))
                return
            keep //= 2
        logger.warning("could not compact %s under watermark; leaving it as-is", path.name)

    @staticmethod
    def _backup_before_compact(path: pathlib.Path) -> pathlib.Path:
        backup_dir = path.parent / "backups"
        backup_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(backup_dir, 0o700)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        backup = backup_dir / f"{path.name}.bak-{stamp}"
        shutil.copyfile(path, backup)

        pattern = re.compile(rf"^{re.escape(path.name)}\.bak-(\d{{8}}-\d{{6}})$")
        backups = []
        for candidate in backup_dir.iterdir():
            match = pattern.fullmatch(candidate.name)
            if match and candidate.is_file():
                backups.append((match.group(1), candidate))
        backups.sort(key=lambda item: item[0])
        for _, old_backup in backups[:-7]:
            old_backup.unlink()
        return backup

    @staticmethod
    def _atomic_write(path: pathlib.Path, entries: list[str]) -> None:
        lock_path = path.with_suffix(path.suffix + ".lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd_lock = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd_lock, fcntl.LOCK_EX)
            fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".mem_", suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(ENTRY_DELIMITER.join(entries))
                os.replace(tmp, path)
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)
        finally:
            fcntl.flock(fd_lock, fcntl.LOCK_UN)
            os.close(fd_lock)

    # ---------- tools ----------

    def get_tool_schemas(self) -> list[dict[str, Any]]:
        return [
            {"name": "aidumei_search",
             "description": f"在 aiduMEI 长期记忆里语义检索（user={self._user}, bank={self._bank}）。查人、事、约定、偏好时先用它，别凭印象说不知道。",
             "parameters": {"type": "object", "properties": {
                 "query": {"type": "string", "description": "要查找的内容"},
                 "limit": {"type": "integer", "minimum": 1, "maximum": 20, "default": 5}},
                 "required": ["query"]}},
            {"name": "aidumei_remember",
             "description": "把一条值得长期保留的事实写进 aiduMEI 记忆（自动抽取落库）。",
             "parameters": {"type": "object", "properties": {
                 "content": {"type": "string", "description": "要记住的事实，一句或几句"}},
                 "required": ["content"]}},
            {"name": "aidumei_distill",
             "description": "对 aiduMEI 里某个会话做精华萃取（返回 summary，不自动落库）。",
             "parameters": {"type": "object", "properties": {
                 "session_id": {"type": "string", "description": "aiduMEI 的会话 id"},
                 "force": {"type": "boolean", "default": False}},
                 "required": ["session_id"]}},
        ]

    def handle_tool_call(self, tool_name: str, args: dict[str, Any], **kwargs) -> str:
        try:
            if tool_name == "aidumei_search":
                res = self._request("POST", "/search", {
                    "query": str(args.get("query") or ""), "user_id": self._user,
                    "bank_id": self._bank, "limit": int(args.get("limit") or 5),
                    "caller_user_id": self._user}, timeout=30)
                hits = res.get("results") or res.get("memories") or []
                logger.info("aiduMEI recall source=tool hits=%d", len(hits) if isinstance(hits, list) else 0)
                return json.dumps(res, ensure_ascii=False)
            if tool_name == "aidumei_remember":
                res = self._add_memory(str(args.get("content") or ""), {"source": "hermes-tool"})
                return json.dumps(res, ensure_ascii=False)
            if tool_name == "aidumei_distill":
                q = urllib.parse.urlencode({"session_id": str(args.get("session_id") or ""),
                                           "user_id": self._user, "bank_id": self._bank,
                                           "force": "true" if args.get("force") else "false"})
                res = self._request("POST", "/session/distill?" + q, None, timeout=120)
                return json.dumps(res, ensure_ascii=False)
            return json.dumps({"error": f"unknown tool {tool_name}"})
        except Exception as exc:  # noqa: BLE001
            return json.dumps({"error": type(exc).__name__, "detail": str(exc)[:300]}, ensure_ascii=False)

    # ---------- config surface ----------

    def get_config_schema(self) -> list[dict[str, Any]]:
        return [
            {"key": "base_url", "label": "aiduMEI 地址", "type": "text", "default": DEFAULT_BASE_URL},
            {"key": "user_id", "label": "user", "type": "text", "default": DEFAULT_USER},
            {"key": "bank_id", "label": "bank", "type": "text", "default": DEFAULT_BANK},
            {"key": "spill_ratio", "label": "内置记忆水位线比例", "type": "number", "default": DEFAULT_SPILL_RATIO},
        ]

    def save_config(self, values: dict[str, Any], hermes_home: str) -> None:
        path = pathlib.Path(hermes_home) / "config.yaml"
        import yaml
        doc = yaml.safe_load(path.read_text(encoding="utf-8")) if path.is_file() else {}
        doc = doc or {}
        mem = doc.setdefault("memory", {})
        sub = mem.setdefault("aidumei", {})
        for k in ("base_url", "user_id", "bank_id", "spill_ratio"):
            if k in values and values[k] not in (None, ""):
                sub[k] = values[k]
        path.write_text(yaml.safe_dump(doc, allow_unicode=True, sort_keys=False), encoding="utf-8")


def register(ctx) -> None:
    """Called by the memory plugin discovery system."""
    ctx.register_memory_provider(AiduMEIProvider())
