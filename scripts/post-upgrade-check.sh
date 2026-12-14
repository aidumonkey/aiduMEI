#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="${AIDUMEM_HOME:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
MODE="${1:-native}"
case "${MODE}" in
  native)
    exec bash "${REPO_ROOT}/scripts/post-upgrade-native-check.sh"
    ;;
  pi)
    exec bash "${REPO_ROOT}/scripts/post-upgrade-pi-check.sh"
    ;;
  *)
    echo "Usage: bash scripts/post-upgrade-check.sh [native|pi]" >&2
    exit 2
    ;;
esac
