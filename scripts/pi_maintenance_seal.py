#!/usr/bin/env python3
"""Create or verify a host-bound Pi maintenance acceptance record.

The record binds the service account, checkout, Git HEAD, Pi version, and the
installed extension tree. It is an integrity receipt, not a cryptographic
signature or proof of a successful real-CLI run.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import pwd
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile

def _matrix_path(script_path: Path | str) -> Path:
    script_dir = Path(script_path).resolve().parent
    bundled = script_dir / "integrations" / "pi" / "compatibility.json"
    repository = script_dir.parent / "integrations" / "pi" / "compatibility.json"
    if bundled.is_file():
        return bundled
    return repository


MATRIX = _matrix_path(__file__)
SCHEMA = 1


class SealError(ValueError):
    pass


def _pi_version(binary: Path) -> str:
    result = subprocess.run([str(binary), "--version"], capture_output=True,
                            text=True, timeout=8, check=False)
    if result.returncode != 0:
        raise SealError("Pi --version exited unsuccessfully")
    output = f"{result.stdout or ''}\n{result.stderr or ''}".strip()
    match = re.search(r"(?<!\d)(\d+)\.(\d+)\.(\d+)(?:[-+][0-9A-Za-z.-]+)?(?!\d)", output)
    if not match:
        raise SealError("Pi --version did not return a semantic version")
    matrix = json.loads(MATRIX.read_text(encoding="utf-8"))
    series = {str(value) for value in matrix.get("supported_minor_series", [])}
    if f"{match.group(1)}.{match.group(2)}" not in series:
        raise SealError("Pi version is outside the supported compatibility matrix")
    return match.group(0)


def _tree_sha256(root: Path) -> str:
    if root.is_symlink() or not root.is_dir():
        raise SealError("extension directory must be a real directory")
    digest = hashlib.sha256()
    entries = sorted(root.rglob("*"), key=lambda item: item.relative_to(root).as_posix())
    regular = []
    for item in entries:
        if item.is_symlink():
            raise SealError("extension tree must not contain symbolic links")
        if item.is_file():
            regular.append(item)
        elif not item.is_dir():
            raise SealError("extension tree contains a special file")
    if not regular:
        raise SealError("extension directory has no regular files")
    for item in regular:
        relative = item.relative_to(root).as_posix().encode("utf-8")
        digest.update(len(relative).to_bytes(8, "big"))
        digest.update(relative)
        content = item.read_bytes()
        digest.update(len(content).to_bytes(8, "big"))
        digest.update(content)
    return digest.hexdigest()


def _head(repo: Path) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--verify", "HEAD^{commit}"],
        capture_output=True, text=True, timeout=8, check=False,
    )
    value = result.stdout.strip()
    if result.returncode or not re.fullmatch(r"[0-9a-f]{40}", value):
        raise SealError("checkout HEAD could not be verified")
    return value


def _record(repo: Path, pi_binary: Path, extension: Path) -> dict:
    if pwd.getpwuid(os.geteuid()).pw_name != "jack":
        raise SealError("the Pi maintenance acceptance must run as jack")
    repo = repo.resolve(strict=True)
    pi_binary = pi_binary.resolve(strict=True)
    extension = extension.resolve(strict=True)
    return {
        "schema": SCHEMA,
        "runtime_user": "jack",
        "workdir": str(repo),
        "head": _head(repo),
        "pi_binary": str(pi_binary),
        "pi_version": _pi_version(pi_binary),
        "extension_dir": str(extension),
        "extension_sha256": _tree_sha256(extension),
    }


def _read_record(path: Path) -> dict:
    if path.is_symlink() or not path.is_file():
        raise SealError("acceptance record must be a regular non-symlink file")
    if stat.S_IMODE(path.stat().st_mode) & 0o077:
        raise SealError("acceptance record must not be accessible by group or others")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SealError("acceptance record is unreadable") from exc
    expected = {"schema", "runtime_user", "workdir", "head", "pi_binary",
                "pi_version", "extension_dir", "extension_sha256"}
    if (not isinstance(value, dict) or set(value) != expected
            or type(value.get("schema")) is not int or value.get("schema") != SCHEMA):
        raise SealError("acceptance record schema is invalid")
    return value


def create(path: Path, repo: Path, pi_binary: Path, extension: Path) -> dict:
    path = path.absolute()
    if path.exists() or path.is_symlink() or not path.parent.is_dir() or path.parent.is_symlink():
        raise SealError("acceptance record path must be new in an existing real directory")
    value = _record(repo, pi_binary, extension)
    descriptor, temporary = tempfile.mkstemp(prefix=".accepted-maintenance-", dir=path.parent)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(value, handle, sort_keys=True, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.link(temporary, path)
        os.chmod(path, 0o600)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
    return value


def verify(path: Path, repo: Path, pi_binary: Path, extension: Path) -> dict:
    recorded = _read_record(path)
    current = _record(repo, pi_binary, extension)
    if recorded != current:
        differing = sorted(key for key in current if recorded.get(key) != current[key])
        raise SealError("acceptance record differs from current host state: " + ", ".join(differing))
    return current


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("create", "verify"))
    parser.add_argument("--record", required=True, type=Path)
    parser.add_argument("--repo", required=True, type=Path)
    parser.add_argument("--pi-bin", required=True, type=Path)
    parser.add_argument("--extension-dir", required=True, type=Path)
    args = parser.parse_args()
    try:
        value = (create if args.action == "create" else verify)(
            args.record, args.repo, args.pi_bin, args.extension_dir)
    except (OSError, subprocess.SubprocessError, SealError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
        return 1
    print(json.dumps({"ok": True, "record": str(args.record), "head": value["head"],
                      "pi_version": value["pi_version"],
                      "extension_sha256": value["extension_sha256"]}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
