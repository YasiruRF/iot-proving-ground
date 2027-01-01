#!/usr/bin/env bash
# One command: sets up its own Python packages on first use, then runs everything.
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"
PY=$(command -v python3.14 || command -v python3.13 || command -v python3.12 || command -v python3 || true)
if [ -z "$PY" ] || ! "$PY" -c 'import sys; sys.exit(sys.version_info < (3, 12))'; then
  echo "Python 3.12 or newer is needed." >&2; exit 1
fi
if ! cmp -s requirements.txt .venv/installed.txt; then
  echo "First run: installing Python packages into .venv"
  "$PY" -m venv .venv
  .venv/bin/python -m pip install -q -r requirements.txt
  cp requirements.txt .venv/installed.txt
fi
exec .venv/bin/python -m suite.runner "$@"
