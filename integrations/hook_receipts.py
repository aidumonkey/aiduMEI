"""Private local receipts for standalone host hooks. Use only enumerated outcomes."""
import datetime
import hashlib
import json
import os
from pathlib import Path
import stat
import sys
import time


_WRITE_OUTCOMES = frozenset({"stored", "gated", "partial", "local_only", "deferred", "unknown"})


def add_outcome(http_status, response):
    """Return the stable public write outcome without trusting unknown fields."""
    if not isinstance(response, dict):
        return "unknown"
    status, action = response.get("status"), response.get("action")
    if (http_status == 202 or status in ("accepted", "queued", "pending", "coalesce_buffered")
            or action in ("async_queued", "coalesce_buffered", "coalesce_flushed")
            or response.get("durable") is False):
        return "deferred"
    if status == "partial":
        return "partial"
    if status != "ok":
        return "unknown"
    reported = response.get("write_outcome")
    if reported is not None:
        return reported if reported in _WRITE_OUTCOMES else "unknown"
    if action == "gated":
        return "gated"
    if action == "local_only":
        return "local_only"
    if action == "deferred_distillation":
        return "deferred"
    if action == "direct" and response.get("distillation") in (
            "skipped_llm_error", "skipped_llm_content_rejected", "deferred_distillation", "local_only"):
        return "deferred"
    if response.get("distillation"):
        return "unknown"
    if response.get("gated") and action != "gated":
        return "partial"
    if action == "direct" or (action is None and response.get("durable") is True):
        return "stored"
    return "unknown"


def add_result(http_status, response):
    """Legacy receipt label, retained while write_outcome is added additively."""
    outcome = add_outcome(http_status, response)
    if outcome == "stored":
        return "confirmed"
    if outcome == "gated":
        return "gated"
    if outcome == "partial":
        return "partial"
    if outcome == "local_only":
        return "local_stored"
    if outcome == "deferred":
        if (isinstance(response, dict) and (http_status == 202
                or response.get("status") in ("accepted", "queued", "pending", "coalesce_buffered")
                or response.get("action") in ("async_queued", "coalesce_buffered", "coalesce_flushed")
                or response.get("durable") is False)):
            return "pending"
        return "local_stored"
    return "unconfirmed"


def _open_log(directory, name):
    fd = os.open(name, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW |
                 os.O_NONBLOCK, 0o600, dir_fd=directory)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_nlink != 1):
            raise OSError("unsafe log")
        if stat.S_IMODE(info.st_mode) != 0o600:
            os.fchmod(fd, 0o600)
    except BaseException:
        os.close(fd)
        raise
    return fd


def receipt(hook, phase, result, sid, *, foreground=False, **fields):
    row = {"ts": datetime.datetime.now(datetime.timezone.utc).isoformat(), "hook": hook,
           "phase": phase, "result": result,
           "session_hash": hashlib.sha256(sid.encode()).hexdigest() if sid else None, **fields}
    line = json.dumps(row) + "\n"
    if foreground:
        if not os.environ.get("AIDUMEM_HOOK_QUIET"):
            sys.stderr.write(line)
        return
    name = {"ingest": "aidumem-cc-ingest.log", "distill": "aidumem-distill.log",
            "inject": "aidumem-cc-inject.log"}[hook]
    try:
        if os.name != "posix":
            raise OSError("private receipt sink unsupported")
        import fcntl
        root = Path(os.environ.get("AIDUMEM_LOG_DIR") or Path.home() / ".aidumem/logs")
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(directory)
            if info.st_uid != os.geteuid():
                raise OSError("unsafe directory")
            # A pre-created log directory may inherit a permissive umask. Lock
            # it down before accepting a receipt, then re-check the descriptor.
            if stat.S_IMODE(info.st_mode) & 0o077:
                os.fchmod(directory, 0o700)
                info = os.fstat(directory)
            if info.st_mode & 0o022:
                raise OSError("unsafe directory")
            # All three workers use the same directory lock, including during rotation.
            deadline = time.monotonic() + 0.1
            while True:
                try:
                    fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.01)
            fd = _open_log(directory, name)
            try:
                if os.fstat(fd).st_size >= 2 * 1024 * 1024:
                    os.replace(name, name + ".1", src_dir_fd=directory, dst_dir_fd=directory)
                    new_fd = _open_log(directory, name)
                    os.close(fd)
                    fd = new_fd
                os.write(fd, line.encode())
            finally:
                os.close(fd)
        finally:
            os.close(directory)
    except OSError:
        sys.stderr.write("[aidumem] receipt_unavailable\n")
