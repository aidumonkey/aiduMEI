"""REST credentials owned by the API lifespan, never generated on import."""
from __future__ import annotations

import logging
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat

from ducky.version import SERVICE_VERSION

logger = logging.getLogger(__name__)
_KEY = ".api-token.key"  # *.key is excluded from Git and data bundles.
_REQUIRED = ".api-token-required"  # Keep this non-secret marker in restores.
_local_token = ""
_migration = False
MIGRATION_WARNING = (
    "Existing local installation without credentials. The two-minor-release "
    "migration window ends at 0.11. Set AIDUMEM_API_TOKEN for the service "
    "and all clients before upgrading."
)


def api_token() -> str:
    """The generated credential stays out of the environment and child processes."""
    return os.environ.get("AIDUMEM_API_TOKEN", "").strip() or _local_token


def disabled_by_operator() -> bool:
    return os.environ.get("AIDUMEM_AUTH", "").strip().lower() == "off"


def migration_pending() -> bool:
    return _migration and not api_token()


def _existing_store(root: Path) -> bool:
    # Route registration alone creates empty facts, workspace, and salience
    # databases. They are not evidence of a previous service startup.
    if any((root / name).is_file() for name in (
        ".ui_password_hash", "mutation_journal.sqlite3", "memory.db", "history.db",
    )):
        return True
    facts = root / "facts.db"
    if not facts.is_file():
        return False
    conn = sqlite3.connect(facts.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='facts'").fetchone():
            return False
        return conn.execute("SELECT 1 FROM facts LIMIT 1").fetchone() is not None
    finally:
        conn.close()


def _read_or_create(path: Path) -> str:
    # The API process owns the data-directory lock. Exclusive creation prevents
    # clobbering a pre-existing file. Any I/O failure aborts startup.
    if not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "geteuid"):
        raise RuntimeError("Set AIDUMEM_API_TOKEN on platforms without POSIX owner-only files")
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600):
                raise RuntimeError("API token file must be a private, owner-only 0600 regular file")
            raw = stream.read(45)
            if not re.fullmatch(rb"[A-Za-z0-9_-]{43}\n?", raw):
                raise RuntimeError("Invalid API token file. Set AIDUMEM_API_TOKEN to recover")
            return raw.rstrip().decode("ascii")
    with os.fdopen(fd, "wb") as stream:
        os.fchmod(fd, 0o600)
        token = secrets.token_urlsafe(32)
        stream.write(token.encode("ascii") + b"\n")
        stream.flush()
        os.fsync(fd)
    logger.info("Generated a local API token in %s (0600)", path)
    return token


def initialize(data_dir: str) -> None:
    """Called once under the exclusive API lock, before UI or journal creation."""
    global _migration, _local_token
    clear()
    root = Path(data_dir)
    key, marker = root / _KEY, root / _REQUIRED
    mode = os.environ.get("AIDUMEM_AUTH", "").strip().lower()
    if mode not in {"", "off", "on"}:
        raise RuntimeError("AIDUMEM_AUTH must be on, off or unset")
    # Count the introducing minor series and the following one. Patch releases
    # and repeated restarts never move the deadline.
    minor = tuple(map(int, SERVICE_VERSION.split(".")[:2]))
    if (not api_token() and mode != "on" and minor < (0, 11) and not marker.exists()
            and not os.path.lexists(key) and _existing_store(root)):
        from ducky import agent_keys
        from ducky.security.auth import ui_password_configured
        if mode != "off" and not agent_keys.configured() and not ui_password_configured():
            _migration = True
            logger.warning(MIGRATION_WARNING)
        return
    # Losing an explicit token, removing an opt-out or restoring data without
    # the key must never make a new installation look like a legacy one.
    if not marker.exists():
        marker.touch(mode=0o600, exist_ok=False)
    if api_token():
        return
    if mode == "off":
        logger.warning("AIDUMEM_AUTH=off disables automatic REST credentials on direct loopback")
        return
    _local_token = _read_or_create(key)


def clear() -> None:
    global _migration, _local_token
    _local_token = ""
    _migration = False
