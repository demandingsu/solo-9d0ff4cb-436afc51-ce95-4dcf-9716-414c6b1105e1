"""Full service test: boot uvicorn as a subprocess and run the e2e narrative
scenario against it (legacy pipe block -> runtime switch -> recover -> report)."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from tools import e2e_demo  # noqa: E402


def free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]
    finally:
        sock.close()


class ServiceScenarioTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="clip-qc-service-")
        tmp = Path(cls.tmp.name)
        cls.data_dir = tmp / "data"
        cls.evidence_dir = tmp / "evidence"
        cls.data_dir.mkdir()
        cls.port = free_port()
        cls.log_path = tmp / "uvicorn.log"
        env = dict(os.environ)
        env.update({
            "QC_DATA_DIR": str(cls.data_dir),
            "QC_SAMPLES_DIR": str(ROOT / "samples"),
            "QC_ALLOWED_ROOTS": f"{ROOT / 'samples'}:{cls.data_dir}",
            "QC_LOG_MODE": "file",
            "QC_RELEASE": "v2",
            "QC_PORT": str(cls.port),
            "QC_JOB_TIMEOUT_SECONDS": "30",
            "PYTHONPATH": str(ROOT) + os.pathsep + env.get("PYTHONPATH", ""),
        })
        log_fh = open(cls.log_path, "wb")
        cls.server = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app",
             "--host", "127.0.0.1", "--port", str(cls.port), "--log-level", "warning"],
            cwd=str(ROOT), env=env, stdout=log_fh, stderr=subprocess.STDOUT,
        )
        cls._log_fh = log_fh
        cls.base_url = f"http://127.0.0.1:{cls.port}"
        # Wait for the port/health before running.
        client = e2e_demo.Client(cls.base_url)
        e2e_demo.wait_health(client, timeout=40)

    @classmethod
    def tearDownClass(cls):
        if cls.server.poll() is None:
            cls.server.terminate()
            try:
                cls.server.wait(timeout=10)
            except subprocess.TimeoutExpired:
                cls.server.kill()
                cls.server.wait()
        cls._log_fh.close()
        if getattr(cls, "_failed", False):
            print("----- uvicorn log tail -----")
            print(cls.log_path.read_text(errors="replace")[-4000:])
        cls.tmp.cleanup()

    def test_full_narrative_scenario(self):
        try:
            summary = e2e_demo.run_scenario(
                base_url=self.base_url,
                samples_server_path=str(ROOT / "samples"),
                evidence_dir=self.evidence_dir,
                strace_bin=None,
            )
        except Exception:
            type(self)._failed = True
            raise
        self.assertTrue(Path(summary["evidence_dir"], "e2e-summary.json").exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
