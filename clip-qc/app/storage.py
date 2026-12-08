"""SQLite persistence for jobs, attempts, reports and audit events.

The schema is additive and stable across releases so that a rollback of the
API image against the same data volume can still read every existing report.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    label TEXT,
    source_path TEXT,
    stored_path TEXT,
    sha256 TEXT,
    status TEXT NOT NULL DEFAULT 'queued',
    attempts INTEGER NOT NULL DEFAULT 0,
    verbose INTEGER NOT NULL DEFAULT 0,
    timeout_seconds REAL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    error TEXT,
    last_pid INTEGER,
    last_log_mode TEXT,
    release TEXT
);

CREATE TABLE IF NOT EXISTS attempts (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    attempt_no INTEGER NOT NULL,
    mode TEXT,
    pid INTEGER,
    pipe_inode TEXT,
    started_at TEXT,
    finished_at TEXT,
    status TEXT NOT NULL DEFAULT 'running',
    returncode INTEGER,
    stderr_path TEXT,
    stderr_bytes INTEGER DEFAULT 0,
    stdout_bytes INTEGER DEFAULT 0,
    kill_reason TEXT,
    error TEXT
);

CREATE INDEX IF NOT EXISTS idx_attempts_job ON attempts(job_id, attempt_no);

CREATE TABLE IF NOT EXISTS reports (
    job_id TEXT PRIMARY KEY REFERENCES jobs(id) ON DELETE CASCADE,
    attempt_seq INTEGER,
    report_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    job_id TEXT,
    kind TEXT NOT NULL,
    detail TEXT
);

CREATE TABLE IF NOT EXISTS kv (
    k TEXT PRIMARY KEY,
    v TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS packages (
    id TEXT PRIMARY KEY,
    original_filename TEXT,
    status TEXT NOT NULL,             -- accepted | rejected
    entry_count INTEGER NOT NULL DEFAULT 0,
    zip_bytes INTEGER,
    reject_scope TEXT,                -- package | entry (only when rejected)
    reject_reason TEXT,
    reject_message TEXT,
    reject_entry TEXT,
    reject_details TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS package_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    package_id TEXT NOT NULL REFERENCES packages(id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    name TEXT NOT NULL,
    job_id TEXT,
    sample_rate_hz INTEGER,
    declared_frames INTEGER,
    actual_frames INTEGER,
    data_bytes INTEGER,
    created_at TEXT NOT NULL,
    UNIQUE(package_id, name)
);

CREATE INDEX IF NOT EXISTS idx_pkg_entries_pkg ON package_entries(package_id);
"""


