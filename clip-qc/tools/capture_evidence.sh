#!/usr/bin/env bash
# Capture the incident evidence package into docs/evidence/:
#   * scanner report on the exact-count fixture
#   * measured verbose stderr size of the flood sample
#   * canonical strace of the buggy pipe-deadlock reproducer (blocked write)
#   * strace of the REAL service while the e2e narrative runs
#   * rollback drill transcript
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
EVID="$ROOT/docs/evidence"
mkdir -p "$EVID/e2e-service" "$EVID/rollback"

PY="${QC_PYTHON:-}"
if [[ -z "$PY" ]]; then
  if [[ -x /workspace/.tools/venv/bin/python ]]; then PY=/workspace/.tools/venv/bin/python
  else PY=python3; fi
fi
STRACE_BIN="${STRACE_BIN:-}"
if [[ -z "$STRACE_BIN" ]]; then
  if [[ -x /workspace/.tools/bin/strace ]]; then STRACE_BIN=/workspace/.tools/bin/strace
  elif command -v strace >/dev/null; then STRACE_BIN="$(command -v strace)"; fi
fi
echo "using python=$PY strace=${STRACE_BIN:-<none>}"

"$PY" -I "$ROOT/tools/make_fixtures.py" --out "$ROOT/samples" >/dev/null

echo "== scanner report (exact fixture) =="
"$PY" -I "$ROOT/app/scanner.py" "$ROOT/samples/clipped_limits_44k1_mono_s16.wav" \
  > "$EVID/scanner-report-clipped.json"
cat "$EVID/scanner-report-clipped.json" | "$PY" -c 'import json,sys; r=json.load(sys.stdin); print("peak",r["absolute_peak"],"clipping",r["clipping"])'

echo "== verbose stderr volume on flood sample =="
"$PY" -I "$ROOT/app/scanner.py" "$ROOT/samples/incident_stderr_clip_16k_mono_s16.wav" --verbose \
  > "$EVID/scanner-incident-stdout.json" 2> "$EVID/scanner-incident-verbose.stderr"
wc -c "$EVID/scanner-incident-verbose.stderr"

if [[ -n "$STRACE_BIN" ]]; then
  echo "== canonical repro under strace =="
  set +e
  timeout 30 "$STRACE_BIN" -f -yy -tt -e trace=write -s 260 \
      -o "$EVID/repro-strace-write.log" \
      "$PY" -I "$ROOT/tools/repro_pipe_deadlock.py" \
      --label J-STraceDemo-0001 --deadline 9 \
      > "$EVID/repro-transcript.txt" 2> "$EVID/repro-runner-stderr.txt"
  REPRO_RC=$?
  set -e
  echo "repro exit=$REPRO_RC (3 = blocked reproduced as designed)"
  cat "$EVID/repro-transcript.txt"

  "$PY" -I "$ROOT/tools/analyze_strace.py" \
      --trace "$EVID/repro-strace-write.log" \
      --transcript "$EVID/repro-transcript.txt" \
      --task-id J-STraceDemo-0001 \
      --out "$EVID/strace-findings.txt" | tee "$EVID/strace-findings.txt"

  echo "== real service under strace + e2e narrative =="
  PORT="${E2E_PORT:-8011}"
  DATA="$ROOT/.run-data-evidence"
  rm -rf "$DATA"; mkdir -p "$DATA"
  QC_DATA_DIR="$DATA" QC_SAMPLES_DIR="$ROOT/samples" \
  QC_ALLOWED_ROOTS="$ROOT/samples:$DATA" QC_LOG_MODE=file QC_RELEASE=v2 \
  PYTHONPATH="$ROOT" \
    "$STRACE_BIN" -f -yy -tt -e trace=write -s 260 \
      -o "$EVID/service-strace-write.log" \
    "$PY" -m uvicorn app.main:app --host 127.0.0.1 --port "$PORT" --log-level warning \
      > "$EVID/service-strace-server.out" 2>&1 &
  SRV_PID=$!
  cleanup() {
    kill -TERM "$SRV_PID" 2>/dev/null || true
    sleep 1
    kill -KILL "$SRV_PID" 2>/dev/null || true
    pkill -KILL -f "uvicorn app.main:app --host 127.0.0.1 --port $PORT" 2>/dev/null || true
  }
  trap cleanup EXIT
  for _ in $(seq 1 60); do
    if "$PY" -c 'import urllib.request,sys; urllib.request.urlopen("http://127.0.0.1:'"$PORT"'/health",timeout=2)' 2>/dev/null; then
      break
    fi
    sleep 0.5
  done
  set +e
  "$PY" -I "$ROOT/tools/e2e_demo.py" --base-url "http://127.0.0.1:$PORT" \
      --samples-server-path "$ROOT/samples" \
      --evidence-dir "$EVID/e2e-service" --strace-bin "$STRACE_BIN" \
    2>&1 | tee "$EVID/e2e-service-transcript.txt"
  E2E_RC=${PIPESTATUS[0]}
  set -e
  echo "e2e under strace exit=$E2E_RC"
  BAD_ID="$("$PY" -c 'import json;print(json.load(open("'"$EVID"'/e2e-service/e2e-summary.json"))["bad_id"])' 2>/dev/null || true)"
  if [[ -n "$BAD_ID" && -f "$EVID/e2e-service/proc-blocked-$BAD_ID.txt" ]]; then
    INODE="$(grep -oE 'pipe_inode=[0-9]+' "$EVID/e2e-service/proc-blocked-$BAD_ID.txt" | head -1 | cut -d= -f2)"
    "$PY" -I "$ROOT/tools/analyze_strace.py" \
        --trace "$EVID/service-strace-write.log" \
        --pipe-inode "$INODE" --task-id "$BAD_ID" \
        --out "$EVID/service-strace-findings.txt" | tee "$EVID/service-strace-findings.txt" || true
  fi
  cleanup
  trap - EXIT
else
  echo "strace not found; skipping strace captures (install strace or set STRACE_BIN)"
fi

echo "== rollback drill =="
"$PY" -I "$ROOT/tools/rollback_demo.py" \
    --workdir "$ROOT/.run-data-rb" --port "${ROLLBACK_PORT:-8012}" \
    --evidence-dir "$EVID/rollback" 2>&1 | tee "$EVID/rollback-transcript.txt"

echo "EVIDENCE PACKAGE READY in $EVID"
