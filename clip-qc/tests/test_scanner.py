"""Tests for the scanner subprocess contract and exact clipping counts."""

from __future__ import annotations

import json
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SAMPLES = ROOT / "samples"
SCANNER = ROOT / "app" / "scanner.py"
EXPECTED = json.loads((SAMPLES / "EXPECTED.json").read_text(encoding="utf-8"))


def run_scanner(wav: Path, *extra: str, verbose_env: bool = False) -> subprocess.CompletedProcess:
    env = None
    if verbose_env:
        import os
        env = dict(os.environ, QC_SCANNER_VERBOSE="1")
    return subprocess.run(
        [sys.executable, "-I", str(SCANNER), str(wav), *extra],
        capture_output=True, text=True, cwd=str(ROOT), env=env, timeout=60,
    )


class ScannerTests(unittest.TestCase):
    def test_exact_clipped_fixture(self):
        wav = SAMPLES / "clipped_limits_44k1_mono_s16.wav"
        proc = run_scanner(wav)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        report = json.loads(proc.stdout)
        self.assertTrue(report["ok"])
        exp = EXPECTED["clipped_limits_44k1_mono_s16.wav"]
        self.assertEqual(report["absolute_peak"], exp["absolute_peak"])
        self.assertEqual(report["peak_sample_value"], -32768)
        c = report["clipping"]
        self.assertEqual(c["at_positive_max_32767"], exp["at_positive_max_32767"])
        self.assertEqual(c["at_negative_minus_32768"], exp["at_negative_minus_32768"])
        self.assertEqual(c["at_limits_total"], exp["at_limits_total"])
        self.assertEqual(c["first_positive_index"], 1000)
        self.assertEqual(c["first_negative_index"], 2000)
        self.assertEqual(report["format"]["sample_rate_hz"], 44100)
        self.assertEqual(report["format"]["channels"], 1)
        self.assertEqual(report["format"]["sample_width_bytes"], 2)

    def test_clean_sine_has_no_limit_hits(self):
        proc = run_scanner(SAMPLES / "clean_sine_16k_mono_s16.wav")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        report = json.loads(proc.stdout)
        exp = EXPECTED["clean_sine_16k_mono_s16.wav"]
        self.assertEqual(report["absolute_peak"], exp["absolute_peak"])
        self.assertEqual(report["clipping"]["at_limits_total"], 0)
        self.assertFalse(report["clipping"]["clipped"])

    def test_incident_fixture_counts_and_stderr_flood(self):
        wav = SAMPLES / "incident_stderr_clip_16k_mono_s16.wav"
        proc = run_scanner(wav, "--verbose")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        report = json.loads(proc.stdout)
        exp = EXPECTED[wav.name]
        self.assertEqual(report["absolute_peak"], 32768)
        self.assertEqual(report["clipping"]["at_positive_max_32767"], 1000)
        self.assertEqual(report["clipping"]["at_negative_minus_32768"], 1000)
        self.assertEqual(report["clipping"]["at_limits_total"], 2000)
        # The attached sample must be able to overflow the 64 KiB pipe buffer.
        self.assertGreater(len(proc.stderr.encode()), 65536,
                           f"verbose stderr only {len(proc.stderr)} bytes; cannot fill pipe")

    def test_negative_cases_rejected(self):
        cases = [
            ("not_a_wav.wav", "not_a_wav"),
            ("pcm_u8_8k_mono.wav", "unsupported_format"),
            ("stereo_s16_22050.wav", "unsupported_format"),
        ]
        for name, code in cases:
            with self.subTest(name=name):
                proc = run_scanner(SAMPLES / name)
                self.assertEqual(proc.returncode, 2, f"{name}: rc={proc.returncode} stderr={proc.stderr}")
                payload = json.loads(proc.stdout)
                self.assertFalse(payload["ok"])
                self.assertEqual(payload["error"]["code"], code)

    def test_missing_file(self):
        proc = run_scanner(SAMPLES / "does_not_exist.wav")
        self.assertEqual(proc.returncode, 2)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["error"]["code"], "file_not_found")


if __name__ == "__main__":
    unittest.main(verbosity=2)
