#!/usr/bin/env python3
"""Clip-QC scanner subprocess.

Scans a 16-bit mono PCM WAV file and reports:
  * absolute peak sample value (max |sample|, range 0..32768)
  * number of samples at the signed 16-bit limits (+32767 and -32768)

Contract:
  * stdout  : exactly one JSON result object ({"ok": true, ...} or
              {"ok": false, "error": {...}})
  * stderr  : human-readable progress lines, only with --verbose /
              QC_SCANNER_VERBOSE=1. In verbose mode the per-block lines can
              exceed the 64 KiB pipe buffer on a long fixture; that is the
              deliberate "stderr pipe fill" sample used by the incident drill.
  * exit 0  : scan produced a report (even if clipping counts are nonzero)
  * exit 2  : input is not a supported 16-bit mono PCM WAV
  * exit 3  : unexpected scanner error

Run directly:
    python -I app/scanner.py samples/clipped_limits_44k1_mono_s16.wav --verbose
"""

from __future__ import annotations

import argparse
import array
import hashlib
import json
import os
import struct
import sys
import time
import wave
from pathlib import Path
from typing import Any

POSITIVE_MAX = 32767   # largest value of signed 16-bit two's complement
NEGATIVE_MIN = -32768  # smallest value (no symmetric +32768 exists)
FULL_SCALE = 32768     # magnitude of the negative limit
BLOCK_FRAMES = 1024


