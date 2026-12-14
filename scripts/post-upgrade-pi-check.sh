#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="${AIDUMEM_HOME:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
OPS_DIR="${AIDUMEI_OPS_DIR:-${XDG_STATE_HOME:-${HOME}/.local/state}/aidumei/ops}"
RECORD="${AIDUMEI_ACCEPTED_MAINTENANCE:-${OPS_DIR}/accepted-maintenance.json}"
PI_BIN="${AIDUMEI_PI_BIN:-$(command -v pi || true)}"
EXTENSION="${AIDUMEI_PI_EXTENSION_DIR:-${HOME}/.pi/agent/extensions/aidumei}"
API_BASE="${AIDUMEM_API_BASE:-http://127.0.0.1:8767}"
PYTHON="${AIDUMEM_PYTHON:-python3}"

for name in AIDUMEI_PI_TEST_TOKEN_FILE AIDUMEI_PI_TEST_USER AIDUMEI_PI_TEST_BANK AIDUMEI_PI_TEST_RECEIPT; do
  if [[ -z "${!name:-}" ]]; then
    echo "Pi post-upgrade gate requires ${name}" >&2
    exit 2
  fi
done
if [[ -z "${PI_BIN}" ]]; then
  echo "Pi post-upgrade gate cannot find the pi executable" >&2
  exit 2
fi

"${PYTHON}" "${REPO_ROOT}/scripts/pi_maintenance_seal.py" verify \
  --record "${RECORD}" --repo "${REPO_ROOT}" --pi-bin "${PI_BIN}" \
  --extension-dir "${EXTENSION}"

"${PYTHON}" "${REPO_ROOT}/integrations/pi/test/run-deployed-service-cli.py" \
  --api "${API_BASE}" --pi-bin "${PI_BIN}" \
  --token-file "${AIDUMEI_PI_TEST_TOKEN_FILE}" \
  --user "${AIDUMEI_PI_TEST_USER}" --bank "${AIDUMEI_PI_TEST_BANK}" \
  --confirm-scope "${AIDUMEI_PI_TEST_USER}/${AIDUMEI_PI_TEST_BANK}" \
  --receipt "${AIDUMEI_PI_TEST_RECEIPT}"
