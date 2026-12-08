#!/usr/bin/env python3
"""Generate the deterministic WAV fixtures used by the Clip-QC drill.

All fixtures are 16-bit PCM mono (except the deliberate negative cases).
Run with the isolated interpreter:

    python -I tools/make_fixtures.py --out samples
    python -I tools/make_fixtures.py --out /samples --only-missing

An EXPECTED.json alongside the WAVs records the exact clipping counts so the
self-test can assert scanner correctness without trusting the scanner itself.
"""

from __future__ import annotations

import argparse
import array
import json
import math
import wave
from pathlib import Path

POS = 32767
NEG = -32768


def write_s16_wav(path: Path, sample_rate: int, samples: list[int] | array.array) -> None:
    if isinstance(samples, list):
        arr = array.array("h", samples)
    else:
        arr = samples
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        # Write in chunks so the 120 s fixture does not build one giant bytes blob.
        block = 4096
        for i in range(0, len(arr), block):
            wf.writeframes(arr[i:i + block].tobytes())


def write_u8_wav(path: Path, sample_rate: int, values: list[int]) -> None:
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(1)  # 8-bit PCM is unsigned
        wf.setframerate(sample_rate)
        wf.writeframes(array.array("B", values).tobytes())


def write_stereo_s16_wav(path: Path, sample_rate: int, left: list[int], right: list[int]) -> None:
    interleaved = array.array("h")
    for l, r in zip(left, right):
        interleaved.append(l)
        interleaved.append(r)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(interleaved.tobytes())


def stats(samples) -> dict:
    if isinstance(samples, list):
        arr = array.array("h", samples)
    else:
        arr = samples
    pos = arr.count(POS)
    neg = arr.count(NEG)
    peak = max(abs(max(arr)), abs(min(arr))) if len(arr) else 0
    first_pos = arr.index(POS) if pos else -1
    first_neg = arr.index(NEG) if neg else -1
    return {
        "samples": len(arr),
        "absolute_peak": peak,
        "at_positive_max_32767": pos,
        "at_negative_minus_32768": neg,
        "at_limits_total": pos + neg,
        "first_positive_index": first_pos,
        "first_negative_index": first_neg,
    }


def gen_clipped_limits(out: Path) -> dict:
    """44.1 kHz / 1 s with hand-placed limit samples and a hard square tail.

    Layout (44100 frames):
      [0, 1000)      silence
      [1000, 2000)   +32767 x1000
      [2000, 3000)   -32768 x1000
      [3000, 44100)  alternating +32767 / -32768 (41100 frames = 20550 pairs)
    => +32767: 21550, -32768: 21550, peak 32768.
    """
    rate = 44100
    samples = [0] * 1000
    samples += [POS] * 1000
    samples += [NEG] * 1000
    tail_len = rate - 3000  # 41100, even
    for i in range(tail_len):
        samples.append(POS if i % 2 == 0 else NEG)
    assert len(samples) == rate
    path = out / "clipped_limits_44k1_mono_s16.wav"
    write_s16_wav(path, rate, samples)
    s = stats(samples)
    return {
        "file": path.name,
        "sample_rate_hz": rate,
        "channels": 1,
        "sample_width_bytes": 2,
        "duration_seconds": 1.0,
        **s,
    }


def gen_clean_sine(out: Path) -> dict:
    """16 kHz / 2 s 440 Hz sine at ~0.5 FS: peak near 16383, zero limit hits."""
    rate = 16000
    seconds = 2.0
    n = int(rate * seconds)
    amp = 16383
    arr = array.array("h")
    for i in range(n):
        arr.append(int(amp * math.sin(2.0 * math.pi * 440.0 * i / rate)))
    path = out / "clean_sine_16k_mono_s16.wav"
    write_s16_wav(path, rate, arr)
    return {
        "file": path.name,
        "sample_rate_hz": rate,
        "channels": 1,
        "sample_width_bytes": 2,
        "duration_seconds": seconds,
        **stats(arr),
        "note": "440 Hz sine at amplitude 16383; must report no samples at either limit",
    }


