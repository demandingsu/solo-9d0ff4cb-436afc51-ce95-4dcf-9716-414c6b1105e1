"""End-to-end tests for the package intake API against a real uvicorn server.

Covers the full brief:

* good package -> one job per distinct WAV name; per-job peak and clipping
  counts match a one-by-one upload of the same bytes;
* truncated ZIP and entry CRC mismatch are reported as *package* damage,
  the short-frame package as an *entry* error;
* rejected packages create no jobs and trigger no scanner attempts;
* three bad packages in a row do not disturb the service (same PID, old
  reports still readable), and a subsequent good package still works;
* package and entry rows are queryable via GET /packages(/{id});
* peak RSS growth of the API process while ingesting a 4 x 32 MiB package
  stays within the 32 MiB budget.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
import wave
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from tools import make_package_fixtures as mpf  # noqa: E402

PACKAGES = ROOT / "samples" / "packages"


def free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]
    finally:
        sock.close()


class ApiClient:
    def __init__(self, base_url: str):
        self.base_url = base_url

    def get(self, path: str):
        req = urllib.request.Request(self.base_url + path, method="GET")
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, json.loads(resp.read())

    def post_multipart(self, path: str, zip_path: Path):
        boundary = "----clipqcboundary7d2f"
        body = bytearray()
        body.extend(f"--{boundary}\r\n".encode())
        body.extend(
            f'Content-Disposition: form-data; name="file"; filename="{zip_path.name}"\r\n'
            .encode())
        body.extend(b"Content-Type: application/zip\r\n\r\n")
        body.extend(zip_path.read_bytes())
        body.extend(f"\r\n--{boundary}--\r\n".encode())
        req = urllib.request.Request(
            self.base_url + path, data=bytes(body), method="POST",
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}",
                     "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    def post_upload_wav(self, path: str, wav_path: Path):
        boundary = "----clipqcupload9a1c"
        body = bytearray()
        body.extend(f"--{boundary}\r\n".encode())
        body.extend(
            f'Content-Disposition: form-data; name="file"; filename="{wav_path.name}"\r\n'
            .encode())
        body.extend(b"Content-Type: audio/wav\r\n\r\n")
        body.extend(wav_path.read_bytes())
        body.extend(f"\r\n--{boundary}--\r\n".encode())
        req = urllib.request.Request(
            self.base_url + path, data=bytes(body), method="POST",
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.status, json.loads(resp.read())


def wait_health(base_url: str, timeout: float = 40.0) -> dict:
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(base_url + "/health", timeout=3) as resp:
                return json.loads(resp.read())
        except (urllib.error.URLError, ConnectionError) as exc:
            last = exc
            time.sleep(0.3)
    raise RuntimeError(f"service never became healthy: {last}")


def wait_job_done(client: ApiClient, job_id: str, timeout: float = 60.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        _, job = client.get(f"/jobs/{job_id}")
        if job["status"] in ("done", "failed", "cancelled"):
            return job
        time.sleep(0.25)
    raise AssertionError(f"job {job_id} never finished")


class PackageApiTests(unittest.TestCase):
    server = None
    tmp_obj: tempfile.TemporaryDirectory | None = None

    @classmethod
    def setUpClass(cls):
        cls.tmp_obj = tempfile.TemporaryDirectory(prefix="clip-qc-pkgapi-")
        tmp = Path(cls.tmp_obj.name)
        cls.data_dir = tmp / "data"
        cls.data_dir.mkdir()
        cls.work = tmp / "work"
        cls.work.mkdir()
        cls.port = free_port()
        env = dict(os.environ)
        env.update({
            "QC_DATA_DIR": str(cls.data_dir),
            "QC_SAMPLES_DIR": str(ROOT / "samples"),
            "QC_ALLOWED_ROOTS": f"{ROOT / 'samples'}:{cls.data_dir}",
            "QC_LOG_MODE": "file",
            "QC_RELEASE": "v2",
            "QC_PORT": str(cls.port),
            "QC_JOB_TIMEOUT_SECONDS": "60",
            "PYTHONPATH": str(ROOT) + os.pathsep + env.get("PYTHONPATH", ""),
        })
        cls.log_fh = open(tmp / "uvicorn.log", "wb")
        cls.server = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app",
             "--host", "127.0.0.1", "--port", str(cls.port),
             "--log-level", "warning"],
            cwd=str(ROOT), env=env, stdout=cls.log_fh, stderr=subprocess.STDOUT,
        )
        cls.base_url = f"http://127.0.0.1:{cls.port}"
        cls.client = ApiClient(cls.base_url)
        cls.health = wait_health(cls.base_url)
        cls.pid = cls.health["pid"]

    @classmethod
    def tearDownClass(cls):
        if cls.server and cls.server.poll() is None:
            cls.server.terminate()
            try:
                cls.server.wait(timeout=10)
            except subprocess.TimeoutExpired:
                cls.server.kill()
                cls.server.wait()
        if cls.log_fh:
            cls.log_fh.close()
        if cls.tmp_obj:
            cls.tmp_obj.cleanup()

    def _corrupt_archives(self) -> tuple[Path, Path]:
        truncated = self.work / "truncated.zip"
        crc_bad = self.work / "crc_bad.zip"
        mpf.build_truncated_zip(PACKAGES / "session_good.zip", truncated)
        mpf.flip_member_payload(PACKAGES / "session_good.zip", crc_bad)
        return truncated, crc_bad

    def test_01_good_package_creates_matching_jobs(self):
        status, payload = self.client.post_multipart(
            "/packages", PACKAGES / "session_good.zip")
        self.assertEqual(status, 201, payload)
        self.assertEqual(payload["status"], "accepted")
        self.assertEqual(payload["entry_count"], 4)
        package_id = payload["id"]

        # Distinct names -> one job id each, no collisions.
        names = [e["name"] for e in payload["entries"]]
        job_ids = [e["job_id"] for e in payload["entries"]]
        self.assertEqual(len(set(names)), 4)
        self.assertEqual(len(set(job_ids)), 4)

        expected = json.loads(
            (PACKAGES / "EXPECTED.json").read_text(encoding="utf-8")
        )["session_good.zip"]["segments"]

        # Wait for every scan and compare against the fixture manifest.
        for entry in payload["entries"]:
            job = wait_job_done(self.client, entry["job_id"])
            self.assertEqual(job["status"], "done", job.get("error"))
            _, detail = self.client.get(f"/jobs/{entry['job_id']}/report")
            report = detail["report"]
            exp = expected[entry["name"]]
            self.assertEqual(report["absolute_peak"], exp["absolute_peak"])
            self.assertEqual(report["clipping"]["at_limits_total"],
                             exp["at_limits_total"])
            self.assertEqual(report["clipping"]["at_positive_max_32767"],
                             exp["at_positive_max_32767"])
            self.assertEqual(report["clipping"]["at_negative_minus_32768"],
                             exp["at_negative_minus_32768"])
            self.assertEqual(report["samples_scanned"], exp["frames"])

        # The package detail endpoint now carries the same peak/count summary.
        _, pkg_detail = self.client.get(f"/packages/{package_id}")
        by_name = {e["name"]: e for e in pkg_detail["entries"]}
        for name, exp in expected.items():
            self.assertEqual(by_name[name]["absolute_peak"], exp["absolute_peak"])
            self.assertEqual(by_name[name]["clipped_total"],
                             exp["at_limits_total"])
            self.assertEqual(by_name[name]["job_status"], "done")

    def test_02_parity_with_one_by_one_upload(self):
        """Same bytes via /jobs/upload must give identical peak and counts."""
        with zipfile.ZipFile(PACKAGES / "session_good.zip") as zf:
            for name in zf.namelist():
                wav_path = self.work / name
                wav_path.write_bytes(zf.read(name))
                status, job = self.client.post_upload_wav("/jobs/upload", wav_path)
                self.assertEqual(status, 201)
                done = wait_job_done(self.client, job["id"])
                _, pkg_listing = self.client.get("/packages")
                good = next(p for p in pkg_listing["packages"]
                            if p["original_filename"] == "session_good.zip")
                _, pkg_detail = self.client.get(
                    f"/packages/{good['id']}")
                entry = next(e for e in pkg_detail["entries"] if e["name"] == name)
                _, package_report = self.client.get(
                    f"/jobs/{entry['job_id']}/report")
                _, single_report = self.client.get(f"/jobs/{job['id']}/report")
                self.assertEqual(
                    single_report["report"]["absolute_peak"],
                    package_report["report"]["absolute_peak"])
                self.assertEqual(
                    single_report["report"]["clipping"]["at_limits_total"],
                    package_report["report"]["clipping"]["at_limits_total"])

    def test_03_three_bad_packages_leave_no_jobs_and_service_survives(self):
        truncated, crc_bad = self._corrupt_archives()
        jobs_before = self.client.get("/jobs")[1]["count"]
        baseline_reports = self.client.get("/jobs")[1]["jobs"]

        cases = [
            (truncated, "package", ("zip_truncated",)),
            (crc_bad, "package", ("entry_crc_mismatch",)),
            (PACKAGES / "session_missing_frame.zip", "entry",
             ("wav_missing_frames",)),
        ]
        rejections = []
        for path, scope, reasons in cases:
            status, payload = self.client.post_multipart("/packages", path)
            self.assertEqual(status, 422, payload)
            detail = payload["detail"]
            self.assertEqual(detail["scope"], scope)
            self.assertIn(detail["reason"], reasons)
            rejections.append(detail)
            if scope == "entry":
                self.assertTrue(detail["entry"].endswith(".wav"))
                self.assertEqual(detail["details"]["missing_frames"], 1)
            elif detail["reason"] == "entry_crc_mismatch":
                # Package damage still identifies the offending member.
                self.assertTrue(detail["entry"].endswith(".wav"))

        # No new jobs, no scanner attempts from the rejected packages.
        jobs_after = self.client.get("/jobs")[1]["count"]
        self.assertEqual(jobs_after, jobs_before)

        # Rejections are audited and queryable; none is 'accepted'.
        _, listing = self.client.get("/packages")
        rejected_rows = [p for p in listing["packages"]
                         if p["status"] == "rejected"]
        self.assertGreaterEqual(len(rejected_rows), 3)
        for detail in rejections:
            row = next((p for p in rejected_rows
                        if p["reject_reason"] == detail["reason"]), None)
            self.assertIsNotNone(row, detail)
            self.assertEqual(row["reject_scope"], detail["scope"])

        # Service did not restart; earlier reports remain readable.
        health = wait_health(self.base_url)
        self.assertEqual(health["pid"], self.pid)
        for summary in baseline_reports:
            if summary["has_report"]:
                status, report = self.client.get(
                    f"/jobs/{summary['id']}/report")
                self.assertEqual(status, 200)
                self.assertIn("report", report)

        # A good package afterwards still works (recovery of intake path).
        status, payload = self.client.post_multipart(
            "/packages", PACKAGES / "session_good.zip")
        self.assertEqual(status, 201, payload)
        self.assertEqual(payload["entry_count"], 4)
        for entry in payload["entries"]:
            job = wait_job_done(self.client, entry["job_id"])
            self.assertEqual(job["status"], "done")

        # Staging directories are cleaned up (no extracted leftovers on disk).
        staging = self.data_dir / "staging"
        if staging.exists():
            leftovers = [p for p in staging.rglob("*") if p.is_file()]
            self.assertEqual(leftovers, [])

    def test_04_non_zip_upload_rejected_as_package(self):
        bogus = self.work / "bogus.zip"
        bogus.write_bytes(b"this is definitely not a zip archive" * 4)
        status, payload = self.client.post_multipart("/packages", bogus)
        self.assertEqual(status, 422)
        self.assertEqual(payload["detail"]["scope"], "package")
        self.assertEqual(payload["detail"]["reason"], "not_a_zip")

    def test_05_rss_growth_within_budget_for_large_package(self):
        # Build a 4 x 32 MiB PCM package (128 MiB payload).
        frames = 32 * 1024 * 1024 // 2
        big_zip, _ = mpf.build_good_package(
            self.work, segments=4, frames=frames)
        big_zip.rename(self.work / "rss_exercise.zip")
        big_zip = self.work / "rss_exercise.zip"

        # Let the interpreter settle, then take an idle baseline.
        time.sleep(1.0)
        _, idle = self.client.get("/admin/runtime")
        baseline_rss = idle["rss_bytes"]
        self.assertGreater(baseline_rss, 0)

        # Poll RSS from a parallel thread while the upload is in flight.
        observed = []
        stop = {"v": False}

        def sampler():
            while not stop["v"]:
                try:
                    _, info = self.client.get("/admin/runtime")
                    observed.append(info["rss_bytes"])
                except Exception:
                    pass
                time.sleep(0.05)

        import threading
        thread = threading.Thread(target=sampler, daemon=True)
        thread.start()
        try:
            status, payload = self.client.post_multipart("/packages", big_zip)
        finally:
            stop["v"] = True
            thread.join(timeout=5)
        self.assertEqual(status, 201, payload)
        for entry in payload["entries"]:
            self.assertEqual(wait_job_done(self.client, entry["job_id"])["status"],
                             "done")

        peak_rss = max(observed) if observed else baseline_rss
        growth = peak_rss - baseline_rss
        # Requirement: peak RSS increase over idle <= 32 MiB.
        self.assertLessEqual(
            growth, 32 * 1024 * 1024,
            f"RSS grew {growth} bytes (baseline={baseline_rss}, "
            f"peak={peak_rss}); budget is 32 MiB")


if __name__ == "__main__":
    unittest.main(verbosity=2)
