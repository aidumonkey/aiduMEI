#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="${AIDUMEM_HOME:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
API_BASE="${AIDUMEM_API_BASE:-http://127.0.0.1:8767}"
SERVICE="${AIDUMEM_SERVICE:-aidumem-api}"
PYTHON="${AIDUMEM_PYTHON:-}"
if [[ -z "${PYTHON}" ]]; then
  for candidate in "${REPO_ROOT}/venv/bin/python3" "${REPO_ROOT}/venv/bin/python" "${REPO_ROOT}/.venv/bin/python3" "${REPO_ROOT}/.venv/bin/python"; do
    if [[ -x "${candidate}" ]]; then PYTHON="${candidate}"; break; fi
  done
fi
PYTHON="${PYTHON:-python3}"
if ! command -v "${PYTHON}" >/dev/null 2>&1 && [[ ! -x "${PYTHON}" ]]; then
  echo "Native post-upgrade gate cannot find Python" >&2
  exit 1
fi

if command -v systemctl >/dev/null 2>&1 && ! systemctl is-active --quiet "${SERVICE}"; then
  echo "Native post-upgrade gate failed: ${SERVICE} is not active" >&2
  exit 1
fi

"${PYTHON}" - <<'PY'
import json
import os
import sys
import urllib.error
import urllib.request

base = os.environ.get("AIDUMEM_API_BASE", "http://127.0.0.1:8767").rstrip("/")
token = os.environ.get("AIDUMEM_API_TOKEN", "").strip()
for path in ("/health", "/api/stats"):
    headers = {"Authorization": "Bearer " + token} if token else {}
    request = urllib.request.Request(base + path, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=8) as response:
            payload = json.load(response)
            if response.status != 200:
                raise RuntimeError(f"{path}: HTTP {response.status}")
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        print(f"Native post-upgrade gate failed: {path}: {type(exc).__name__}", file=sys.stderr)
        raise SystemExit(1)
    if path == "/health" and payload.get("health_status") != "ok":
        print("Native post-upgrade gate failed: health_status is not ok", file=sys.stderr)
        raise SystemExit(1)
    print(json.dumps({"path": path, "ok": True}))
PY

"${PYTHON}" "${REPO_ROOT}/scripts/e2e_smoke.py" --json
