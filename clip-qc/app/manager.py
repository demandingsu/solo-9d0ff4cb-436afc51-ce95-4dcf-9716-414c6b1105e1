"""Job orchestration: spawn scanner subprocesses, supervise attempts, recover
stuck jobs, and switch the stderr log pipeline at runtime without restarting.

Concurrency model
----------------
* Every submitted job has one chain thread (`_chain`) that runs attempts one
  after another under the job's original id.
* Each attempt owns one scanner `subprocess.Popen` plus, depending on mode,
  a stderr file handle / drain thread / watchdog timer.
* `request_recovery()` kills the active scanner of a stuck job; the chain then
  records the failed attempt and starts the next attempt with the **current**
  log mode. The job id and the single authoritative report row are unchanged.
* Switching log mode only affects attempts started after the switch; already
  running children keep their existing pipes/files.
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import LOG_MODES, MODE_FILE, MODE_LEGACY_BLOCK, MODE_PIPE_DRAIN, __version__
from .config import Settings
from .package_ingest import (
    PackageRejected,
    ValidatedPackage,
    cleanup_staging,
    spool_upload,
    validate_package_zip,
)
from .storage import Storage, utc_now_iso

# Scanner error codes that are deterministic and must not be retried.
NON_RETRYABLE_CODES = {
    "file_not_found", "not_a_wav", "unsupported_format", "decode_error",
}


def new_job_id() -> str:
    return "J-" + uuid.uuid4().hex[:12].upper()


def new_package_id() -> str:
    return "P-" + uuid.uuid4().hex[:12].upper()


def read_proc_diag(pid: int) -> dict[str, Any]:
    """Best-effort /proc diagnostics for a scanner process."""
    info: dict[str, Any] = {"pid": pid}
    try:
        for line in Path(f"/proc/{pid}/status").read_text().splitlines():
            if line.startswith("State:"):
                parts = line.split()
                info["state"] = parts[1] if len(parts) > 1 else None
            elif line.startswith("PPid:"):
                parts = line.split()
                info["ppid"] = int(parts[1]) if len(parts) > 1 else None
    except OSError as exc:
        info["status_error"] = str(exc)
    try:
        info["wchan"] = Path(f"/proc/{pid}/wchan").read_text().strip() or None
    except OSError as exc:
        info["wchan_error"] = str(exc)
    try:
        info["fd2"] = os.readlink(f"/proc/{pid}/fd/2")
    except OSError as exc:
        info["fd2_error"] = str(exc)
    return info


def diag_is_pipe_blocked(diag: dict[str, Any]) -> bool:
    """True when a scanner is asleep inside a write to its stderr pipe.

    Observed on Linux 6.8: /proc/<pid>/wchan is ``pipe_write`` (older kernels
    often resolve the wait point as ``pipe_wait``), and fd 2 links to
    ``pipe:[inode]``.
    """
    wchan = (diag.get("wchan") or "")
    fd2 = diag.get("fd2") or ""
    return "pipe" in wchan and fd2.startswith("pipe:")


def read_process_rss_bytes() -> int:
    """Resident set size of the current (API) process in bytes from /proc."""
    try:
        for line in Path("/proc/self/status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                parts = line.split()
                return int(parts[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return 0


@dataclass
class ActiveAttempt:
    job_id: str
    attempt_no: int
    mode: str
    proc: subprocess.Popen[bytes]
    log_path: Path
    log_fh: Any = None
    drain_thread: threading.Thread | None = None
    timer: threading.Timer | None = None
    pipe_inode: int | None = None
    started_at: float = field(default_factory=time.time)
    kill_reason: str | None = None
    stderr_bytes: int = 0


@dataclass
class AttemptOutcome:
    status: str  # succeeded | failed | killed
    retryable: bool
    report: dict[str, Any] | None = None
    error: str | None = None
    kill_reason: str | None = None
    returncode: int | None = None
    pid: int | None = None
    pipe_inode: str | None = None
    stderr_path: str | None = None
    stderr_bytes: int = 0
    stdout_bytes: int = 0


class JobManager:
    def __init__(self, db: Storage, settings: Settings):
        self.db = db
        self.settings = settings
        # Runtime log pipeline. Baseline comes from QC_LOG_MODE (deployment
        # config); admin switches mutate this in memory and are audited. A
        # process restart (e.g. image rollback) returns to the configured
        # baseline, while reports in the database are untouched.
        self.mode = settings.default_log_mode
        self.release = settings.release
        self.started_at = time.time()

        self._active: dict[str, ActiveAttempt] = {}
        self._active_lock = threading.RLock()
        self._chain_threads: dict[str, threading.Thread] = {}
        self._chain_meta_lock = threading.RLock()
        self._recover_flags: set[str] = set()
        self._stop = threading.Event()
        # One package validation at a time keeps the streaming spool and the
        # staging tree deterministic; scanner concurrency itself is unchanged.
        self._package_lock = threading.RLock()

    # ------------------------------------------------------------- lifecycle
    def start(self) -> None:
        self.db.set_kv("log_mode_baseline", self.settings.default_log_mode)
        self.db.set_kv("release", self.release)
        self.db.add_event("service_started", {
            "pid": os.getpid(), "release": self.release,
            "log_mode_baseline": self.settings.default_log_mode,
            "version": __version__,
        })
        if self.settings.recover_on_start:
            self._recover_orphans()

    def shutdown(self) -> None:
        self._stop.set()
        with self._active_lock:
            actives = list(self._active.values())
        for active in actives:
            active.kill_reason = "shutdown"
            try:
                if active.proc.poll() is None:
                    active.proc.kill()
            except ProcessLookupError:
                pass

    def _recover_orphans(self) -> None:
        """Re-queue jobs left running by a previous process lifetime."""
        for job in self.db.list_jobs(statuses=("queued", "running")):
            jid = job["id"]
            interrupted = self.db.mark_open_attempts_interrupted(jid)
            self.db.update_job(
                jid,
                status="queued",
                error=f"interrupted by service restart ({interrupted} open attempt(s)); re-queued under same id",
            )
            self.db.add_event("startup_recovery",
                              {"interrupted_attempts": interrupted}, jid)
            self._spawn_chain(jid)

    # ------------------------------------------------------------ submission
    def submit_path(self, *, wav_path: Path, label: str | None,
                    verbose: bool, timeout_seconds: float | None) -> str:
        job_id = new_job_id()
        self.settings.job_dir(job_id).mkdir(parents=True, exist_ok=True)
        self.db.insert_job(
            job_id=job_id, label=label,
            source_path=str(wav_path), stored_path=str(wav_path),
            verbose=verbose, timeout_seconds=timeout_seconds,
            release=self.release,
        )
        self._spawn_chain(job_id)
        return job_id

    def submit_upload(self, *, filename: str, data: bytes, label: str | None,
                       verbose: bool, timeout_seconds: float | None) -> str:
        job_id = new_job_id()
        job_dir = self.settings.job_dir(job_id)
        job_dir.mkdir(parents=True, exist_ok=True)
        stored = job_dir / "input.wav"
        stored.write_bytes(data)
        self.db.insert_job(
            job_id=job_id, label=label or filename,
            source_path=filename, stored_path=str(stored),
            verbose=verbose, timeout_seconds=timeout_seconds,
            release=self.release,
        )
        self.db.add_event("upload_saved", {"filename": filename, "bytes": len(data)}, job_id)
        self._spawn_chain(job_id)
        return job_id

    # ------------------------------------------------------- package intake
    def submit_package(self, *, fileobj, filename: str | None,
                       label: str | None, verbose: bool,
                       timeout_seconds: float | None) -> dict[str, Any]:
        """Stream a ZIP package through validation, then open one job per WAV.

        Runs entirely inside the request's worker thread.  Rejected packages
        leave no jobs, no staging files and no scanner subprocesses: the
        rejection is recorded on the ``packages`` row and audited, and the
        :class:`PackageRejected` is re-raised for the route to translate into
        an HTTP 422.
        """
        with self._package_lock:
            package_id = new_package_id()
            staging_dir = self.settings.package_staging_root() / package_id
            staging_dir.mkdir(parents=True, exist_ok=True)
            zip_path = staging_dir / "upload.zip"

            try:
                zip_bytes = spool_upload(
                    fileobj, zip_path, max_bytes=self.settings.package_max_bytes,
                )
            except PackageRejected as exc:
                self._record_rejected_package(package_id, filename, zip_path, exc)
                cleanup_staging(staging_dir)
                raise

            # Structural + per-entry WAV validation. Nothing is turned into a
            # job until this returns successfully.
            try:
                validated = validate_package_zip(
                    zip_path, staging_dir / "extracted",
                    max_entries=self.settings.package_max_entries,
                    max_total_bytes=self.settings.package_max_bytes,
                )
            except PackageRejected as exc:
                self._record_rejected_package(package_id, filename, zip_path, exc)
                cleanup_staging(staging_dir)
                raise

            return self._accept_package(
                package_id=package_id, validated=validated, filename=filename,
                label=label, verbose=verbose, timeout_seconds=timeout_seconds,
                zip_bytes=zip_bytes, staging_dir=staging_dir,
            )

    def _accept_package(self, *, package_id: str, validated: ValidatedPackage,
                        filename: str | None, label: str | None, verbose: bool,
                        timeout_seconds: float | None, zip_bytes: int,
                        staging_dir: Path) -> dict[str, Any]:
        entries_out: list[dict[str, Any]] = []
        created: list[tuple[str, Path]] = []
        try:
            self.db.insert_package(
                package_id=package_id, original_filename=filename,
                zip_bytes=zip_bytes, status="accepted",
                entry_count=len(validated.entries),
            )
            for member in validated.entries:
                job_id = new_job_id()
                job_dir = self.settings.job_dir(job_id)
                job_dir.mkdir(parents=True, exist_ok=True)
                stored = job_dir / "input.wav"
                self._link_or_copy(member.staged_path, stored)
                created.append((job_id, stored))

                member_label = f"{package_id}/{member.name}"
                if label:
                    member_label = f"{label}:{member.name}"
                self.db.insert_job(
                    job_id=job_id, label=member_label,
                    source_path=f"{filename or 'package.zip'}::{member.name}",
                    stored_path=str(stored), verbose=verbose,
                    timeout_seconds=timeout_seconds, release=self.release,
                )
                self.db.insert_package_entry(
                    package_id=package_id, position=member.position,
                    name=member.name, job_id=job_id,
                    sample_rate_hz=member.wav.sample_rate,
                    declared_frames=member.wav.declared_frames,
                    actual_frames=member.wav.actual_frames,
                    data_bytes=member.wav.actual_data_bytes,
                )
                entries_out.append({
                    "name": member.name,
                    "job_id": job_id,
                    "position": member.position,
                    "sample_rate_hz": member.wav.sample_rate,
                    "declared_frames": member.wav.declared_frames,
                    "actual_frames": member.wav.actual_frames,
                })

            # Only now, after every row and file exists, may scanners start.
            for job_id, _ in created:
                self._spawn_chain(job_id)

            self.db.add_event("package_accepted", {
                "package_id": package_id, "filename": filename,
                "zip_bytes": zip_bytes, "entries": len(entries_out),
                "job_ids": [item["job_id"] for item in entries_out],
            })
        except Exception:
            # Defensive rollback: no half-created package may trigger scans.
            for job_id, stored in created:
                try:
                    stored.unlink(missing_ok=True)
                except OSError:
                    pass
                try:
                    self.settings.job_dir(job_id).rmdir()
                except OSError:
                    pass
            cleanup_staging(staging_dir)
            raise
        finally:
            # Staging WAVs are hard-linked/copied into job dirs; the upload
            # copy and extraction tree are not needed once accepted.
            cleanup_staging(staging_dir)

        return {
            "package_id": package_id,
            "status": "accepted",
            "filename": filename,
            "zip_bytes": zip_bytes,
            "entry_count": len(entries_out),
            "entries": entries_out,
        }

    def _record_rejected_package(self, package_id: str, filename: str | None,
                                 zip_path: Path, exc: PackageRejected) -> None:
        zip_bytes = zip_path.stat().st_size if zip_path.exists() else 0
        self.db.insert_package(
            package_id=package_id, original_filename=filename,
            zip_bytes=zip_bytes, status="rejected",
            reject_scope=exc.scope, reject_reason=exc.reason,
            reject_message=exc.message, reject_entry=exc.entry,
            reject_details=exc.details,
        )
        self.db.add_event("package_rejected", {
            "package_id": package_id, "filename": filename,
            "scope": exc.scope, "reason": exc.reason,
            "entry": exc.entry, "message": exc.message,
            "details": exc.details,
        })

    @staticmethod
    def _link_or_copy(source: Path, dest: Path) -> None:
        """Hard-link the staged member into the job dir; fall back to a copy.

        Hard links cost no extra disk and no resident memory; the fallback
        keeps the flow working across filesystems.
        """
        try:
            os.link(source, dest)
        except OSError:
            with open(source, "rb") as src, open(dest, "wb") as dst:
                while True:
                    chunk = src.read(1 << 20)
                    if not chunk:
                        break
                    dst.write(chunk)

    # ----------------------------------------------------------- mode switch
    def switch_log_mode(self, mode: str) -> dict[str, Any]:
        if mode not in ("file", "pipe-drain", "legacy-block"):
            raise ValueError(f"unknown log mode: {mode}")
        previous = self.mode
        self.mode = mode
        self.db.set_kv("log_mode_last_runtime", mode)
        self.db.add_event("log_mode_switch", {
            "pid": os.getpid(), "from": previous, "to": mode,
            "note": "applies to attempts started after the switch; running children keep their pipeline",
        })
        return {"pid": os.getpid(), "previous_mode": previous, "mode": mode,
                "changed": previous != mode}

    # ------------------------------------------------------------- recovery
    def recover(self, job_id: str, reason: str = "operator_recover") -> dict[str, Any]:
        job = self.db.get_job(job_id)
        if job is None:
            raise KeyError(job_id)
        if job["status"] == "done":
            return {"job_id": job_id, "action": "noop",
                    "reason": "already_done", "attempts": job["attempts"]}
        self._kick(job_id, reason)
        return {"job_id": job_id, "action": "recovery_kicked",
                "reason": reason, "status": job["status"]}

    def retry(self, job_id: str) -> dict[str, Any]:
        job = self.db.get_job(job_id)
        if job is None:
            raise KeyError(job_id)
        if job["status"] in ("done", "failed", "cancelled"):
            self.db.update_job(job_id, status="queued", error=None,
                               finished_at=None)
        self._kick(job_id, "operator_retry")
        return {"job_id": job_id, "action": "retry_kicked", "attempts": job["attempts"]}

    def _kick(self, job_id: str, reason: str) -> None:
        """Ask the chain to start another attempt; kill a blocked child if any."""
        self._recover_flags.add(job_id)
        with self._active_lock:
            active = self._active.get(job_id)
        if active is not None and active.proc.poll() is None:
            active.kill_reason = reason
            try:
                active.proc.kill()
            except ProcessLookupError:
                pass
            self.db.add_event("attempt_kill",
                              {"attempt_no": active.attempt_no, "pid": active.proc.pid,
                               "mode": active.mode, "reason": reason}, job_id)
        else:
            self._spawn_chain(job_id)

    def recover_stuck_sweep(self) -> dict[str, Any]:
        """Recover only jobs whose scanner is observably blocked on a log pipe.

        Healthy running scanners (file mode, or a draining pipe) are left alone.
        """
        recovered: list[dict[str, Any]] = []
        healthy: list[dict[str, Any]] = []
        with self._active_lock:
            actives = list(self._active.values())
        for active in actives:
            diag = read_proc_diag(active.proc.pid) if active.proc.poll() is None else {}
            pipe_blocked = (
                active.mode == MODE_LEGACY_BLOCK
                and diag_is_pipe_blocked(diag)
            )
            age = time.time() - active.started_at
            timeout = self.db.get_job(active.job_id)["timeout_seconds"] or self.settings.job_timeout_seconds
            timeout_expired = age > float(timeout) + 2
            if pipe_blocked or timeout_expired:
                self.recover(active.job_id, reason="stuck_sweep")
                recovered.append({"job_id": active.job_id,
                                  "attempt_no": active.attempt_no,
                                  "pid": active.proc.pid, "diag": diag,
                                  "reasons": [r for r, ok in (("pipe_blocked", pipe_blocked),
                                                              ("timeout_expired", timeout_expired)) if ok]})
            else:
                healthy.append({"job_id": active.job_id,
                                "attempt_no": active.attempt_no,
                                "pid": active.proc.pid, "diag": diag,
                                "age_seconds": round(age, 2)})
        self.db.add_event("stuck_sweep", {"recovered": recovered, "healthy": healthy})
        return {"recovered": recovered, "healthy": healthy}

    # ------------------------------------------------------------- runtime
    def runtime_info(self) -> dict[str, Any]:
        with self._active_lock:
            actives = list(self._active.values())
        active_info = []
        for active in actives:
            pid = active.proc.pid
            diag = read_proc_diag(pid) if pid else {}
            active_info.append({
                "job_id": active.job_id,
                "attempt_no": active.attempt_no,
                "mode": active.mode,
                "pid": pid,
                "pipe_inode": str(active.pipe_inode) if active.pipe_inode else None,
                "stderr_target": diag.get("fd2"),
                "started_at": utc_now_iso(),
                "age_seconds": round(time.time() - active.started_at, 2),
                "kill_reason": active.kill_reason,
                "stderr_bytes_so_far": active.stderr_bytes,
                "diag": diag,
                "log_path": str(active.log_path),
            })
        return {
            "pid": os.getpid(),
            "version": __version__,
            "release": self.release,
            "log_mode": self.mode,
            "log_mode_baseline": self.settings.default_log_mode,
            "uptime_seconds": round(time.time() - self.started_at, 1),
            "active_jobs": len(actives),
            "active": active_info,
            "data_dir": str(self.settings.data_dir),
            "rss_bytes": read_process_rss_bytes(),
        }

    def active_snapshot(self, job_id: str) -> dict[str, Any] | None:
        with self._active_lock:
            active = self._active.get(job_id)
            if active is None:
                return None
            pid = active.proc.pid
            return {
                "attempt_no": active.attempt_no,
                "mode": active.mode,
                "pid": pid,
                "pipe_inode": str(active.pipe_inode) if active.pipe_inode else None,
                "age_seconds": round(time.time() - active.started_at, 2),
                "kill_reason": active.kill_reason,
                "diag": read_proc_diag(pid) if pid else {},
                "log_path": str(active.log_path),
            }

    # -------------------------------------------------------------- chains
    def _job_lock_holder(self, job_id: str) -> threading.Lock:
        # Per-job spawn serialization; kept simple via the meta lock.
        with self._chain_meta_lock:
            lock = getattr(self, f"_lock_{job_id}", None)
            if lock is None:
                lock = threading.Lock()
                setattr(self, f"_lock_{job_id}", lock)
            return lock

    def _spawn_chain(self, job_id: str) -> None:
        with self._chain_meta_lock:
            thread = self._chain_threads.get(job_id)
            if thread is not None and thread.is_alive():
                return
            thread = threading.Thread(target=self._chain, args=(job_id,),
                                       name=f"chain-{job_id}", daemon=True)
            self._chain_threads[job_id] = thread
            thread.start()

    def _chain(self, job_id: str) -> None:
        try:
            while not self._stop.is_set():
                job = self.db.get_job(job_id)
                if job is None or job["status"] in ("done", "cancelled"):
                    return

                mode = self.mode  # each attempt picks up the current switch
                attempt_no = self.db.start_attempt(job_id, mode=mode)
                self.db.update_job(job_id, last_log_mode=mode, error=None)
                outcome = self._execute_attempt(job, attempt_no, mode)

                self.db.finish_attempt(
                    attempt_no,
                    job_id=job_id,
                    status=outcome.status,
                    returncode=outcome.returncode,
                    stderr_path=outcome.stderr_path,
                    stderr_bytes=outcome.stderr_bytes,
                    stdout_bytes=outcome.stdout_bytes,
                    kill_reason=outcome.kill_reason,
                    error=outcome.error,
                )

                if outcome.status == "succeeded" and outcome.report is not None:
                    self.db.save_report(job_id, attempt_no, outcome.report)
                    self.db.update_job(
                        job_id, status="done", finished_at=utc_now_iso(),
                        last_pid=outcome.pid, error=None,
                    )
                    self.db.add_event(
                        "report_ready",
                        {"attempt_no": attempt_no,
                         "absolute_peak": outcome.report.get("absolute_peak"),
                         "clipped_total": outcome.report.get("clipping", {}).get("at_limits_total")},
                        job_id,
                    )
                    return

                # Unsuccessful attempt.
                job = self.db.get_job(job_id)
                flags = self._recover_flags
                recovery_requested = job_id in flags
                flags.discard(job_id)

                attempts_used = job["attempts"] if job else attempt_no
                if recovery_requested or (outcome.retryable and attempts_used < self.settings.max_attempts):
                    if attempts_used >= self.settings.max_attempts:
                        self._mark_failed(job_id, outcome.error, attempt_no)
                        return
                    self.db.add_event("attempt_retry", {
                        "attempt_no": attempt_no, "next_attempt": attempt_no + 1,
                        "mode_now": self.mode, "reason": outcome.error,
                        "recovery_requested": recovery_requested,
                    }, job_id)
                    self.db.update_job(job_id, status="queued")
                    time.sleep(0.3)
                    continue

                self._mark_failed(job_id, outcome.error, attempt_no)
                return
        except Exception as exc:  # noqa: BLE001 - chain must not die silently
            self.db.add_event("chain_crash", {"error": f"{type(exc).__name__}: {exc}"}, job_id)
            self._mark_failed(job_id, f"chain crash: {type(exc).__name__}: {exc}", None)

    def _mark_failed(self, job_id: str, error: str | None, attempt_no: int | None) -> None:
        self.db.update_job(job_id, status="failed", finished_at=utc_now_iso(), error=error)
        self.db.add_event("job_failed", {"attempt_no": attempt_no, "error": error}, job_id)

    # ------------------------------------------------------------ one run
    def _execute_attempt(self, job: dict[str, Any], attempt_no: int, mode: str) -> AttemptOutcome:
        job_id = job["id"]
        wav = job.get("stored_path") or job.get("source_path")
        if not wav or not Path(wav).is_file():
            return AttemptOutcome(
                status="failed", retryable=False,
                error=f"file_not_found: {wav}",
            )

        job_dir = self.settings.job_dir(job_id)
        job_dir.mkdir(parents=True, exist_ok=True)
        log_path = job_dir / f"attempt-{attempt_no:03d}.stderr.log"
        stdout_path = job_dir / f"attempt-{attempt_no:03d}.stdout.json"

        cmd = [self.settings.python_executable(), "-I",
               str(self.settings.scanner_path), str(wav)]
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        if job.get("verbose"):
            env["QC_SCANNER_VERBOSE"] = "1"
        else:
            env.pop("QC_SCANNER_VERBOSE", None)

        popen_kwargs: dict[str, Any] = {
            "stdout": subprocess.PIPE,
            "env": env,
            "cwd": str(self.settings.project_root),
        }
        log_fh = None
        if mode == MODE_FILE:
            log_fh = open(log_path, "wb")
            popen_kwargs["stderr"] = log_fh
        else:
            # pipe-drain and legacy-block both give us a pipe on fd 2.
            popen_kwargs["stderr"] = subprocess.PIPE

        try:
            proc = subprocess.Popen(cmd, **popen_kwargs)
        except OSError as exc:
            if log_fh is not None:
                log_fh.close()
            return AttemptOutcome(status="failed", retryable=True,
                                  error=f"spawn_failed: {exc}")

        pipe_inode: int | None = None
        if mode != MODE_FILE and proc.stderr is not None:
            try:
                pipe_inode = os.fstat(proc.stderr.fileno()).st_ino
            except OSError:
                pipe_inode = None
        self.db.attach_attempt_process(job_id, attempt_no, proc.pid,
                                       str(pipe_inode) if pipe_inode else None)

        active = ActiveAttempt(
            job_id=job_id, attempt_no=attempt_no, mode=mode, proc=proc,
            log_path=log_path, log_fh=log_fh, pipe_inode=pipe_inode,
        )
        with self._active_lock:
            self._active[job_id] = active

        timeout = float(job.get("timeout_seconds") or self.settings.job_timeout_seconds)

        def _watchdog() -> None:
            current = self._active.get(job_id)
            if (current is not None and current.attempt_no == attempt_no
                    and current.proc.poll() is None):
                current.kill_reason = "timeout"
                try:
                    current.proc.kill()
                except ProcessLookupError:
                    pass

        timer = threading.Timer(timeout, _watchdog)
        timer.daemon = True
        timer.start()
        active.timer = timer

        drain_thread: threading.Thread | None = None
        if mode == MODE_PIPE_DRAIN and proc.stderr is not None and log_fh is not None:
            def _pump() -> None:
                try:
                    while True:
                        chunk = proc.stderr.read(65536)
                        if not chunk:
                            break
                        log_fh.write(chunk)
                        log_fh.flush()
                except (OSError, ValueError):
                    pass
                finally:
                    try:
                        log_fh.close()
                    except OSError:
                        pass

            drain_thread = threading.Thread(target=_pump, name=f"stderr-drain-{job_id}",
                                             daemon=True)
            drain_thread.start()
            active.drain_thread = drain_thread

        # Read stdout first. The scanner contract says stdout carries only the
        # final JSON, so it is tiny and never blocks. In legacy-block mode
        # stderr is NOT drained here: that is the deliberately unsafe ordering
        # that reproduces the pipe-full deadlock for verbose floods.
        try:
            stdout_bytes = proc.stdout.read() if proc.stdout is not None else b""
            returncode = proc.wait()
        finally:
            timer.cancel()

        stderr_bytes = 0
        if mode == MODE_LEGACY_BLOCK and proc.stderr is not None:
            try:
                err_bytes = proc.stderr.read()
            except OSError:
                err_bytes = b""
            stderr_bytes = len(err_bytes)
            active.stderr_bytes = stderr_bytes
            try:
                log_path.write_bytes(err_bytes)
            except OSError:
                pass
        elif mode == MODE_PIPE_DRAIN:
            if drain_thread is not None:
                drain_thread.join(timeout=5)
            if log_fh is not None and not log_fh.closed:
                log_fh.close()
            try:
                stderr_bytes = log_path.stat().st_size
            except OSError:
                stderr_bytes = 0
            active.stderr_bytes = stderr_bytes
        else:  # MODE_FILE
            if log_fh is not None:
                log_fh.close()
            try:
                stderr_bytes = log_path.stat().st_size
            except OSError:
                stderr_bytes = 0
            active.stderr_bytes = stderr_bytes

        try:
            stdout_path.write_bytes(stdout_bytes)
        except OSError:
            pass

        with self._active_lock:
            if self._active.get(job_id) is active:
                self._active.pop(job_id, None)

        base = AttemptOutcome(
            status="failed", retryable=False, returncode=returncode, pid=proc.pid,
            pipe_inode=str(pipe_inode) if pipe_inode else None,
            stderr_path=str(log_path), stderr_bytes=stderr_bytes,
            stdout_bytes=len(stdout_bytes),
        )

        kill_reason = active.kill_reason
        if kill_reason in ("timeout", "operator_recover", "stuck_sweep", "shutdown") or returncode == -9:
            base.status = "killed"
            base.retryable = True
            base.kill_reason = kill_reason or "SIGKILL"
            base.error = (f"scanner killed ({kill_reason or 'SIGKILL'}), rc={returncode}; "
                          f"mode={mode}, stderr_bytes={stderr_bytes}, pipe_inode={pipe_inode}")
            return base

        if returncode != 0:
            parsed = _parse_json(stdout_bytes)
            err = (parsed or {}).get("error") if isinstance(parsed, dict) else None
            code = (err or {}).get("code", "scanner_nonzero")
            message = (err or {}).get("message") or _stderr_tail(log_path) or f"scanner exit {returncode}"
            base.status = "failed"
            base.retryable = code not in NON_RETRYABLE_CODES
            base.error = f"{code}: {message}"
            return base

        report = _parse_json(stdout_bytes)
        if not isinstance(report, dict) or not report.get("ok"):
            base.status = "failed"
            base.retryable = True
            base.error = f"scanner returned no valid JSON report (stdout {len(stdout_bytes)} bytes)"
            return base

        base.status = "succeeded"
        base.retryable = False
        base.report = report
        base.error = None
        return base


def _parse_json(data: bytes) -> Any:
    try:
        return json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None


def _stderr_tail(log_path: Path, limit: int = 1200) -> str:
    try:
        return log_path.read_bytes()[-limit:].decode("utf-8", errors="replace").strip()
    except OSError:
        return ""
