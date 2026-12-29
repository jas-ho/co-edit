#!/bin/sh
# Acceptance gate for the co-edit skill. Run from anywhere.
# The tests use a temporary config, vault, home and state folder (tests/isolated.py).
set -eu
cd "$(dirname "$0")/.."
PYTHON="${PYTHON:-python3}"
export PYTHONDONTWRITEBYTECODE=1
export PYTHONUTF8=1  # for the tests themselves on Windows; test_windows.py runs the scripts without it
"$PYTHON" -c 'import sys; assert sys.version_info >= (3, 11), sys.version'
for test in tests/test_*.py; do
  echo "== $test"
  "$PYTHON" -B "$test"
done
echo "checks.sh: all green"