def gen_incident_stderr_clip(out: Path) -> dict:
    """The headline sample: 120 s @16 kHz so verbose per-block logs exceed the
    64 KiB stderr pipe, plus exact clipping markers for a verifiable report.

    Layout (1,920,000 frames):
      index 0..999      +32767 (1000)
      index 1000..1999  -32768 (1000)
      index 2000..end   440 Hz sine at amplitude 2000 (never reaches limits)
    """
    rate = 16000
    seconds = 120.0
    n = int(rate * seconds)
    arr = array.array("h", [POS] * 1000)
    arr.extend(array.array("h", [NEG] * 1000))
    start = len(arr)
    for i in range(start, n):
        arr.append(int(2000 * math.sin(2.0 * math.pi * 440.0 * i / rate)))
    assert len(arr) == n
    path = out / "incident_stderr_clip_16k_mono_s16.wav"
    write_s16_wav(path, rate, arr)
    info = {
        "file": path.name,
        "sample_rate_hz": rate,
        "channels": 1,
        "sample_width_bytes": 2,
        "duration_seconds": seconds,
        **stats(arr),
        "scanner_verbose": {
            "block_frames": 1024,
            "chunks": (n + 1023) // 1024,
            "note": "scanner --verbose emits one ~100-byte line per 1024 frames; "
                    "the resulting stderr is far above the 65536-byte pipe capacity",
        },
    }
    return info


def gen_negative_cases(out: Path) -> list[dict]:
    u8 = [128 + int(60 * math.sin(2 * math.pi * 220 * i / 8000)) for i in range(4000)]
    write_u8_wav(out / "pcm_u8_8k_mono.wav", 8000, u8)

    rate = 22050
    n = rate // 2
    left = [int(12000 * math.sin(2 * math.pi * 440 * i / rate)) for i in range(n)]
    right = [int(12000 * math.sin(2 * math.pi * 880 * i / rate)) for i in range(n)]
    write_stereo_s16_wav(out / "stereo_s16_22050.wav", rate, left, right)

    (out / "not_a_wav.wav").write_text(
        "This is deliberately not a WAV file.\n"
        "The scanner must reject it with code not_a_wav and exit 2.\n",
        encoding="utf-8",
    )
    return [
        {"file": "pcm_u8_8k_mono.wav", "expect_reject_code": "unsupported_format",
         "reason": "8-bit unsigned PCM is not 16-bit"},
        {"file": "stereo_s16_22050.wav", "expect_reject_code": "unsupported_format",
         "reason": "stereo is not mono"},
        {"file": "not_a_wav.wav", "expect_reject_code": "not_a_wav",
         "reason": "plain text with .wav extension"},
    ]


def main() -> int:
    default_out = Path(__file__).resolve().parent.parent / "samples"
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=default_out)
    parser.add_argument("--only-missing", action="store_true",
                        help="do not overwrite existing WAV fixtures (still write EXPECTED.json)")
    args = parser.parse_args()
    out: Path = args.out
    out.mkdir(parents=True, exist_ok=True)

    previous: dict = {}
    expected_path = out / "EXPECTED.json"
    if expected_path.is_file():
        try:
            previous = json.loads(expected_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            previous = {}

    def maybe(name: str, fn):
        target = out / name
        if args.only_missing and target.exists() and name in previous:
            print(f"skip existing {target}")
            return previous[name]
        return fn()

    expected = {
        "clipped_limits_44k1_mono_s16.wav": maybe(
            "clipped_limits_44k1_mono_s16.wav", lambda: gen_clipped_limits(out)),
        "clean_sine_16k_mono_s16.wav": maybe(
            "clean_sine_16k_mono_s16.wav", lambda: gen_clean_sine(out)),
        "incident_stderr_clip_16k_mono_s16.wav": maybe(
            "incident_stderr_clip_16k_mono_s16.wav", lambda: gen_incident_stderr_clip(out)),
    }
    expected["negative_cases"] = gen_negative_cases(out)
    (out / "EXPECTED.json").write_text(
        json.dumps(expected, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    print(f"fixtures written to {out}")
    for name, info in expected.items():
        if isinstance(info, dict) and "at_limits_total" in info:
            print(f"  {name}: peak={info['absolute_peak']} "
                  f"+32767={info['at_positive_max_32767']} "
                  f"-32768={info['at_negative_minus_32768']}")
        else:
            print(f"  {name}: {info}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
