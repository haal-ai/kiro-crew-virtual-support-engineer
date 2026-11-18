#!/usr/bin/env bash
# Install step for the Kiro Crew 'virtual-support-engineer' app.
set -euo pipefail

APP_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DATA_DIR="${HOME}/.kiro/crew/apps/virtual-support-engineer/data"
PYTHON="${PYTHON:-python3}"

# Data dir holds Teams message content: owner-only access.
mkdir -p "${DATA_DIR}"
chmod 700 "${DATA_DIR}"

REQS="${APP_ROOT}/backend/vendor/requirements-teams-auth.txt"
if [ -f "${REQS}" ]; then
    "${PYTHON}" -m pip install -r "${REQS}"
else
    echo "warning: ${REQS} not found; skipping Teams auth dependencies" >&2
fi

# NOTE: pip installs the playwright Python package only. The browser binaries
# it drives are a SEPARATE manual step, run once per machine:
#   python3 -m playwright install chromium

echo "virtual-support-engineer installed; data dir: ${DATA_DIR}"
