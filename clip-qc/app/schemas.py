"""Pydantic request/response schemas used by the FastAPI surface."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

LogMode = Literal["file", "pipe-drain", "legacy-block"]


class JobCreate(BaseModel):
    wav_path: str = Field(..., min_length=1, description="Absolute path to a 16-bit mono PCM WAV inside an allowed root.")
    label: str | None = Field(None, description="Human-readable order label.")
    verbose: bool = Field(False, description="Ask the scanner to emit per-block stderr progress (pipe-fill drill).")
    timeout_seconds: float | None = Field(None, ge=1, le=600, description="Per-attempt watchdog timeout; defaults to QC_JOB_TIMEOUT_SECONDS.")


class LogModeRequest(BaseModel):
    mode: LogMode = Field(..., description="New log-reading pipeline for subsequent attempts/jobs.")


class AttemptInfo(BaseModel):
    seq: int
    job_id: str
    attempt_no: int
    mode: str | None = None
    pid: int | None = None
    pipe_inode: str | None = None
    started_at: str | None = None
    finished_at: str | None = None
    status: str
    returncode: int | None = None
    stderr_path: str | None = None
    stderr_bytes: int = 0
    stdout_bytes: int = 0
    kill_reason: str | None = None
    error: str | None = None


class JobSummary(BaseModel):
    id: str
    label: str | None = None
    status: str
    attempts: int
    verbose: bool = False
    created_at: str
    updated_at: str
    finished_at: str | None = None
    error: str | None = None
    last_log_mode: str | None = None
    has_report: bool = False
    clipped_total: int | None = None
    absolute_peak: int | None = None


class JobDetail(JobSummary):
    source_path: str | None = None
    stored_path: str | None = None
    sha256: str | None = None
    timeout_seconds: float | None = None
    started_at: str | None = None
    last_pid: int | None = None
    release: str | None = None
    attempts_list: list[AttemptInfo] = Field(default_factory=list)
    report: dict[str, Any] | None = None
    active: dict[str, Any] | None = None


class Health(BaseModel):
    status: str
    pid: int
    version: str
    release: str
    log_mode: str
    default_log_mode: str
    uptime_seconds: float
    active_jobs: int
    data_dir: str
    docs: str = "/docs"
