#!/usr/bin/env python3
"""Build the recorder-session ZIP package fixtures used by the package API.

Two packages are shipped under ``samples/packages``:

* ``session_good.zip``      - four distinct-named 16-bit mono PCM WAV segments,
                              every header fully satisfied; this package must be
                              accepted and yield four jobs.
* ``session_missing_frame.zip`` - same contents, but the final segment declares
                              one extra frame in its RIFF header while keeping a
                              *valid* ZIP CRC (the WAV payload itself is one
                              frame short). The package must be rejected with
                              ``scope=entry`` and ``reason=wav_missing_frames``.

Corrupted-archive samples (truncated ZIP, entry CRC mismatch) are deliberately
built on demand by the self-test instead of shipped, because their contents are
derived from the good package; the helpers below also support standalone use:

    python -I tools/make_package_fixtures.py --out samples/packages
    python -I tools/make_package_fixtures.py --out samples/packages \\
        --rss-package --segments 4 --segment-mib 32

A machine-readable ``EXPECTED.json`` records the exact per-segment peak and
clipping counts so tests can assert that package orders and one-by-one uploads
produce identical scan results.
"""

from __future__ import annotations

import argparse
import array
import hashlib
import json
import math
import struct
import wave
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PACKAGES_DIR = ROOT / "samples" / "packages"

POS = 32767
NEG = -32768
RATE = 16000
# Each shipped segment is short (0.5 s) so the fixtures stay tiny; the RSS
# exercise builds large segments on demand.
SHIPPED_FRAMES = RATE // 2


def segment_samples(index: int, frames: int) -> array.array:
    """Deterministic 16-bit mono samples, different per segment.

    Segments 0 and 2 contain exact limit hits (clipping), the others stay below
    full scale, so both the peak and the clipping counters have something to
    distinguish.
    """
    arr = array.array("h")
    for i in range(frames):
        if index == 0:
            # 200 x +32767 then 200 x -32768, tail is a low-amplitude sine.
            if i < 200:
                arr.append(POS)
            elif i < 400:
                arr.append(NEG)
            else:
                arr.append(int(1500 * math.sin(2 * math.pi * 330 * i / RATE)))
        elif index == 1:
            arr.append(int(12000 * math.sin(2 * math.pi * 440 * i / RATE)))
        elif index == 2:
            # Hard square at the limits for the first 800 frames.
            if i < 800:
                arr.append(POS if i % 2 == 0 else NEG)
            else:
                arr.append(int(2500 * math.sin(2 * math.pi * 523 * i / RATE)))
        else:
            arr.append(int(8000 * math.sin(2 * math.pi * 660 * i / RATE)))
    return arr


def stats_for(arr: array.array) -> dict:
    pos = arr.count(POS)
    neg = arr.count(NEG)
    peak = max(abs(max(arr)), abs(min(arr))) if len(arr) else 0
    return {
        "frames": len(arr),
        "absolute_peak": peak,
        "at_positive_max_32767": pos,
        "at_negative_minus_32768": neg,
        "at_limits_total": pos + neg,
        "sha256": hashlib.sha256(arr.tobytes()).hexdigest(),
    }


def write_wav(path: Path, arr: array.array, rate: int = RATE) -> None:
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        block = 8192
        for i in range(0, len(arr), block):
            wf.writeframes(arr[i:i + block].tobytes())


def build_segment(work: Path, index: int, frames: int,
                  drop_last_frame: bool = False) -> tuple[str, array.array]:
    arr = segment_samples(index, frames)
    name = f"recorder01_sessionA_seg{index + 1:02d}_16k_mono_s16.wav"
    if drop_last_frame:
        # Keep the WAV header claiming the original frame count; only the
        # payload loses its final frame (2 bytes), so the ZIP CRC stays valid
        # while the WAV is one frame short.
        path = work / name
        write_wav(path, arr)
        raw = bytearray(path.read_bytes())
        # data chunk size is the last 4-byte little-endian length field before
        # the payload; wave writes a canonical 44-byte header, so the data
        # size lives at bytes 40..44 and the payload starts at offset 44.
        data_size = struct.unpack_from("<I", raw, 40)[0]
        assert data_size == frames * 2, (data_size, frames)
        del raw[-2:]
        path.write_bytes(bytes(raw))
        return name, arr
    write_wav(work / name, arr)
    return name, arr


def build_good_package(out: Path, segments: int = 4,
                       frames: int = SHIPPED_FRAMES,
                       compression: int = zipfile.ZIP_DEFLATED) -> dict:
    work = out / "_build_good"
    work.mkdir(parents=True, exist_ok=True)
    expected: dict[str, "segments"] = {}
    zip_path = out / "session_good.zip"
    with zipfile.ZipFile(zip_path, "w", compression=compression,
                         compresslevel=6 if compression == zipfile.ZIP_DEFLATED else None) as zf:
        for index in range(segments):
            name, arr = build_segment(work, index, frames)
            zf.write(work / name, arcname=name)
            expected[name] = stats_for(arr)
            expected[name]["position"] = index
    for child in work.iterdir():
        child.unlink()
    work.rmdir()
    return zip_path, expected