class Storage:
    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self.db_path), check_same_thread=False, isolation_level=None
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.executescript(SCHEMA)
        self._conn.execute("PRAGMA user_version=1")

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ------------------------------------------------------------------ kv
    def get_kv(self, key: str) -> str | None:
        with self._lock:
            row = self._conn.execute("SELECT v FROM kv WHERE k=?", (key,)).fetchone()
            return row["v"] if row else None

    def set_kv(self, key: str, value: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO kv(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                (key, value),
            )

    # --------------------------------------------------------------- events
    def add_event(self, kind: str, detail: Any = None, job_id: str | None = None) -> None:
        detail_text = detail if isinstance(detail, str) else json.dumps(detail, ensure_ascii=False)
        with self._lock:
            self._conn.execute(
                "INSERT INTO events(ts, job_id, kind, detail) VALUES(?,?,?,?)",
                (utc_now_iso(), job_id, kind, detail_text),
            )

    def list_events(self, job_id: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        with self._lock:
            if job_id:
                rows = self._conn.execute(
                    "SELECT * FROM events WHERE job_id=? ORDER BY id DESC LIMIT ?",
                    (job_id, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,)
                ).fetchall()
            return [dict(r) for r in rows]

    # ---------------------------------------------------------------- jobs
    def insert_job(
        self,
        *,
        job_id: str,
        label: str | None,
        source_path: str | None,
        stored_path: str | None,
        verbose: bool,
        timeout_seconds: float | None,
        release: str,
    ) -> dict[str, Any]:
        now = utc_now_iso()
        with self._lock:
            self._conn.execute(
                """INSERT INTO jobs(id,label,source_path,stored_path,status,attempts,verbose,
                                    timeout_seconds,created_at,updated_at,release)
                   VALUES(?,?,?,?, 'queued', 0, ?, ?, ?, ?, ?)""",
                (
                    job_id, label, source_path, stored_path,
                    1 if verbose else 0, timeout_seconds, now, now, release,
                ),
            )
        self.add_event("job_created", {"label": label, "verbose": verbose,
                                       "timeout_seconds": timeout_seconds}, job_id)
        return self.get_job(job_id)  # type: ignore[return-value]

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            return dict(row) if row else None

    def list_jobs(self, statuses: Iterable[str] | None = None, limit: int = 500) -> list[dict[str, Any]]:
        with self._lock:
            if statuses:
                qmarks = ",".join("?" for _ in statuses)
                rows = self._conn.execute(
                    f"SELECT * FROM jobs WHERE status IN ({qmarks}) ORDER BY created_at DESC LIMIT ?",
                    (*statuses, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM jobs ORDER BY created_at DESC LIMIT ?", (limit,)
                ).fetchall()
            return [dict(r) for r in rows]

    def update_job(self, job_id: str, **fields: Any) -> None:
        if not fields:
            return
        fields["updated_at"] = utc_now_iso()
        cols = ", ".join(f"{k}=?" for k in fields)
        values = list(fields.values()) + [job_id]
        with self._lock:
            self._conn.execute(f"UPDATE jobs SET {cols} WHERE id=?", values)

    # ------------------------------------------------------------- attempts
    def start_attempt(self, job_id: str, mode: str, pid: int | None = None,
                      pipe_inode: str | None = None) -> int:
        """Create the next attempt row and bump jobs.attempts; return attempt_no."""
        now = utc_now_iso()
        with self._lock:
            row = self._conn.execute(
                "SELECT COALESCE(MAX(attempt_no),0)+1 AS n FROM attempts WHERE job_id=?",
                (job_id,),
            ).fetchone()
            attempt_no = int(row["n"])
            self._conn.execute(
                """INSERT INTO attempts(job_id, attempt_no, mode, pid, pipe_inode,
                                        started_at, status)
                   VALUES(?,?,?,?,?,?, 'running')""",
                (job_id, attempt_no, mode, pid, pipe_inode, now),
            )
            self._conn.execute(
                "UPDATE jobs SET attempts=?, status='running', started_at=?, updated_at=? WHERE id=?",
                (attempt_no, now, now, job_id),
            )
            return attempt_no

    def attach_attempt_process(self, job_id: str, attempt_no: int, pid: int,
                               pipe_inode: str | None) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE attempts SET pid=?, pipe_inode=? WHERE job_id=? AND attempt_no=?",
                (pid, pipe_inode, job_id, attempt_no),
            )
            self._conn.execute(
                "UPDATE jobs SET last_pid=? WHERE id=?", (pid, job_id)
            )

    def finish_attempt(self, seq_or_no: int, *, job_id: str, status: str,
                       returncode: int | None = None, stderr_path: str | None = None,
                       stderr_bytes: int = 0, stdout_bytes: int = 0,
                       kill_reason: str | None = None, error: str | None = None) -> None:
        now = utc_now_iso()
        with self._lock:
            self._conn.execute(
                """UPDATE attempts SET finished_at=?, status=?, returncode=?,
                       stderr_path=?, stderr_bytes=?, stdout_bytes=?, kill_reason=?, error=?
                   WHERE job_id=? AND attempt_no=?""",
                (now, status, returncode, stderr_path, stderr_bytes, stdout_bytes,
                 kill_reason, error, job_id, seq_or_no),
            )

    def list_attempts(self, job_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM attempts WHERE job_id=? ORDER BY attempt_no ASC", (job_id,)
            ).fetchall()
            return [dict(r) for r in rows]

    def get_attempt(self, job_id: str, attempt_no: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM attempts WHERE job_id=? AND attempt_no=?", (job_id, attempt_no)
            ).fetchone()
            return dict(row) if row else None

    def mark_open_attempts_interrupted(self, job_id: str) -> int:
        now = utc_now_iso()
        with self._lock:
            cur = self._conn.execute(
                "UPDATE attempts SET finished_at=?, status='interrupted', error=COALESCE(error,'service restart') "
                "WHERE job_id=? AND status='running'",
                (now, job_id),
            )
            return cur.rowcount

    # -------------------------------------------------------------- reports
    def save_report(self, job_id: str, attempt_no: int, report: dict[str, Any]) -> None:
        now = utc_now_iso()
        text = json.dumps(report, ensure_ascii=False, sort_keys=True)
        with self._lock:
            self._conn.execute(
                """INSERT INTO reports(job_id, attempt_seq, report_json, created_at, updated_at)
                   VALUES(?,?,?,?,?)
                   ON CONFLICT(job_id) DO UPDATE SET
                       attempt_seq=excluded.attempt_seq,
                       report_json=excluded.report_json,
                       updated_at=excluded.updated_at""",
                (job_id, attempt_no, text, now, now),
            )

    def get_report(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM reports WHERE job_id=?", (job_id,)).fetchone()
            if not row:
                return None
            data = dict(row)
            data["report"] = json.loads(data.pop("report_json"))
            return data

    def report_count(self) -> int:
        with self._lock:
            return int(self._conn.execute("SELECT COUNT(*) AS c FROM reports").fetchone()["c"])

    # ------------------------------------------------------------- packages
    def insert_package(self, *, package_id: str, original_filename: str | None,
                       zip_bytes: int, status: str = "accepted",
                       reject_scope: str | None = None, reject_reason: str | None = None,
                       reject_message: str | None = None, reject_entry: str | None = None,
                       reject_details: Any = None,
                       entry_count: int = 0) -> None:
        now = utc_now_iso()
        details_text = (
            reject_details if isinstance(reject_details, str)
            else json.dumps(reject_details, ensure_ascii=False) if reject_details is not None
            else None
        )
        with self._lock:
            self._conn.execute(
                """INSERT INTO packages(id, original_filename, status, entry_count, zip_bytes,
                                        reject_scope, reject_reason, reject_message,
                                        reject_entry, reject_details, created_at, updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (package_id, original_filename, status, entry_count, zip_bytes,
                 reject_scope, reject_reason, reject_message, reject_entry,
                 details_text, now, now),
            )

    def update_package(self, package_id: str, **fields: Any) -> None:
        if not fields:
            return
        fields["updated_at"] = utc_now_iso()
        if "reject_details" in fields and not isinstance(fields["reject_details"], str):
            fields["reject_details"] = json.dumps(
                fields["reject_details"], ensure_ascii=False)
        cols = ", ".join(f"{k}=?" for k in fields)
        values = list(fields.values()) + [package_id]
        with self._lock:
            self._conn.execute(f"UPDATE packages SET {cols} WHERE id=?", values)

    def get_package(self, package_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM packages WHERE id=?", (package_id,)).fetchone()
            return dict(row) if row else None

    def list_packages(self, limit: int = 200) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM packages ORDER BY created_at DESC LIMIT ?",
                (limit,)).fetchall()
            return [dict(r) for r in rows]

    def insert_package_entry(self, *, package_id: str, position: int, name: str,
                             job_id: str | None, sample_rate_hz: int | None,
                             declared_frames: int | None, actual_frames: int | None,
                             data_bytes: int | None) -> None:
        now = utc_now_iso()
        with self._lock:
            self._conn.execute(
                """INSERT INTO package_entries(package_id, position, name, job_id,
                                               sample_rate_hz, declared_frames,
                                               actual_frames, data_bytes, created_at)
                   VALUES(?,?,?,?,?,?,?,?,?)""",
                (package_id, position, name, job_id, sample_rate_hz,
                 declared_frames, actual_frames, data_bytes, now),
            )

    def list_package_entries(self, package_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM package_entries WHERE package_id=? ORDER BY position ASC",
                (package_id,)).fetchall()
            return [dict(r) for r in rows]
