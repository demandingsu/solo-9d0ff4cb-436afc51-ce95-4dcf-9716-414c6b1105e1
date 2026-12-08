#!/usr/bin/env python3
"""Reproduce the stderr-pipe-full blocking write against the noisy fixture.

The buggy parent pattern (the one that was in the legacy log reader):

    p = Popen([scanner, noisy.wav, "--verbose"], stdout=PIPE, stderr=PIPE)
    out = p.stdout.read()   # (1) drain stdout first -- it stays empty until exit
    err = p.stderr.read()   # (2) drain stderr only afterwards

The verbose scanner emits ~100-byte progress lines per 1024 frames. On the
120 s incident fixture that is >180 KiB of stderr, far above the Linux pipe
capacity of 65536 bytes. The scanner blocks inside write(2) on fd 2; the
parent blocks in read() on the stdout pipe; neither side can make progress.

This script prints the task label, scanner PID and the pipe inode mapping,
samples /proc/<pid>/wchan while blocked, then kills the child at --deadline
and exits 3 (BLOCKED_REPRODUCED). Run it under strace to capture the blocked
write call, e.g.:

    strace -f -yy -tt -e trace=write -s 240 -o trace.log \\
        python -I tools/repro_pipe_deadlock.py --label J-INCIDENT-0001

`--mode safe` instead uses subprocess.run(..., capture_output=True), whose
communicate() drains both pipes concurrently and completes with a report.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_WAV = ROOT / "samples" / "incident_stderr_clip_16k_mono_s16.wav"
SCANNER = ROOT / "app" / "scanner.py"


def proc_diag(pid: int) -> dict[str, str]:
    diag: dict[str, str] = {}
    try:
        diag["wchan"] = Path(f"/proc/{pid}/wchan").read_text().strip()
    except OSError as exc:
        diag["wchan"] = f"<{exc}>"
    try:
        for line in Path(f"/proc/{pid}/status").read_text().splitlines():
            if line.startswith("State:"):
                diag["state"] = line.split()[1]
    except OSError:
        pass
    try:
        diag["fd2"] = os.readlink(f"/proc/{pid}/fd/2")
    except OSError as exc:
        diag["fd2"] = f"<{exc}>"
    return diag


def run_buggy(wav: Path, label: str, deadline: float) -> int:
    env = os.environ.copy()
    env["QC_SCANNER_VERBOSE"] = "1"
    p = subprocess.Popen(
        [sys.executable, "-I", str(SCANNER), str(wav), "--verbose"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        cwd=str(ROOT),
    )
    parent_stderr_inode = os.fstat(p.stderr.fileno()).st_ino  # read end
    print(f"TASK_LABEL={label}", flush=True)
    print(f"scanner_pid={p.pid}", flush=True)
    print(f"parent_pid={os.getpid()}", flush=True)
    print(f"stderr_pipe_inode={parent_stderr_inode}", flush=True)
    print(f"parent_stderr_read_fd=/proc/{os.getpid()}/fd/{p.stderr.fileno()} "
          f"-> pipe:[{parent_stderr_inode}]", flush=True)

    result: dict[str, object] = {}

    def buggy_reader() -> None:
        # Deliberately unsafe ordering: stdout first, stderr last.
        out = p.stdout.read()
        rc = p.wait()
        err = p.stderr.read()
        result["rc"] = rc
        result["stdout_bytes"] = len(out)
        result["stderr_bytes"] = len(err)
        try:
            result["report"] = json.loads(out.decode("utf-8"))
        except Exception:  # noqa: BLE001
            result["report"] = None

    reader = threading.Thread(target=buggy_reader, name="buggy-parent-reader", daemon=True)
    reader.start()

    blocked_seen = False
    snap_path = ROOT / "docs" / "evidence" / f"repro-proc-{label}.txt"
    snap_path.parent.mkdir(parents=True, exist_ok=True)
    with open(snap_path, "w", encoding="utf-8") as snap:
        end = time.monotonic() + deadline
        while time.monotonic() < end:
            if p.poll() is not None or not reader.is_alive():
                break
            diag = proc_diag(p.pid)
            line = (f"t={time.monotonic() - (end - deadline):5.2f} "
                    f"scanner_state={diag.get('state')} wchan={diag.get('wchan')} "
                    f"fd2={diag.get('fd2')}")
            print(line, flush=True)
            snap.write(line + "\n")
            snap.flush()
            if "pipe" in (diag.get("wchan") or "") and str(diag.get("fd2", "")).startswith("pipe:"):
                blocked_seen = True
            time.sleep(0.5)

    if reader.is_alive() and p.poll() is None:
        diag = proc_diag(p.pid)
        print("BLOCKED: scanner still alive and the buggy parent reader is stuck", flush=True)
        print(f"BLOCKED_WRITE_TARGET: pid={p.pid} fd=2 {diag.get('fd2')} "
              f"wchan={diag.get('wchan')} state={diag.get('state')}", flush=True)
        print(f"EVIDENCE_SNAPSHOT={snap_path}", flush=True)
        p.kill()
        p.wait()
        reader.join(timeout=5)
        print(f"after kill: reader alive={reader.is_alive()} result={ {k: v for k, v in result.items() if k != 'report'} }",
              flush=True)
        print("RESULT=BLOCKED_REPRODUCED", flush=True)
        return 3

    reader.join(timeout=10)
    print(f"child exited on its own: rc={result.get('rc')} stderr_bytes={result.get('stderr_bytes')} "
          f"blocked_seen={blocked_seen}", flush=True)
    report = result.get("report")
    if isinstance(report, dict):
        print("REPORT=" + json.dumps({
            "absolute_peak": report.get("absolute_peak"),
            "clipping": report.get("clipping"),
        }, ensure_ascii=False), flush=True)
    print("RESULT=COMPLETED_UNEXPECTEDLY", flush=True)
    return 0


def run_safe(wav: Path, label: str) -> int:
    env = os.environ.copy()
    env["QC_SCANNER_VERBOSE"] = "1"
    print(f"TASK_LABEL={label} mode=safe (communicate drains stdout+stderr concurrently)", flush=True)
    t0 = time.monotonic()
    proc = subprocess.run(
        [sys.executable, "-I", str(SCANNER), str(wav), "--verbose"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, cwd=str(ROOT),
        check=False,
    )
    elapsed = time.monotonic() - t0
    print(f"rc={proc.returncode} stdout={len(proc.stdout)}B stderr={len(proc.stderr)}B "
          f"elapsed={elapsed:.2f}s", flush=True)
    report = json.loads(proc.stdout.decode("utf-8"))
    print("REPORT=" + json.dumps({
        "ok": report.get("ok"),
        "absolute_peak": report.get("absolute_peak"),
        "clipping": report.get("clipping"),
    }, ensure_ascii=False), flush=True)
    print("RESULT=SAFE_COMPLETED", flush=True)
    return 0 if proc.returncode == 0 and report.get("ok") else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wav", type=Path, default=DEFAULT_WAV)
    parser.add_argument("--label", default="J-REPRO-0001")
    parser.add_argument("--mode", choices=("buggy", "safe"), default="buggy")
    parser.add_argument("--deadline", type=float, default=10.0,
                        help="seconds to observe the block before killing the scanner")
    args = parser.parse_args()
    if not args.wav.is_file():
        print(f"wav not found: {args.wav}; run tools/make_fixtures.py first", file=sys.stderr)
        return 2
    if args.mode == "safe":
        return run_safe(args.wav, args.label)
    return run_buggy(args.wav, args.label, args.deadline)


if __name__ == "__main__":
    raise SystemExit(main())
