#!/usr/bin/env bash
# One command: sets up its own Python packages on first use, then runs everything.
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"
if ! cmp -s requirements.txt .venv/installed.txt; then
  echo "First run: installing Python packages into .venv"
  python3 -m venv .venv
  .venv/bin/python -m pip install -q -r requirements.txt
  cp requirements.txt .venv/installed.txt
fi
exec .venv/bin/python -m suite.runner "$@"
