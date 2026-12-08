#!/usr/bin/env python3
"""End-to-end narrative drill for the Clip-QC service.

Drives the real FastAPI service over HTTP and exercises every requirement of
the incident brief:

  1. baseline scans of exact-count fixtures (peak + ±limit sample counts)
  2. the legacy stderr-pipe mode blocks on the 120 s flood sample; /proc maps
     the blocked scanner pid to the stderr pipe inode and the service pid holds
     the read end
  3. runtime log-mode switch leaves the service PID unchanged; new flood jobs
     complete and their stderr is captured to a per-attempt file
  4. the stuck original job is recovered under its original id: attempt count
     advances, exactly one correct report remains
  5. done-job recovery is a no-op; explicit retry adds an attempt and keeps the
     report correct; upload endpoint works; path guards work
  6. optional `--strace-bin` attaches strace to the blocked scanner for a
     service-level write trace (may be denied by ptrace_scope; the canonical
     evidence is captured by tools/capture_evidence.sh via a launch-under-strace)

Usage:
    python -I tools/e2e_demo.py --base-url http://127.0.0.1:8000 \
        --samples-server-path /samples --evidence-dir docs/evidence/e2e
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
INCIDENT = "incident_stderr_clip_16k_mono_s16.wav"
CLIPPED = "clipped_limits_44k1_mono_s16.wav"
CLEAN = "clean_sine_16k_mono_s16.wav"


class CheckFailure(AssertionError):
    pass


def check(cond: bool, message: str) -> None:
    if not cond:
        raise CheckFailure(f"CHECK FAILED: {message}")
    print(f"  ok - {message}", flush=True)


def pipe_blocked(diag: dict[str, Any]) -> bool:
    # Kernel 6.8 reports wchan=pipe_write; older kernels may report pipe_wait.
    return "pipe" in (diag.get("wchan") or "") and str(diag.get("fd2") or "").startswith("pipe:")


class Client:
    def __init__(self, base_url: str):
        self.base_url = base_url.rstrip("/")

    def request(self, method: str, path: str, body: dict | None = None,
                raw: bytes | None = None, content_type: str = "application/json",
                timeout: float = 30) -> tuple[int, Any]:
        url = self.base_url + path
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        elif raw is not None:
            data = raw
            headers["Content-Type"] = content_type
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                payload = resp.read()
                ctype = resp.headers.get("Content-Type", "")
                status = resp.status
        except urllib.error.HTTPError as exc:
            payload = exc.read()
            ctype = exc.headers.get("Content-Type", "") if exc.headers else ""
            status = exc.code
        if "application/json" in ctype:
            try:
                return status, json.loads(payload.decode("utf-8"))
            except json.JSONDecodeError:
                return status, payload.decode("utf-8", errors="replace")
        return status, payload.decode("utf-8", errors="replace")

    def get(self, path: str, **kw) -> tuple[int, Any]:
        return self.request("GET", path, **kw)

    def post(self, path: str, body: dict | None = None, **kw) -> tuple[int, Any]:
        return self.request("POST", path, body=body, **kw)

    def post_upload(self, path: str, filename: str, data: bytes,
                    fields: dict[str, str] | None = None) -> tuple[int, Any]:
        boundary = "----qc" + uuid.uuid4().hex
        chunks: list[bytes] = []
        for key, value in (fields or {}).items():
            chunks.append(f"--{boundary}\r\n".encode())
            chunks.append(f'Content-Disposition: form-data; name="{key}"\r\n\r\n'.encode())
            chunks.append(f"{value}\r\n".encode())
        chunks.append(f"--{boundary}\r\n".encode())
        chunks.append(
            f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'.encode()
        )
        chunks.append(b"Content-Type: audio/wav\r\n\r\n")
        chunks.append(data)
        chunks.append(f"\r\n--{boundary}--\r\n".encode())
        return self.request("POST", path, raw=b"".join(chunks),
                            content_type=f"multipart/form-data; boundary={boundary}")


def wait_health(client: Client, timeout: float = 30.0) -> dict:
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        try:
            status, body = client.get("/health")
            if status == 200 and isinstance(body, dict) and body.get("status") == "ok":
                return body
        except (urllib.error.URLError, OSError, ConnectionError) as exc:
            last = exc
        time.sleep(0.4)
    raise RuntimeError(f"service did not become healthy: {last}")


def wait_job(client: Client, job_id: str, timeout: float = 60.0,
             terminal: tuple[str, ...] = ("done", "failed")) -> dict:
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        status, body = client.get(f"/jobs/{job_id}")
        if status != 200:
            raise RuntimeError(f"GET /jobs/{job_id} -> {status}: {body}")
        last = body
        if body["status"] in terminal:
            return body
        time.sleep(0.25)
    raise TimeoutError(f"job {job_id} did not reach {terminal} within {timeout}s; last={last}")


def write_proc_evidence(evidence_dir: Path, client: Client, health: dict,
                         job: dict, runtime_entry: dict) -> Path:
    evidence_dir.mkdir(parents=True, exist_ok=True)
    jid = job["id"]
    pid = runtime_entry["pid"]
    inode = runtime_entry.get("pipe_inode")
    lines = [
        f"job_id={jid}",
        f"service_pid={health['pid']}",
        f"scanner_pid={pid}",
        f"pipe_inode={inode}",
        f"runtime_entry={json.dumps(runtime_entry, ensure_ascii=False, indent=2)}",
        "",
        f"--- /proc/{pid}/status (State/PPid) ---",
    ]
    try:
        for line in Path(f"/proc/{pid}/status").read_text().splitlines():
            if line.startswith(("State:", "PPid:", "Threads:")):
                lines.append(line)
        lines.append(f"--- /proc/{pid}/wchan ---")
        lines.append(Path(f"/proc/{pid}/wchan").read_text().strip())
        lines.append(f"--- ls -l /proc/{pid}/fd/2 ---")
        lines.append(f"/proc/{pid}/fd/2 -> {os.readlink(f'/proc/{pid}/fd/2')}")
        lines.append(f"--- pipe endpoints held by service pid {health['pid']} ---")
        fd_dir = Path(f"/proc/{health['pid']}/fd")
        for fd in sorted(fd_dir.iterdir(), key=lambda p: int(p.name)):
            try:
                target = os.readlink(fd)
            except OSError:
                continue
            if "pipe:" in target and (inode is None or str(inode) in target):
                lines.append(f"service fd {fd.name} -> {target}")
        lines.append("--- all pipe fds of scanner ---")
        for fd in Path(f"/proc/{pid}/fd").iterdir():
            try:
                target = os.readlink(fd)
            except OSError:
                continue
            if "pipe:" in target:
                lines.append(f"scanner fd {fd.name} -> {target}")
    except OSError as exc:
        lines.append(f"<proc inspection failed: {exc}>")
    path = evidence_dir / f"proc-blocked-{jid}.txt"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def maybe_strace_attach(strace_bin: str | None, pid: int, jid: str,
                        evidence_dir: Path) -> str | None:
    if not strace_bin:
        return None
    out = evidence_dir / f"strace-attach-{jid}.log"
    cmd = ["timeout", "6", strace_bin, "-f", "-yy", "-tt", "-e", "trace=write",
           "-s", "240", "-o", str(out), "-p", str(pid)]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=12)
        note = (f"attach rc={proc.returncode}\nstdout={proc.stdout[-500:]}\n"
                f"stderr={proc.stderr[-800:]}\nlog={out}")
    except (OSError, subprocess.TimeoutExpired) as exc:
        note = f"strace attach failed to launch: {exc}"
    (evidence_dir / f"strace-attach-{jid}.txt").write_text(note + "\n", encoding="utf-8")
    return note


def run_scenario(base_url: str, samples_server_path: str,
                 evidence_dir: str | Path | None = None,
                 strace_bin: str | None = None) -> dict[str, Any]:
    evidence = Path(evidence_dir) if evidence_dir else ROOT / "docs" / "evidence" / "e2e-run"
    evidence.mkdir(parents=True, exist_ok=True)
    client = Client(base_url)
    expected = json.loads((ROOT / "samples" / "EXPECTED.json").read_text(encoding="utf-8"))
    inc_exp = expected[INCIDENT]
    clip_exp = expected[CLIPPED]
    clean_exp = expected[CLEAN]

    print(f"[e2e] base_url={base_url} samples_server_path={samples_server_path}")
    health0 = wait_health(client)
    pid0 = health0["pid"]
    print(f"[e2e] service healthy: pid={pid0} release={health0['release']} "
          f"log_mode={health0['log_mode']}")

    # /docs must be served (the requested demo door).
    status, docs = client.get("/docs")
    check(status == 200 and isinstance(docs, str) and "swagger" in docs.lower(),
          "GET /docs serves Swagger UI HTML")

    # ---- 1. exact-count baseline scans -------------------------------------
    print("[STEP 1] baseline scan of hand-counted clipped fixture")
    st, job_clip = client.post("/jobs", {"wav_path": f"{samples_server_path}/{CLIPPED}",
                                         "label": "E2E-clipped-exact"})
    check(st == 201, f"POST /jobs clipped -> 201 (got {st})")
    job_clip = wait_job(client, job_clip["id"], timeout=40)
    check(job_clip["status"] == "done", f"clipped job done (status={job_clip['status']}, error={job_clip.get('error')})")
    rep = job_clip["report"]
    c = rep["clipping"]
    check(rep["absolute_peak"] == clip_exp["absolute_peak"] == 32768,
          f"clipped absolute_peak={rep['absolute_peak']} == 32768")
    check(c["at_positive_max_32767"] == clip_exp["at_positive_max_32767"] == 21550,
          f"+32767 count={c['at_positive_max_32767']} == 21550")
    check(c["at_negative_minus_32768"] == clip_exp["at_negative_minus_32768"] == 21550,
          f"-32768 count={c['at_negative_minus_32768']} == 21550")
    check(c["at_limits_total"] == 43100, f"limits total={c['at_limits_total']} == 43100")
    check(job_clip["attempts"] == 1, f"first run attempts=1 (got {job_clip['attempts']})")
    clip_id = job_clip["id"]

    print("[STEP 1b] clean sine must report zero limit samples")
    st, job_clean = client.post("/jobs", {"wav_path": f"{samples_server_path}/{CLEAN}",
                                          "label": "E2E-clean"})
    job_clean = wait_job(client, job_clean["id"], timeout=40)
    check(job_clean["status"] == "done", "clean job done")
    check(job_clean["report"]["clipping"]["at_limits_total"] == clean_exp["at_limits_total"] == 0,
          "clean sine has zero samples at either limit")
    check(job_clean["report"]["absolute_peak"] == clean_exp["absolute_peak"],
          f"clean peak matches generator expectation ({clean_exp['absolute_peak']})")
    clean_id = job_clean["id"]

    # ---- 2. legacy pipe mode blocks on the flood sample --------------------
    print("[STEP 2] switch to legacy-block log reading and submit the stderr-flood sample")
    st, sw = client.post("/admin/log-mode", {"mode": "legacy-block"})
    check(st == 200 and sw["mode"] == "legacy-block", f"log mode switched to legacy-block (got {st} {sw})")
    health1 = wait_health(client)
    check(health1["pid"] == pid0, f"service PID unchanged after switch ({pid0} == {health1['pid']})")

    st, job_bad = client.post("/jobs", {
        "wav_path": f"{samples_server_path}/{INCIDENT}",
        "label": "INCIDENT-stderr-pipe-JBAD", "verbose": True, "timeout_seconds": 45})
    check(st == 201, f"incident job accepted in legacy mode (got {st})")
    bad_id = job_bad["id"]

    # Wait until the scanner is running and observably stuck.
    runtime_entry = None
    for _ in range(20):
        time.sleep(0.5)
        _, rt = client.get("/admin/runtime")
        runtime_entry = next((a for a in rt["active"] if a["job_id"] == bad_id), None)
        if runtime_entry and pipe_blocked(runtime_entry.get("diag", {})):
            break
    check(runtime_entry is not None, "legacy incident job appears in /admin/runtime")
    if runtime_entry:
        check(runtime_entry["mode"] == "legacy-block", "stuck attempt uses legacy-block pipe")
        check(bool(runtime_entry.get("pipe_inode")), f"stderr pipe inode recorded: {runtime_entry.get('pipe_inode')}")
        diag = runtime_entry.get("diag", {})
        check(pipe_blocked(diag),
              f"scanner blocked in pipe write (wchan={diag.get('wchan')}, fd2={diag.get('fd2')})")
        proc_evidence = write_proc_evidence(evidence, client, health1, job_bad, runtime_entry)
        print(f"  evidence - proc/pipe map: {proc_evidence}")
        attach_note = maybe_strace_attach(strace_bin, runtime_entry["pid"], bad_id, evidence)
        if attach_note:
            print(f"  strace attach note: {attach_note[-240:]}")

    # It must still be running after a few seconds (the block is indefinite).
    time.sleep(4)
    st, job_bad_now = client.get(f"/jobs/{bad_id}")
    check(st == 200 and job_bad_now["status"] == "running",
          f"legacy flood job remains stuck/running (status={job_bad_now.get('status')})")

    # ---- 3. switch to safe file logging; PID stable; new order completes ---
    print("[STEP 3] operator switches log reading to per-job file (no restart)")
    st, sw2 = client.post("/admin/log-mode", {"mode": "file"})
    check(st == 200 and sw2["mode"] == "file", "log mode switched to file")
    health2 = wait_health(client)
    check(health2["pid"] == pid0, f"PID still unchanged after second switch ({pid0} == {health2['pid']})")
    check(health2["log_mode"] == "file", "/health reports file mode")

    print("[STEP 3b] new flood order after switch must complete and log to file")
    st, job_new = client.post("/jobs", {
        "wav_path": f"{samples_server_path}/{INCIDENT}",
        "label": "AFTER-SWITCH-NEW-ORDER", "verbose": True})
    check(st == 201, "new incident order accepted after switch")
    job_new = wait_job(client, job_new["id"], timeout=60)
    new_id = job_new["id"]
    check(job_new["status"] == "done",
          f"post-switch flood job completed (status={job_new['status']}, error={job_new.get('error')})")
    check(job_new["attempts"] == 1, f"new order ran exactly once (attempts={job_new['attempts']})")
    nrep = job_new["report"]
    nc = nrep["clipping"]
    check(nrep["absolute_peak"] == inc_exp["absolute_peak"] == 32768,
          f"new order peak={nrep['absolute_peak']} correct")
    check(nc["at_positive_max_32767"] == 1000 and nc["at_negative_minus_32768"] == 1000,
          f"new order boundary counts +={nc['at_positive_max_32767']} -={nc['at_negative_minus_32768']}")
    st, logs = client.get(f"/jobs/{new_id}/logs?format=json&tail_bytes=4000000")
    check(st == 200 and isinstance(logs, dict) and logs.get("log_size", 0) > 65536,
          f"verbose stderr captured to per-attempt file ({logs.get('log_size')} bytes > 64KiB pipe)")

    # ---- 4. recover the stuck original job under the same id ----------------
    print("[STEP 4] recover stuck original job J-BAD via the sweep (selective)")
    st, sweep = client.post("/admin/recover-stuck")
    check(st == 200, f"sweep endpoint ok (got {st})")
    recovered_ids = [r["job_id"] for r in sweep.get("recovered", [])]
    check(bad_id in recovered_ids, f"sweep recovered exactly the stuck job {bad_id} (recovered={recovered_ids})")
    bad_rec = next(r for r in sweep["recovered"] if r["job_id"] == bad_id)
    check("pipe_blocked" in bad_rec.get("reasons", []), f"sweep reason includes pipe_blocked: {bad_rec.get('reasons')}")
    check(all(h["job_id"] != new_id for h in sweep.get("healthy", [])),
          "healthy/completed new order is not listed for recovery")

    job_bad_fixed = wait_job(client, bad_id, timeout=60)
    check(job_bad_fixed["status"] == "done",
          f"original stuck job now done under same id (status={job_bad_fixed['status']}, error={job_bad_fixed.get('error')})")
    check(job_bad_fixed["attempts"] == 2,
          f"original job has 2 attempts (1 stuck + 1 recovery), got {job_bad_fixed['attempts']}")
    attempts = job_bad_fixed["attempts_list"]
    check(len(attempts) == 2, f"attempt history length=2 (got {len(attempts)})")
    a1, a2 = attempts[0], attempts[1]
    check(a1["attempt_no"] == 1 and a1["status"] == "killed" and a1["mode"] == "legacy-block",
          f"attempt 1 recorded as killed legacy-block (status={a1['status']}, mode={a1['mode']}, kill={a1.get('kill_reason')})")
    check(a2["attempt_no"] == 2 and a2["status"] == "succeeded" and a2["mode"] == "file",
          f"attempt 2 succeeded in file mode (status={a2['status']}, mode={a2['mode']})")

    st, rep1 = client.get(f"/jobs/{bad_id}/report")
    st2, rep2 = client.get(f"/jobs/{bad_id}/report")
    check(st == 200 and st2 == 200, "report endpoint readable twice")
    check(json.dumps(rep1["report"], sort_keys=True) == json.dumps(rep2["report"], sort_keys=True),
          "report is identical on repeated reads (one authoritative report per job id)")
    bc = rep1["report"]["clipping"]
    check(bc["at_limits_total"] == 2000 and bc["at_positive_max_32767"] == 1000
          and bc["at_negative_minus_32768"] == 1000
          and rep1["report"]["absolute_peak"] == 32768,
          "recovered original job carries the correct clipping report (1000/1000, peak 32768)")
    (evidence / f"final-report-{bad_id}.json").write_text(
        json.dumps(rep1, ensure_ascii=False, indent=2), encoding="utf-8")

    # Recover on an already-done job must be a no-op (no redo).
    st, rec_done = client.post(f"/jobs/{bad_id}/recover")
    check(st == 200 and rec_done["action_result"]["action"] == "noop",
          "recover on done job is noop")
    _, job_bad_after = client.get(f"/jobs/{bad_id}")
    check(job_bad_after["attempts"] == 2, "done job attempt count unchanged after noop recover")

    # ---- 5. explicit manual recover endpoint on a second stuck cycle --------
    print("[STEP 5] second stuck cycle: switch back to legacy, manual /recover, switch to file")
    client.post("/admin/log-mode", {"mode": "legacy-block"})
    st, job_man = client.post("/jobs", {
        "wav_path": f"{samples_server_path}/{INCIDENT}",
        "label": "MANUAL-RECOVER-CYCLE", "verbose": True, "timeout_seconds": 30})
    man_id = job_man["id"]
    man_entry = None
    for _ in range(16):
        time.sleep(0.5)
        _, rt = client.get("/admin/runtime")
        man_entry = next((a for a in rt["active"] if a["job_id"] == man_id), None)
        if man_entry and pipe_blocked(man_entry.get("diag", {})):
            break
    check(man_entry is not None and pipe_blocked(man_entry.get("diag", {})),
          f"second legacy job is blocked on the stderr pipe (diag={man_entry and man_entry.get('diag')})")
    write_proc_evidence(evidence, client, wait_health(client), job_man, man_entry)
    st, sw3 = client.post("/admin/log-mode", {"mode": "file"})
    health3 = wait_health(client)
    check(health3["pid"] == pid0, f"PID stable across all switches ({pid0} == {health3['pid']})")
    st, rec_man = client.post(f"/jobs/{man_id}/recover")
    check(st == 200 and rec_man["action_result"]["action"] == "recovery_kicked",
          "manual recover kicks the stuck job")
    job_man_fixed = wait_job(client, man_id, timeout=60)
    check(job_man_fixed["status"] == "done" and job_man_fixed["attempts"] == 2,
          f"manually recovered job done with exactly 2 attempts (status={job_man_fixed['status']}, attempts={job_man_fixed['attempts']})")
    check(job_man_fixed["report"]["clipping"]["at_limits_total"] == 2000,
          "manually recovered report correct")

    # ---- 6. explicit retry of a healthy completed order --------------------
    print("[STEP 6] explicit retry re-runs under the same id and keeps report correct")
    st, retry_resp = client.post(f"/jobs/{clip_id}/retry")
    check(st == 200, f"retry accepted (got {st})")
    job_clip2 = wait_job(client, clip_id, timeout=40)
    check(job_clip2["status"] == "done", "retried clipped job done")
    check(job_clip2["attempts"] == 2, f"attempts advanced to 2 (got {job_clip2['attempts']})")
    check(job_clip2["report"]["clipping"]["at_limits_total"] == 43100,
          "retried report still exactly correct")

    # ---- 7. multipart upload through /docs-style endpoint ------------------
    print("[STEP 7] multipart upload path (the /docs 'Upload File' flow)")
    wav_bytes = (ROOT / "samples" / CLIPPED).read_bytes()
    st, up = client.post_upload("/jobs/upload?label=upload-demo", CLIPPED, wav_bytes,
                                fields={"label": "upload-demo", "verbose": "false"})
    check(st == 201, f"upload accepted (got {st} {str(up)[:200]})")
    up_job = wait_job(client, up["id"], timeout=40)
    check(up_job["status"] == "done"
          and up_job["report"]["clipping"]["at_positive_max_32767"] == 21550,
          "uploaded WAV scanned with exact counts")

    # ---- 8. validation / guards -------------------------------------------
    print("[STEP 8] input validation and path guards")
    st, bad_path = client.post("/jobs", {"wav_path": f"{samples_server_path}/does-not-exist.wav"})
    check(st == 400, f"missing file -> 400 (got {st})")
    st, outside = client.post("/jobs", {"wav_path": "/etc/hostname"})
    check(st in (400, 403), f"path outside allowed roots rejected ({st})")
    st, neg1 = client.post("/jobs", {"wav_path": f"{samples_server_path}/not_a_wav.wav"})
    neg1_job = wait_job(client, neg1["id"], timeout=20)
    check(neg1_job["status"] == "failed" and "not_a_wav" in (neg1_job.get("error") or ""),
          f"text-with-wav-extension fails as not_a_wav (status={neg1_job['status']}, error={neg1_job.get('error')})")
    st, neg2 = client.post("/jobs", {"wav_path": f"{samples_server_path}/pcm_u8_8k_mono.wav"})
    neg2_job = wait_job(client, neg2["id"], timeout=20)
    check(neg2_job["status"] == "failed" and "16-bit" in (neg2_job.get("error") or ""),
          f"8-bit WAV rejected for width (error={neg2_job.get('error')})")
    st, neg3 = client.post("/jobs", {"wav_path": f"{samples_server_path}/stereo_s16_22050.wav"})
    neg3_job = wait_job(client, neg3["id"], timeout=20)
    check(neg3_job["status"] == "failed" and "mono" in (neg3_job.get("error") or ""),
          f"stereo WAV rejected for channels (error={neg3_job.get('error')})")
    st, missing = client.get("/jobs/J-DOESNOTEXIST")
    check(st == 404, f"unknown job -> 404 (got {st})")
    st, events = client.get("/admin/events?limit=50")
    check(st == 200 and isinstance(events, dict) and events["count"] >= 5,
          f"audit event stream populated ({events.get('count')} events)")

    # ---- 9. final listing ---------------------------------------------------
    st, listing = client.get("/jobs?limit=500")
    check(st == 200 and listing["count"] >= 8, f"job list contains the drill orders ({listing['count']})")
    print(f"[e2e] ALL CHECKS PASSED. jobs={listing['count']} service_pid={pid0}")
    summary = {
        "service_pid": pid0,
        "clip_id": clip_id, "clean_id": clean_id,
        "bad_id": bad_id, "new_id": new_id, "man_id": man_id,
        "upload_id": up["id"],
        "evidence_dir": str(evidence),
        "job_count": listing["count"],
    }
    (evidence / "e2e-summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default=os.environ.get("QC_BASE_URL", "http://127.0.0.1:8000"))
    parser.add_argument("--samples-server-path", default=os.environ.get("QC_SAMPLES_SERVER_PATH", "/samples"))
    parser.add_argument("--evidence-dir", default=None)
    parser.add_argument("--strace-bin", default=os.environ.get("STRACE_BIN") or None)
    args = parser.parse_args()
    try:
        run_scenario(args.base_url, args.samples_server_path,
                      evidence_dir=args.evidence_dir, strace_bin=args.strace_bin)
    except Exception as exc:  # noqa: BLE001
        print(f"[e2e] SCENARIO FAILED: {type(exc).__name__}: {exc}", file=__import__("sys").stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
