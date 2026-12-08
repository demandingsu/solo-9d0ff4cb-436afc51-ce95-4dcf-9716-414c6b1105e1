"""Process-wide configuration from environment variables."""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field
from pathlib import Path

from . import LOG_MODES, MODE_FILE, RELEASE_V2


def _project_root() -> Path:
    return Path(__file__).resolve().parent.parent


PROJECT_ROOT = _project_root()
SCANNER_PATH = Path(__file__).resolve().parent / "scanner.py"


def _env(name: str, default: str) -> str:
    value = os.environ.get(name)
    return value if value not in (None, "") else default


def _env_float(name: str, default: float) -> float:
    try:
        return float(_env(name, str(default)))
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(_env(name, str(default)))
    except ValueError:
        return default


@dataclass(frozen=True)
class Settings:
    project_root: Path = PROJECT_ROOT
    scanner_path: Path = SCANNER_PATH
    data_dir: Path = field(default_factory=lambda: Path(_env("QC_DATA_DIR", str(PROJECT_ROOT / "data"))))
    samples_dir: Path = field(default_factory=lambda: Path(_env("QC_SAMPLES_DIR", str(PROJECT_ROOT / "samples"))))
    allowed_roots: tuple[Path, ...] = field(default_factory=tuple)
    host: str = field(default_factory=lambda: _env("QC_HOST", "0.0.0.0"))
    port: int = field(default_factory=lambda: _env_int("QC_PORT", 8000))
    default_log_mode: str = field(default_factory=lambda: _env("QC_LOG_MODE", MODE_FILE))
    release: str = field(default_factory=lambda: _env("QC_RELEASE", RELEASE_V2))
    job_timeout_seconds: float = field(default_factory=lambda: _env_float("QC_JOB_TIMEOUT_SECONDS", 120.0))
    max_attempts: int = field(default_factory=lambda: max(1, _env_int("QC_MAX_ATTEMPTS", 5)))
    recover_on_start: bool = field(default_factory=lambda: _env("QC_RECOVER_ON_START", "1") not in ("0", "false", "False", "no"))
    # Whole-package intake limits. The recorder packages a handful of WAV
    # segments per session; the default ceiling comfortably covers four
    # 32 MiB PCM segments plus ZIP overhead.
    package_max_bytes: int = field(default_factory=lambda: max(1, _env_int("QC_PACKAGE_MAX_BYTES", 512 * 1024 * 1024)))
    package_max_entries: int = field(default_factory=lambda: max(1, _env_int("QC_PACKAGE_MAX_ENTRIES", 64)))

    def __post_init__(self) -> None:
        # dataclass frozen: object.__setattr__ is required.
        roots_raw = _env(
            "QC_ALLOWED_ROOTS",
            os.pathsep.join((str(self.samples_dir), str(self.data_dir))),
        )
        roots: list[Path] = []
        for part in roots_raw.split(os.pathsep):
            part = part.strip()
            if part:
                roots.append(Path(part).expanduser().resolve())
        if not roots:
            roots = [self.samples_dir.resolve(), self.data_dir.resolve()]
        object.__setattr__(self, "allowed_roots", tuple(roots))
        object.__setattr__(self, "data_dir", self.data_dir.expanduser().resolve())
        object.__setattr__(self, "samples_dir", self.samples_dir.expanduser().resolve())
        if self.default_log_mode not in LOG_MODES:
            object.__setattr__(self, "default_log_mode", MODE_FILE)

    @property
    def db_path(self) -> Path:
        return self.data_dir / "qc.db"

    def job_dir(self, job_id: str) -> Path:
        return self.data_dir / "jobs" / job_id

    def package_dir(self, package_id: str) -> Path:
        return self.data_dir / "packages" / package_id

    def package_staging_root(self) -> Path:
        return self.data_dir / "staging"

    def python_executable(self) -> str:
        # The API process runs under the project interpreter; the scanner is
        # always launched with -I and uses only the standard library.
        return sys.executable or "python3"


def load_settings() -> Settings:
    return Settings()