def build_missing_frame_package(out: Path, frames: int = SHIPPED_FRAMES) -> Path:
    """Good ZIP (CRC valid) whose final WAV is one declared frame short."""
    work = out / "_build_missing"
    work.mkdir(parents=True, exist_ok=True)
    zip_path = out / "session_missing_frame.zip"
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED,
                         compresslevel=6) as zf:
        for index in range(4):
            name, _ = build_segment(
                work, index, frames, drop_last_frame=(index == 3))
            zf.write(work / name, arcname=name)
    for child in work.iterdir():
        child.unlink()
    work.rmdir()
    return zip_path


# ------------------------------------------------- corrupted archive builders
def build_truncated_zip(good_zip: Path, dest: Path) -> Path:
    """Cut the good archive mid-payload: central directory disappears."""
    data = good_zip.read_bytes()
    dest.write_bytes(data[: len(data) // 2])
    return dest


def flip_member_payload(good_zip: Path, dest: Path) -> Path:
    """Corrupt one member's deflate stream while its CRC-32 stays original.

    The local header and central directory keep the member's original CRC-32
    and length fields; only a byte well inside the compressed payload is
    flipped. Decompression then yields altered data (or an inflate error), so
    the verifier must report ``entry_crc_mismatch`` for that member.
    """
    raw = bytearray(good_zip.read_bytes())
    with zipfile.ZipFile(good_zip, "r") as zf:
        info = zf.infolist()[0]
        header_offset = info.header_offset
        name = info.filename.encode("utf-8")
    # Local file header: fixed 30 bytes + filename + extra field, then the
    # compressed payload begins. Flip a byte past the first few hundred bytes
    # so the deflate header itself stays parseable.
    payload_start = header_offset + 30 + len(name) + len(info.extra)
    flip_at = payload_start + 512
    raw[flip_at] ^= 0xFF
    dest.write_bytes(bytes(raw))
    return dest


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=PACKAGES_DIR)
    parser.add_argument("--segments", type=int, default=4)
    parser.add_argument("--segment-mib", type=float, default=None,
                        help="build an extra rss_exercise.zip with this many "
                             "MiB of PCM per segment (e.g. 32)")
    parser.add_argument("--rss-package", action="store_true",
                        help="alias that implies --segment-mib 32")
    parser.add_argument("--with-corrupt", action="store_true",
                        help="also emit truncated/CRC-mismatch archives for "
                             "manual inspection (tests build their own)")
    args = parser.parse_args()

    out: Path = args.out
    out.mkdir(parents=True, exist_ok=True)

    good_zip, expected = build_good_package(out, segments=args.segments)
    missing_zip = build_missing_frame_package(out)

    manifest = {
        "session_good.zip": {
            "segments": expected,
            "entry_count": len(expected),
            "expected_outcome": "accepted",
        },
        "session_missing_frame.zip": {
            "expected_outcome": "rejected",
            "reject_scope": "entry",
            "reject_reason": "wav_missing_frames",
            "reject_entry": "recorder01_sessionA_seg04_16k_mono_s16.wav",
            "note": "last segment payload is one frame short; ZIP CRC is valid",
        },
    }

    if args.rss_package or args.segment_mib is not None:
        mib = args.segment_mib or 32.0
        frames = int(mib * 1024 * 1024 / 2)
        rss_zip, rss_expected = build_good_package(
            out, segments=args.segments, frames=frames)
        rss_zip.rename(out / "rss_exercise.zip")
        manifest["rss_exercise.zip"] = {
            "segments": rss_expected,
            "segment_pcm_bytes": frames * 2,
            "entry_count": len(rss_expected),
            "expected_outcome": "accepted",
        }

    if args.with_corrupt:
        build_truncated_zip(good_zip, out / "corrupt_truncated.zip")
        flip_member_payload(good_zip, out / "corrupt_crc.zip")
        manifest["corrupt_truncated.zip"] = {
            "expected_outcome": "rejected", "reject_scope": "package",
            "reject_reason": "zip_truncated"}
        manifest["corrupt_crc.zip"] = {
            "expected_outcome": "rejected", "reject_scope": "package",
            "reject_reason": "entry_crc_mismatch"}

    (out / "EXPECTED.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8")
    print(f"package fixtures written to {out}")
    for name in sorted(p.name for p in out.iterdir() if p.suffix == ".zip"):
        size = (out / name).stat().st_size
        print(f"  {name}: {size} bytes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
