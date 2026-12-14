"""Isolated REST startup and migration contracts. No live server or network."""
from __future__ import annotations

import os
from pathlib import Path
import stat
import subprocess
import sys

import pytest

from ducky.security import api_token


def _startup(root, checks, **options):
    env = {name: os.environ[name] for name in ("PATH", "SystemRoot") if name in os.environ}
    env.update(HOME=str(root), AIDUMEM_DATA_DIR=str(root / "data"),
               AIDUMEM_LOG_DIR=str(root / "logs"), AIDUMEM_ENV_FILE=str(root / "missing.env"),
               AIDUMEI_ENGINE_MODE="local", HERMES_SRC="off", **options)
    code = """
import os
from pathlib import Path
from fastapi.testclient import TestClient
import api_server as api
from ducky.security import api_token
api._start_background = lambda: None
key = Path(os.environ['AIDUMEM_DATA_DIR']) / '.api-token.key'
client = TestClient(api.app, base_url='http://127.0.0.1', client=('127.0.0.1', 10000))
""" + checks
    result = subprocess.run([sys.executable, "-c", code], env=env,
                            cwd=Path(__file__).resolve().parents[1],
                            text=True, capture_output=True, timeout=30)
    key = root / "data/.api-token.key"
    if key.exists() and key.read_text().strip() in (result.stdout + result.stderr):
        pytest.fail("Local token reached process output")
    assert result.returncode == 0, result.stderr[-1200:]


def test_first_launch_and_restart_share_private_token_without_exporting_it(tmp_path):
    checks = """
with client:
    token = key.read_text().strip()
    assert len(token) == 43 and token == api._api_token()
    assert not os.environ.get('AIDUMEM_API_TOKEN')
    assert client.get('/docs').status_code == 401
    public = client.get('/health').json()
    assert public['auth_gate_disabled'] is False and '_redacted' in public['probes']
    headers = {'Authorization': 'Bearer ' + token}
    assert client.get('/docs', headers=headers).status_code == 200
    full = client.get('/health', headers=headers).json()
    assert full['probes']['auth_gate_enabled'] and full['probes']['auth_api_token_set']
    assert token not in str(full) and token not in str(public)
"""
    _startup(tmp_path, "assert not key.exists()\n" + checks)
    key = tmp_path / "data/.api-token.key"
    assert stat.S_IMODE(key.stat().st_mode) == 0o600
    before = key.read_bytes()
    _startup(tmp_path, checks)
    assert before == key.read_bytes()
    assert before.strip() not in (tmp_path / "logs/api_server.log").read_bytes()


def test_configured_token_wins_even_with_local_opt_out(tmp_path):
    _startup(tmp_path, """
with client:
    from ducky.utils import api_auth_headers
    assert client.get('/docs').status_code == 401
    assert client.get('/docs', headers=api_auth_headers()).status_code == 200
    assert client.get('/health').json()['auth_gate_disabled'] is False
    assert not key.exists()
""", AIDUMEM_API_TOKEN="fixture-configured", AIDUMEM_AUTH="off")


def test_existing_store_shows_migration_warning_and_degraded_status(tmp_path):
    _startup(tmp_path, """
key.with_name('memory.db').touch()
with client:
    assert client.get('/docs').status_code == 200
    body = client.get('/health').json()
    assert body['auth_gate_disabled'] is True
    assert body['health_status'] == 'degraded' and 'auth_migration' in body['degraded']
    assert body['probes']['memory_capacity']['status'] == 'unknown'
    assert 'memory_capacity' in body['degraded']
    assert api_token.MIGRATION_WARNING in body['warnings']
    assert not key.exists()
""")
    assert api_token.MIGRATION_WARNING in (tmp_path / "logs/api_server.log").read_text()


def test_local_opt_out_is_explicit_and_not_a_migration(tmp_path):
    _startup(tmp_path, """
with client:
    assert not key.exists()
    assert client.get('/docs').status_code == 200
    body = client.get('/health').json()
    assert body['auth_gate_disabled'] is True
    assert 'auth_migration' not in body['degraded']
""", AIDUMEM_AUTH="off")
    _startup(tmp_path, """
with client:
    assert key.exists() and client.get('/docs').status_code == 401
""")


@pytest.mark.parametrize("host,proxy", [("0.0.0.0", "0"), ("127.0.0.1", "1")])
def test_opt_out_refuses_public_or_proxy_bind(tmp_path, host, proxy):
    _startup(tmp_path, """
try:
    with client:
        raise AssertionError('unexpectedly started')
except RuntimeError as error:
    assert 'direct loopback' in str(error)
assert not key.exists()
""", AIDUMEM_AUTH="off", AIDUMEM_HOST=host, AIDUMEI_TRUST_PROXY=proxy,
             AIDUMEM_ALLOW_INSECURE_PUBLIC="1", AIDUMEI_I_CONFIRM_PUBLIC_NO_AUTH=host)


@pytest.fixture
def isolated(monkeypatch, tmp_path):
    for name in ("AIDUMEM_AUTH", "AIDUMEM_API_TOKEN", "AIDUMEM_UI_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AIDUMEI_AGENT_KEYS_FILE", str(tmp_path / "agent_keys.json"))
    from ducky.security import auth
    monkeypatch.setattr(auth, "password_hash_path", lambda: str(tmp_path / ".ui_password_hash"))
    monkeypatch.setattr(api_token, "_migration", False)
    monkeypatch.setattr(api_token, "_local_token", "")
    return tmp_path


def test_two_minor_window_and_restored_store_stay_protected(isolated, monkeypatch):
    (isolated / "memory.db").touch()
    for series in ("0.9.2", "0.10.8"):
        monkeypatch.setattr(api_token, "SERVICE_VERSION", series)
        api_token.initialize(str(isolated))
        assert api_token.migration_pending() and not api_token.api_token()
    monkeypatch.setattr(api_token, "SERVICE_VERSION", "0.11.0")
    api_token.initialize(str(isolated))
    assert api_token.api_token() and not api_token.migration_pending()
    (isolated / ".api-token.key").unlink()
    monkeypatch.setattr(api_token, "SERVICE_VERSION", "0.9.2")
    api_token.initialize(str(isolated))
    assert api_token.api_token() and not api_token.migration_pending()


@pytest.mark.parametrize("defect", ["symlink", "hardlink", "unsafe-mode", "empty"])
def test_unsafe_local_token_file_stops_startup(isolated, defect):
    key = isolated / ".api-token.key"
    target = isolated / "synthetic.key"
    target.write_text("a" * 43)
    target.chmod(0o600)
    if defect == "symlink":
        key.symlink_to(target)
    elif defect == "hardlink":
        key.hardlink_to(target)
    elif defect == "unsafe-mode":
        target.rename(key)
        key.chmod(0o644)
    else:
        key.touch(mode=0o600)
    with pytest.raises((OSError, RuntimeError)):
        api_token.initialize(str(isolated))
    assert not api_token.api_token()
