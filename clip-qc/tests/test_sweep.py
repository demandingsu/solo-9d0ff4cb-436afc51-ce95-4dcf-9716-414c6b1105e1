"""Selectivity of the stuck-job sweep: only a real pipe-blocked legacy attempt
is recovered; a healthy long-running scanner-like child is left untouched."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.config import Settings  # noqa: E402
from app.manager import ActiveAttempt, JobManager, read_proc_diag, diag_is_pipe_blocked  # noqa: E402
from app.storage import Storage  # noqa: E402


FLOODER = (
    "import sys,time\n"
    "for i in range(20000):\n"
    "    print(f'[flood] line {i} ' + 'y'*160, file=sys.stderr, flush=True)\n"
)


class SweepSelectivityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="clip-qc-sweep-")
        tmp = Path(self.tmp.name)
        os.environ["QC_DATA_DIR"] = str(tmp)
        os.environ["QC_ALLOWED_ROOTS"] = f"{ROOT / 'samples'}:{tmp}"
        self.settings = Settings()
        self.db = Storage(tmp / "qc.db")
        self.manager = JobManager(self.db, self.settings)

        self.db.insert_job(job_id="J-HEALTHY", label="healthy", source_path=None,
                           stored_path=None, verbose=False, timeout_seconds=None,
                           release="v2")
        self.db.insert_job(job_id="J-STUCK", label="stuck", source_path=None,
                           stored_path=None, verbose=True, timeout_seconds=None,
                           release="v2")

        # Healthy running child (file-log style, never blocks).
        self.healthy = subprocess.Popen(
            [sys.executable, "-I", "-c", "import time; time.sleep(30)"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.manager._active["J-HEALTHY"] = ActiveAttempt(
            job_id="J-HEALTHY", attempt_no=1, mode="file", proc=self.healthy,
            log_path=tmp / "healthy.log")

        # Legacy-mode child whose stderr is a PIPE that nobody drains: it fills
        # the pipe and blocks in write(2) on fd 2, exactly like the incident.
        self.flooder = subprocess.Popen(
            [sys.executable, "-I", "-c", FLOODER],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        self.manager._active["J-STUCK"] = ActiveAttempt(
            job_id="J-STUCK", attempt_no=1, mode="legacy-block", proc=self.flooder,
            log_path=tmp / "stuck.log",
            log_fh=None)

        deadline = time.time() + 15
        while time.time() < deadline:
            diag = read_proc_diag(self.flooder.pid)
            if diag_is_pipe_blocked(diag):
                break
            time.sleep(0.25)
        else:
            self.fail(f"flooder never blocked: {read_proc_diag(self.flooder.pid)}")

    def tearDown(self):
        for proc in (self.healthy, self.flooder):
            try:
                if proc.poll() is None:
                    proc.kill()
            except ProcessLookupError:
                pass
        for stream in (self.flooder.stderr,):
            if stream is not None:
                stream.close()
        self.db.close()
        self.tmp.cleanup()

    def test_sweep_recovers_only_pipe_blocked(self):
        sweep = self.manager.recover_stuck_sweep()
        recovered = {r["job_id"]: r for r in sweep["recovered"]}
        healthy = {h["job_id"] for h in sweep["healthy"]}

        self.assertIn("J-STUCK", recovered)
        self.assertNotIn("J-HEALTHY", recovered)
        self.assertIn("J-HEALTHY", healthy)
        self.assertIn("pipe_blocked", recovered["J-STUCK"]["reasons"])

        # The stuck child was killed by the recovery kick.
        deadline = time.time() + 5
        while time.time() < deadline and self.flooder.poll() is None:
            time.sleep(0.1)
        self.assertIsNotNone(self.flooder.poll(), "blocked scanner was killed by recovery")

        # The healthy child must still be running (no redo / no kill).
        self.assertIsNone(self.healthy.poll(), "healthy running task was left untouched")


if __name__ == "__main__":
    unittest.main(verbosity=2)
