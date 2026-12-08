#!/usr/bin/env bash
# Start the Clip-QC API locally (no Docker needed) for the /docs demo and e2e.
# Usage: tools/run_local_stack.sh [port]
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PORT="${1:-${QC_PORT:-8000}}"
PY="${QC_PYTHON:-}"
if [[ -z "$PY" ]]; then
  if [[ -x /workspace/.tools/venv/bin/python ]]; then PY=/workspace/.tools/venv/bin/python
  elif command -v python3 >/dev/null; then PY=python3
  else echo "no python interpreter found" >&2; exit 1; fi
fi
DATA="${QC_DATA_DIR:-$ROOT/.run-data}"
mkdir -p "$DATA" "$ROOT/samples"
if [[ ! -f "$ROOT/samples/EXPECTED.json" ]]; then
  "$PY" -I "$ROOT/tools/make_fixtures.py" --out "$ROOT/samples"
fi
export QC_DATA_DIR="$DATA"
export QC_SAMPLES_DIR="$ROOT/samples"
export QC_ALLOWED_ROOTS="$ROOT/samples:$DATA"
export QC_LOG_MODE="${QC_LOG_MODE:-file}"
export QC_RELEASE="${QC_RELEASE:-v2}"
export QC_PORT="$PORT"
export QC_JOB_TIMEOUT_SECONDS="${QC_JOB_TIMEOUT_SECONDS:-120}"
export PYTHONPATH="$ROOT${PYTHONPATH:+:$PYTHONPATH}"
cd "$ROOT"
echo "Clip-QC on http://127.0.0.1:$PORT/docs  (pid $$, python $PY, data $DATA)"
exec "$PY" -m uvicorn app.main:app --host 127.0.0.1 --port "$PORT"