def log_verbose(message: str) -> None:
    # flush=True makes every line a separate write(2) on fd 2, which is what
    # makes the pipe-full blocking observable in strace.
    print(f"[qc-scanner] pid={os.getpid()} {message}", file=sys.stderr, flush=True)


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(1 << 20)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def fail(code: str, message: str, exit_code: int = 2) -> int:
    result = {"ok": False, "error": {"code": code, "message": message}}
    sys.stdout.write(json.dumps(result, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    return exit_code


def scan_wav(path: Path, verbose: bool) -> dict[str, Any]:
    started = time.monotonic()
    if not path.is_file():
        return {"ok": False, "error": {"code": "file_not_found",
                                       "message": f"no such file: {path}"}}

    try:
        wf = wave.open(str(path), "rb")
    except (wave.Error, OSError, EOFError) as exc:
        return {"ok": False, "error": {"code": "not_a_wav",
                                       "message": f"cannot open WAV: {exc}"}}

    with wf:
        channels = wf.getnchannels()
        sample_width = wf.getsampwidth()
        sample_rate = wf.getframerate()
        compression = wf.getcomptype()
        header_frames = wf.getnframes()

        if compression != "NONE":
            return {"ok": False, "error": {
                "code": "unsupported_format",
                "message": f"compressed WAV ({compression}) is not supported; need PCM"}}
        if sample_width != 2:
            return {"ok": False, "error": {
                "code": "unsupported_format",
                "message": f"sample width is {sample_width} byte(s); need 16-bit (2 bytes)"}}
        if channels != 1:
            return {"ok": False, "error": {
                "code": "unsupported_format",
                "message": f"channel count is {channels}; need mono (1 channel)"}}
        if sample_rate <= 0:
            return {"ok": False, "error": {"code": "unsupported_format",
                                           "message": f"invalid sample rate {sample_rate}"}}

        sha256 = file_sha256(path)

        total_samples = 0
        pos_max_count = 0
        neg_min_count = 0
        first_positive_index = -1
        first_negative_index = -1
        peak_abs = 0
        peak_value = 0
        peak_index = -1
        chunk_no = 0

        while True:
            data = wf.readframes(BLOCK_FRAMES)
            if not data:
                break
            chunk_no += 1
            samples = array.array("h")
            try:
                samples.frombytes(data)
            except (ValueError, struct.error) as exc:
                return {"ok": False, "error": {"code": "decode_error",
                                               "message": f"PCM decode failed: {exc}"}}
            if sys.byteorder != "little":
                samples.byteswap()

            count = len(samples)
            c_pos = samples.count(POSITIVE_MAX)
            c_neg = samples.count(NEGATIVE_MIN)
            pos_max_count += c_pos
            neg_min_count += c_neg

            if first_positive_index < 0 and c_pos:
                first_positive_index = total_samples + samples.index(POSITIVE_MAX)
            if first_negative_index < 0 and c_neg:
                first_negative_index = total_samples + samples.index(NEGATIVE_MIN)

            chunk_hi = max(samples)
            chunk_lo = min(samples)
            chunk_peak = abs(chunk_hi)
            if abs(chunk_lo) > chunk_peak:
                chunk_peak = abs(chunk_lo)
            if chunk_peak > peak_abs:
                peak_abs = chunk_peak
                if abs(chunk_hi) >= abs(chunk_lo):
                    peak_value = chunk_hi
                    peak_index = total_samples + samples.index(chunk_hi)
                else:
                    peak_value = chunk_lo
                    peak_index = total_samples + samples.index(chunk_lo)

            total_samples += count
            if verbose:
                scanned = total_samples
                log_verbose(
                    f"chunk={chunk_no:06d} block_samples={count} scanned={scanned}/"
                    f"{header_frames} peak_abs={peak_abs} "
                    f"at_+32767={pos_max_count} at_-32768={neg_min_count} "
                    f"elapsed={time.monotonic() - started:.3f}s"
                )

    elapsed = time.monotonic() - started
    limit_total = pos_max_count + neg_min_count
    report: dict[str, Any] = {
        "ok": True,
        "wav_path": str(path),
        "sha256": sha256,
        "format": {
            "channels": channels,
            "sample_width_bytes": sample_width,
            "sample_rate_hz": sample_rate,
            "compression": compression,
        },
        "header_frames": header_frames,
        "samples_scanned": total_samples,
        "duration_seconds": round(total_samples / sample_rate, 6) if sample_rate else None,
        "absolute_peak": peak_abs,
        "peak_sample_value": peak_value,
        "peak_sample_index": peak_index,
        "full_scale_magnitude": FULL_SCALE,
        "peak_percent_of_full_scale": round(100.0 * peak_abs / FULL_SCALE, 4),
        "clipping": {
            "positive_limit_value": POSITIVE_MAX,
            "negative_limit_value": NEGATIVE_MIN,
            "at_positive_max_32767": pos_max_count,
            "at_negative_minus_32768": neg_min_count,
            "at_limits_total": limit_total,
            "first_positive_index": first_positive_index,
            "first_negative_index": first_negative_index,
            "clipped": limit_total > 0,
        },
        "scanner": {
            "pid": os.getpid(),
            "python": sys.version.split()[0],
            "block_samples": BLOCK_FRAMES,
            "chunks": chunk_no,
            "elapsed_seconds": round(elapsed, 4),
        },
    }
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Scan a 16-bit mono PCM WAV for clipping.")
    parser.add_argument("wav_path", help="path to the .wav file")
    parser.add_argument(
        "--verbose",
        action="store_true",
        default=os.environ.get("QC_SCANNER_VERBOSE", "") not in ("", "0", "false", "False"),
        help="emit per-block progress lines on stderr (can fill a pipe)",
    )
    args = parser.parse_args(argv)

    path = Path(args.wav_path)
    try:
        result = scan_wav(path, args.verbose)
    except Exception as exc:  # noqa: BLE001 - scanner must never die without a JSON verdict
        return fail("scanner_crash", f"{type(exc).__name__}: {exc}", exit_code=3)

    sys.stdout.write(json.dumps(result, ensure_ascii=False, sort_keys=True) + "\n")
    sys.stdout.flush()
    if not result.get("ok"):
        code = result.get("error", {}).get("code")
        return 2 if code in ("file_not_found", "not_a_wav", "unsupported_format", "decode_error") else 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
