"""Synthetic unit coverage for the host-bound Pi maintenance acceptance record."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess

import pytest

from scripts import pi_maintenance_seal as seal


def test_matrix_path_supports_ops_bundle_layout(tmp_path):
    ops = tmp_path / "ops-bundle"
    matrix = ops / "integrations" / "pi" / "compatibility.json"
    matrix.parent.mkdir(parents=True)
    matrix.write_text('{"supported_minor_series": ["1.10"]}\n')
    script = ops / "pi_maintenance_seal.py"
    script.write_text("# maintenance bundle\n")
    assert seal._matrix_path(script) == matrix


def _init_repo(path: Path) -> Path:
    path.mkdir()
    subprocess.run(["git", "-C", str(path), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.email", "tests@example.invalid"], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.name", "Test"], check=True)
    (path / "tracked.txt").write_text("source\n")
    subprocess.run(["git", "-C", str(path), "add", "tracked.txt"], check=True)
    subprocess.run(["git", "-C", str(path), "commit", "-qm", "synthetic baseline"], check=True)
    return path


def _pi_binary(path: Path, version: str) -> Path:
    path.write_text(f"#!/bin/sh\nprintf '%s\\n' 'Pi {version}'\n")
    path.chmod(0o700)
    return path


def test_create_and_verify_bind_identity_head_and_extension(tmp_path, monkeypatch):
    monkeypatch.setattr(seal.pwd, "getpwuid", lambda _uid: type("User", (), {"pw_name": "jack"})())
    repo = _init_repo(tmp_path / "repo")
    extension = tmp_path / "pi-home" / "extensions" / "aidumei"
    extension.mkdir(parents=True)
    (extension / "index.ts").write_text("export {};\n")
    (extension / "package.json").write_text("{}\n")
    binary = _pi_binary(tmp_path / "pi", "1.10.0")
    record = tmp_path / "ops" / "accepted-maintenance.json"
    record.parent.mkdir()

    created = seal.create(record, repo, binary, extension)
    assert created["runtime_user"] == "jack"
    assert created["head"] == seal._head(repo)
    assert created["pi_version"] == "1.10.0"
    assert record.stat().st_mode & 0o777 == 0o600
    assert seal.verify(record, repo, binary, extension) == created

    (extension / "index.ts").write_text("export const changed = true;\n")
    with pytest.raises(seal.SealError, match="extension_sha256"):
        seal.verify(record, repo, binary, extension)


def test_acceptance_refuses_other_users_and_unsupported_pi(tmp_path, monkeypatch):
    repo = _init_repo(tmp_path / "repo")
    extension = tmp_path / "extension"
    extension.mkdir()
    (extension / "index.ts").write_text("export {};\n")
    binary = _pi_binary(tmp_path / "pi", "1.8.0")
    record = tmp_path / "accepted-maintenance.json"

    monkeypatch.setattr(seal.pwd, "getpwuid", lambda _uid: type("User", (), {"pw_name": "root"})())
    with pytest.raises(seal.SealError, match="must run as jack"):
        seal.create(record, repo, binary, extension)
    monkeypatch.setattr(seal.pwd, "getpwuid", lambda _uid: type("User", (), {"pw_name": "jack"})())
    with pytest.raises(seal.SealError, match="outside the supported compatibility matrix"):
        seal.create(record, repo, binary, extension)
    assert not record.exists()


def test_record_rejects_symlinks_and_schema_type_confusion(tmp_path, monkeypatch):
    monkeypatch.setattr(seal.pwd, "getpwuid", lambda _uid: type("User", (), {"pw_name": "jack"})())
    repo = _init_repo(tmp_path / "repo")
    extension = tmp_path / "extension"
    extension.mkdir()
    (extension / "index.ts").write_text("export {};\n")
    binary = _pi_binary(tmp_path / "pi", "1.7.0")
    record = tmp_path / "accepted-maintenance.json"
    seal.create(record, repo, binary, extension)

    value = json.loads(record.read_text())
    value["schema"] = True
    record.write_text(json.dumps(value))
    record.chmod(0o600)
    with pytest.raises(seal.SealError, match="schema is invalid"):
        seal._read_record(record)

    link = tmp_path / "linked.json"
    link.symlink_to(record)
    with pytest.raises(seal.SealError, match="non-symlink"):
        seal._read_record(link)
