"""FastAPI application: Clip-QC clipping inspection service.

Entry points for the demo:
  * http://localhost:8000/docs   — interactive Swagger UI (the requested demo door)
  * http://localhost:8000/health — liveness / runtime identity (pid, mode, release)
"""

from __future__ import annotations

import contextlib
import os
from pathlib import Path
from typing import Any

from fastapi import FastAPI, File, HTTPException, Query, UploadFile
from fastapi.responses import PlainTextResponse, RedirectResponse
from pydantic import BaseModel

from . import LOG_MODES, __version__
from .config import Settings, load_settings
from .manager import JobManager
from .schemas import JobCreate, LogModeRequest
from .storage import Storage


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or load_settings()
    settings.data_dir.mkdir(parents=True, exist_ok=True)

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        db = Storage(settings.db_path)
        manager = JobManager(db, settings)
        app.state.settings = settings
        app.state.db = db
        app.state.manager = manager
        manager.start()
        try:
            yield
        finally:
            manager.shutdown()
            db.close()

    app = FastAPI(
        title="Clip-QC 录音削波质检服务",
        description=(
            "本地质检服务：子进程扫描 16 位单声道 PCM WAV，返回绝对峰值与达到 "
            "+32767 / -32768 上下限的样本数。\n\n"
            "演示入口：本页 (/docs) 可直接 Try it out；完整事故演练见仓库 "
            "`docs/runbook.md` 与 `tools/e2e_demo.py`。"
        ),
        version=__version__,
        lifespan=lifespan,
    )

    # ------------------------------------------------------------------ root
    @app.get("/", include_in_schema=False)
    async def root() -> RedirectResponse:
        return RedirectResponse(url="/docs")

    @app.get("/health", tags=["ops"], summary="存活与运行时身份（PID 在日志方式切换前后不变）")
    async def health() -> dict[str, Any]:
        manager: JobManager = app.state.manager
        info = manager.runtime_info()
        return {
            "status": "ok",
            "pid": os.getpid(),
            "version": __version__,
            "release": manager.release,
            "log_mode": manager.mode,
            "default_log_mode": settings.default_log_mode,
            "uptime_seconds": info["uptime_seconds"],
            "active_jobs": info["active_jobs"],
            "data_dir": str(settings.data_dir),
            "docs": "/docs",
        }

    # ------------------------------------------------------------------ jobs
    def _resolve_allowed_wav(raw_path: str) -> Path:
        p = Path(raw_path).expanduser()
        if not p.is_absolute():
            p = Path.cwd() / p
        try:
            resolved = p.resolve(strict=True)
        except (OSError, RuntimeError):
            raise HTTPException(status_code=400, detail=f"WAV file not found: {raw_path}")
        if not resolved.is_file():
            raise HTTPException(status_code=400, detail=f"not a regular file: {raw_path}")
        if not any(resolved.is_relative_to(root) for root in settings.allowed_roots):
            raise HTTPException(
                status_code=403,
                detail=(f"path {resolved} is outside allowed roots "
                        f"{[str(r) for r in settings.allowed_roots]}"),
            )
        return resolved

    def _job_detail(manager: JobManager, job_id: str) -> dict[str, Any]:
        job = manager.db.get_job(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail=f"job not found: {job_id}")
        report_row = manager.db.get_report(job_id)
        attempts = manager.db.list_attempts(job_id)
        summary = _job_summary(job, report_row)
        return {
            **summary,
            "source_path": job["source_path"],
            "stored_path": job["stored_path"],
            "sha256": job["sha256"],
            "timeout_seconds": job["timeout_seconds"],
            "started_at": job["started_at"],
            "last_pid": job["last_pid"],
            "release": job["release"],
            "attempts_list": attempts,
            "report": report_row["report"] if report_row else None,
            "active": manager.active_snapshot(job_id),
        }

    def _job_summary(job: dict[str, Any], report_row: dict[str, Any] | None) -> dict[str, Any]:
        report = report_row["report"] if report_row else None
        clipping = (report or {}).get("clipping") or {}
        return {
            "id": job["id"],
            "label": job["label"],
            "status": job["status"],
            "attempts": job["attempts"],
            "verbose": bool(job["verbose"]),
            "created_at": job["created_at"],
            "updated_at": job["updated_at"],
            "finished_at": job["finished_at"],
            "error": job["error"],
            "last_log_mode": job["last_log_mode"],
            "has_report": report is not None,
            "clipped_total": clipping.get("at_limits_total"),
            "absolute_peak": (report or {}).get("absolute_peak"),
        }

    @app.post("/jobs", response_model=None, status_code=201, tags=["jobs"],
              summary="按服务器路径提交扫描单（JSON）")
    async def create_job(payload: JobCreate) -> dict[str, Any]:
        manager: JobManager = app.state.manager
        wav_path = _resolve_allowed_wav(payload.wav_path)
        job_id = manager.submit_path(
            wav_path=wav_path, label=payload.label,
            verbose=payload.verbose, timeout_seconds=payload.timeout_seconds,
        )
        return _job_detail(manager, job_id)

    @app.post("/jobs/upload", response_model=None, status_code=201, tags=["jobs"],
              summary="上传 WAV 并提交扫描单（/docs 里可直接选文件）")
    async def upload_job(
        file: UploadFile = File(..., description="16-bit mono PCM WAV"),
        label: str | None = None,
        verbose: bool = False,
        timeout_seconds: float | None = Query(None, ge=1, le=600),
    ) -> dict[str, Any]:
        manager: JobManager = app.state.manager
        data = await file.read()
        if not data:
            raise HTTPException(status_code=400, detail="uploaded file is empty")
        job_id = manager.submit_upload(
            filename=file.filename or "upload.wav", data=data, label=label,
            verbose=verbose, timeout_seconds=timeout_seconds,
        )
        return _job_detail(manager, job_id)

    @app.get("/jobs", tags=["jobs"], summary="列出全部工单（含尝试次数与峰值摘要）")
    async def list_jobs(limit: int = Query(200, ge=1, le=1000)) -> dict[str, Any]:
        manager: JobManager = app.state.manager
        jobs = manager.db.list_jobs(limit=limit)
        items = []
        for job in jobs:
            report_row = manager.db.get_report(job["id"])
            items.append(_job_summary(job, report_row))
        return {"count": len(items), "jobs": items}

    @app.get("/jobs/{job_id}", tags=["jobs"], summary="查询工单：状态、每一次尝试、当前报告")
    async def get_job(job_id: str) -> dict[str, Any]:
        manager: JobManager = app.state.manager
        return _job_detail(manager, job_id)

    @app.get("/jobs/{job_id}/report", tags=["jobs"],
             summary="取该单唯一的一份正确报告（按原单号，幂等）")
    async def get_report(job_id: str) -> dict[str, Any]:
        manager: JobManager = app.state.manager
        job = manager.db.get_job(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail=f"job not found: {job_id}")
        row = manager.db.get_report(job_id)
        if row is None:
            raise HTTPException(
                status_code=409,
                detail={"message": "report not ready", "job_id": job_id, "status": job["status"],
                        "attempts": job["attempts"], "error": job["error"]},
            )
        return {"job_id": job_id, "attempt_seq": row["attempt_seq"],
                "updated_at": row["updated_at"], "report": row["report"]}

    @app.get("/jobs/{job_id}/logs", tags=["jobs"],
             summary="读取某次尝试的 stderr 日志（file / pipe-drain 模式实时落盘）")
    async def get_logs(
        job_id: str,
        attempt: int | None = Query(None, ge=1, description="尝试序号，默认最新一次"),
        tail_bytes: int = Query(65536, ge=0, le=4_000_000),
        format: str = Query("text", pattern="^(text|json)$"),
    ):
        manager: JobManager = app.state.manager
        job = manager.db.get_job(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail=f"job not found: {job_id}")
        attempts = manager.db.list_attempts(job_id)
        if not attempts:
            raise HTTPException(status_code=404, detail="no attempts yet")
        chosen = attempts[-1] if attempt is None else next(
            (a for a in attempts if a["attempt_no"] == attempt), None)
        if chosen is None:
            raise HTTPException(status_code=404, detail=f"attempt {attempt} not found")
        log_path = Path(chosen["stderr_path"]) if chosen.get("stderr_path") else None
        content = b""
        if log_path and log_path.is_file():
            with open(log_path, "rb") as handle:
                if tail_bytes and log_path.stat().st_size > tail_bytes:
                    handle.seek(-tail_bytes, os.SEEK_END)
                content = handle.read()
        if format == "json":
            log_size = log_path.stat().st_size if log_path and log_path.is_file() else 0
            return {
                "job_id": job_id,
                "attempt_no": chosen["attempt_no"],
                "mode": chosen["mode"],
                "log_path": str(log_path),
                "log_size": log_size,
                "bytes_returned": len(content),
                "tail": content.decode("utf-8", errors="replace"),
            }
        return PlainTextResponse(
            content=content.decode("utf-8", errors="replace"),
            media_type="text/plain; charset=utf-8",
            headers={"X-Log-Path": str(log_path) if log_path else ""},
        )

    @app.post("/jobs/{job_id}/recover", tags=["ops"],
              summary="恢复卡住的单：杀掉阻塞子进程，按原单号用当前日志方式重跑")
    async def recover_job(job_id: str) -> dict[str, Any]:
        manager: JobManager = app.state.manager
        try:
            result = manager.recover(job_id)
        except KeyError:
            raise HTTPException(status_code=404, detail=f"job not found: {job_id}")
        return {"action_result": result, "job": _job_detail(manager, job_id)}

    @app.post("/jobs/{job_id}/retry", tags=["ops"],
              summary="显式重跑同一单号（尝试次数 +1，报告仍按单号覆盖为唯一一份）")
    async def retry_job(job_id: str) -> dict[str, Any]:
        manager: JobManager = app.state.manager
        try:
            result = manager.retry(job_id)
        except KeyError:
            raise HTTPException(status_code=404, detail=f"job not found: {job_id}")
        return {"action_result": result, "job": _job_detail(manager, job_id)}

    # --------------------------------------------------------------- admin
    @app.get("/admin/runtime", tags=["ops"],
             summary="运行时：服务 PID、当前日志方式、活动子进程 PID 与管道 inode / wchan")
    async def admin_runtime() -> dict[str, Any]:
        return app.state.manager.runtime_info()

    @app.post("/admin/log-mode", tags=["ops"],
              summary="运行时切换日志读取方式（不重启，PID 不变，只影响之后的新尝试）")
    async def switch_log_mode(payload: LogModeRequest) -> dict[str, Any]:
        manager: JobManager = app.state.manager
        if payload.mode not in LOG_MODES:
            raise HTTPException(status_code=422, detail=f"invalid mode {payload.mode}")
        result = manager.switch_log_mode(payload.mode)
        result["runtime"] = manager.runtime_info()
        return result

    @app.post("/admin/recover-stuck", tags=["ops"],
              summary="巡检：只恢复在 stderr 管道上阻塞（pipe_wait）或超时的单，健康单不动")
    async def recover_stuck() -> dict[str, Any]:
        return app.state.manager.recover_stuck_sweep()

    @app.get("/admin/events", tags=["ops"], summary="审计事件流（切换、杀进程、恢复、回退痕迹）")
    async def admin_events(job_id: str | None = None, limit: int = Query(200, ge=1, le=1000)) -> dict[str, Any]:
        events = app.state.db.list_events(job_id=job_id, limit=limit)
        return {"count": len(events), "events": events}

    return app


app = create_app()


# Allow `python -m app.main` locally.
if __name__ == "__main__":
    import uvicorn

    settings = load_settings()
    uvicorn.run("app.main:app", host=settings.host, port=settings.port, reload=False)
