#!/usr/bin/env python3
"""Rollback drill with a persistent data directory.

Simulates a deployment rollback on one host without Docker:

  phase v2 : start the service with QC_RELEASE=v2 / QC_LOG_MODE=file,
             create a report (R1), keep the SQLite volume on disk
  restart  : stop the process (PID changes, as a real recreate would)
  phase v1 : start the *same persisted data* with QC_RELEASE=v1 /
             QC_LOG_MODE=legacy-block (the pre-fix log baseline); assert the
             v2 report is still readable at the same job id and /docs works;
             a normal order still completes; the flood order blocks and is
             recovered after a runtime switch to file
  phase v2 : start forward again; every report from both phases is queryable

In the delivered Docker flow the same exercise is `QC_TAG=v1 QC_RELEASE=v1
docker compose up -d` against the named `clip-qc-data` volume; see
docs/runbook.md. This script proves the data/API compatibility locally.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from tools.e2e_demo import Client, wait_health, wait_job, pipe_blocked  # noqa: E402

CLIPPED = "clipped_limits_44k1_mono_s16.wav"
INCIDENT = "incident_stderr_clip_16k_mono_s16.wav"


class Server:
    def __init__(self, port: int, data_dir: Path, release: str, mode: str,
                 log_path: Path):
        self.port = port
        self.data_dir = data_dir
        self.log_path = log_path
        env = dict(os.environ)
        env.update({
            "QC_DATA_DIR": str(data_dir),
            "QC_SAMPLES_DIR": str(ROOT / "samples"),
            "QC_ALLOWED_ROOTS": f"{ROOT / 'samples'}:{data_dir}",
            "QC_LOG_MODE": mode,
            "QC_RELEASE": release,
            "QC_PORT": str(port),
            "QC_JOB_TIMEOUT_SECONDS": "30",
            "PYTHONPATH": str(ROOT) + os.pathsep + env.get("PYTHONPATH", ""),
        })
        self.log_fh = open(log_path, "wb")
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app",
             "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning"],
            cwd=str(ROOT), env=env, stdout=self.log_fh, stderr=subprocess.STDOUT)
        self.client = Client(f"http://127.0.0.1:{port}")
        self.health = wait_health(self.client, timeout=40)

    def stop(self) -> None:
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        self.log_fh.close()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--workdir", default=str(ROOT / ".run-data-rb"))
    parser.add_argument("--port", type=int, default=8012)
    parser.add_argument("--evidence-dir", default=str(ROOT / "docs" / "evidence" / "rollback"))
    args = parser.parse_args()

    work = Path(args.workdir)
    if work.exists():
        import shutil
        shutil.rmtree(work)
    data = work / "data"
    data.mkdir(parents=True)
    evidence = Path(args.evidence_dir)
    evidence.mkdir(parents=True, exist_ok=True)
    transcript: list[str] = []

    def log(msg: str) -> None:
        line = f"[rollback] {msg}"
        print(line, flush=True)
        transcript.append(line)

    try:
        # ---- phase v2 ------------------------------------------------------
        log("phase v2: start fixed release (file logging)")
        srv2 = Server(args.port, data, "v2", "file", work / "server-v2.log")
        pid_v2 = srv2.health["pid"]
        log(f"v2 up pid={pid_v2} release={srv2.health['release']} mode={srv2.health['log_mode']}")
        assert srv2.health["release"] == "v2" and srv2.health["log_mode"] == "file"

        st, job = srv2.client.post("/jobs", {"wav_path": str(ROOT / "samples" / CLIPPED),
                                             "label": "ROLLBACK-R1-v2"})
        assert st == 201, job
        r1 = wait_job(srv2.client, job["id"], timeout=40)
        assert r1["status"] == "done", r1.get("error")
        r1_id = r1["id"]
        r1_report = r1["report"]
        (evidence / "report-r1-v2.json").write_text(
            json.dumps({"job_id": r1_id, "report": r1_report}, ensure_ascii=False, indent=2),
            encoding="utf-8")
        log(f"R1={r1_id} report ready peak={r1_report['absolute_peak']} "
            f"clipped={r1_report['clipping']['at_limits_total']}")
        srv2.stop()
        log("v2 stopped (simulated deploy rollback / container recreate)")

        # ---- phase v1 (rolled-back baseline, same volume) -------------------
        log("phase v1: start rolled-back baseline with legacy-block default, SAME data dir")
        srv1 = Server(args.port, data, "v1", "legacy-block", work / "server-v1.log")
        pid_v1 = srv1.health["pid"]
        log(f"v1 up pid={pid_v1} release={srv1.health['release']} mode={srv1.health['log_mode']}")
        assert srv1.health["release"] == "v1"
        assert srv1.health["log_mode"] == "legacy-block"
        assert pid_v1 != pid_v2, "rollback restart must be a new process"

        st, old = srv1.client.get(f"/jobs/{r1_id}/report")
        assert st == 200, f"old report missing after rollback: {st} {old}"
        assert old["report"] == r1_report, "v2 report content must survive rollback unchanged"
        log("PASS: v2 report R1 is readable and byte-semantically identical under v1")
        st, docs = srv1.client.get("/docs")
        assert st == 200 and "swagger" in docs.lower()
        log("PASS: /docs served by rolled-back service")
        st, listing = srv1.client.get("/jobs")
        assert any(j["id"] == r1_id for j in listing["jobs"])
        log(f"PASS: job list still contains R1 (total {listing['count']})")

        # Normal order under v1 legacy mode (small stderr fits the pipe).
        st, j2 = srv1.client.post("/jobs", {"wav_path": str(ROOT / "samples" / CLIPPED),
                                            "label": "ROLLBACK-R2-normal"})
        r2 = wait_job(srv1.client, j2["id"], timeout=40)
        assert r2["status"] == "done" and r2["attempts"] == 1, r2
        log(f"PASS: normal new order R2 accepted and completed under v1 ({r2['attempts']} attempt)")

        # Flood order under v1 legacy mode -> stuck, then operational switch + recover.
        st, j3 = srv1.client.post("/jobs", {"wav_path": str(ROOT / "samples" / INCIDENT),
                                           "label": "ROLLBACK-R3-flood", "verbose": True,
                                           "timeout_seconds": 30})
        r3_id = j3["id"]
        entry = None
        for _ in range(20):
            time.sleep(0.5)
            _, rt = srv1.client.get("/admin/runtime")
            entry = next((a for a in rt["active"] if a["job_id"] == r3_id), None)
            if entry and pipe_blocked(entry.get("diag", {})):
                break
        assert entry and pipe_blocked(entry.get("diag", {})), f"R3 did not block: {entry}"
        (evidence / f"proc-blocked-{r3_id}.txt").write_text(
            json.dumps(entry, ensure_ascii=False, indent=2), encoding="utf-8")
        log(f"R3={r3_id} blocked pid={entry['pid']} pipe=[{entry.get('pipe_inode')}] "
            f"wchan={entry['diag'].get('wchan')}")

        st, sw = srv1.client.post("/admin/log-mode", {"mode": "file"})
        assert sw["mode"] == "file"
        h1b = srv1.client.get("/health")[1]
        assert h1b["pid"] == pid_v1, "PID must stay stable across runtime switch"
        log(f"switched v1 log reading to file; PID still {pid_v1}")

        st, rec = srv1.client.post(f"/jobs/{r3_id}/recover")
        r3 = wait_job(srv1.client, r3_id, timeout=60)
        assert r3["status"] == "done" and r3["attempts"] == 2, r3
        assert r3["report"]["clipping"]["at_limits_total"] == 2000
        log(f"PASS: stuck R3 recovered under original id: attempts={r3['attempts']}, report correct")
        srv1.stop()
        log("v1 stopped")

        # ---- phase v2 forward again ----------------------------------------
        log("phase v2: roll forward again against the same volume")
        srv2b = Server(args.port, data, "v2", "file", work / "server-v2-forward.log")
        for jid, expected_total in ((r1_id, 43100), (r2["id"], 43100), (r3_id, 2000)):
            st, rep = srv2b.client.get(f"/jobs/{jid}/report")
            assert st == 200 and rep["report"]["clipping"]["at_limits_total"] == expected_total, jid
            log(f"PASS: report {jid} still queryable after forward roll (clipped_total={expected_total})")
        st, listing = srv2b.client.get("/jobs")
        assert listing["count"] >= 3
        srv2b.stop()

        summary = {"r1": r1_id, "r2": r2["id"], "r3": r3_id,
                   "pid_v2": pid_v2, "pid_v1": pid_v1,
                   "evidence": str(evidence)}
        (evidence / "rollback-summary.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        (evidence / "rollback-transcript.txt").write_text("\n".join(transcript) + "\n",
                                                          encoding="utf-8")
        log("ROLLBACK DRILL PASSED: rollback affects only new intake; all reports remain queryable")
        return 0
    except Exception as exc:
        (evidence / "rollback-transcript.txt").write_text("\n".join(transcript) + "\n",
                                                          encoding="utf-8")
        print(f"[rollback] FAILED: {type(exc).__name__}: {exc}", file=sys.stderr)
        try:
            srv1.stop()  # type: ignore[name-defined]
        except Exception:
            pass
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
