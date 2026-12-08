#!/usr/bin/env bash
# Reproducible self-test: fixtures -> scanner contract -> sweep selectivity
# -> full FastAPI service narrative scenario.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PY="${QC_PYTHON:-}"
if [[ -z "$PY" ]]; then
  if [[ -x /workspace/.tools/venv/bin/python ]]; then PY=/workspace/.tools/venv/bin/python
  elif command -v python3 >/dev/null; then PY=python3
  else echo "no python interpreter found" >&2; exit 1; fi
fi
cd "$ROOT"
chmod +x tools/*.sh 2>/dev/null || true

echo "==================================================================="
echo " [1/4] generate deterministic fixtures"
echo "==================================================================="
"$PY" -I tools/make_fixtures.py --out samples

echo "==================================================================="
echo " [2/4] scanner unit/contract tests"
echo "==================================================================="
"$PY" -m unittest tests.test_scanner -v

echo "==================================================================="
echo " [3/4] stuck-sweep selectivity tests"
echo "==================================================================="
"$PY" -m unittest tests.test_sweep -v

echo "==================================================================="
echo " [4/4] full service + e2e narrative scenario"
echo "==================================================================="
"$PY" -m unittest tests.test_service -v

echo
echo "SELF-TEST PASSED"
