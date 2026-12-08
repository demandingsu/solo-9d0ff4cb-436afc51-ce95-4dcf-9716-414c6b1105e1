"""Unit tests for streaming package intake and WAV header validation.

Covers the acceptance path and every rejection vocabulary the API promises:
truncated ZIP and entry CRC mismatch are *package* damage; missing declared
audio frames, non-PCM/non-mono/non-16-bit members and unsafe archive layout
are attributed precisely (entry name vs. package structure).
"""

from __future__ import annotations

import io
import os
import struct
import sys
import tempfile
import unittest
import wave
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.package_ingest import (  # noqa: E402
    PackageRejected,
    spool_upload,
    validate_package_zip,
    validate_wav_file,
)
from tools import make_package_fixtures as mpf  # noqa: E402

PACKAGES = ROOT / "samples" / "packages"


def wav_bytes(frames: int, rate: int = 16000, *, channels: int = 1,
              width: int = 2, fmt_tag: int = 1) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(width)
        wf.setframerate(rate)
        payload = bytes(range(256)) * 8
        wf.writeframes((payload * (frames * channels * width // len(payload) + 1))
                       [: frames * channels * width])
    if fmt_tag != 1:
        raw = bytearray(buf.getvalue())
        struct.pack_into("<H", raw, 20, fmt_tag)
        return bytes(raw)
    return buf.getvalue()


class WavValidationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="pkg-wav-")
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _write(self, name: str, data: bytes) -> Path:
        path = self.dir / name
        path.write_bytes(data)
        return path

    def test_good_wav_header(self):
        path = self._write("a.wav", wav_bytes(1000))
        spec = validate_wav_file(path, "a.wav")
        self.assertEqual(spec.channels, 1)
        self.assertEqual(spec.sample_width_bytes, 2)
        self.assertEqual(spec.declared_frames, 1000)
        self.assertEqual(spec.actual_frames, 1000)

    def test_missing_frame_is_entry_error_with_crc_ok_header(self):
        good = wav_bytes(500)
        raw = bytearray(good)
        # Header still declares 500 frames; drop the final 2-byte frame.
        self.assertEqual(struct.unpack_from("<I", raw, 40)[0], 1000)
        short = self._write("short.wav", bytes(raw[:-2]))
        with self.assertRaises(PackageRejected) as ctx:
            validate_wav_file(short, "short.wav")
        exc = ctx.exception
        self.assertEqual(exc.scope, "entry")
        self.assertEqual(exc.reason, "wav_missing_frames")
        self.assertEqual(exc.entry, "short.wav")
        self.assertEqual(exc.details["missing_frames"], 1)
        self.assertEqual(exc.details["actual_frames"], 499)

    def test_not_riff_rejected(self):
        path = self._write("x.wav", b"not a wav file at all" * 4)
        with self.assertRaises(PackageRejected) as ctx:
            validate_wav_file(path, "x.wav")
        self.assertEqual(ctx.exception.reason, "not_a_wav")
        self.assertEqual(ctx.exception.scope, "entry")

    def test_stereo_and_u8_rejected(self):
        stereo = self._write("s.wav", wav_bytes(100, channels=2))
        with self.assertRaises(PackageRejected) as ctx:
            validate_wav_file(stereo, "s.wav")
        self.assertEqual(ctx.exception.reason, "wav_unsupported_format")
        u8 = self._write("u.wav", wav_bytes(100, width=1))
        with self.assertRaises(PackageRejected) as ctx:
            validate_wav_file(u8, "u.wav")
        self.assertEqual(ctx.exception.reason, "wav_unsupported_format")

    def test_compressed_wav_rejected(self):
        path = self._write("c.wav", wav_bytes(100, fmt_tag=0xFFFE))
        with self.assertRaises(PackageRejected) as ctx:
            validate_wav_file(path, "c.wav")
        self.assertEqual(ctx.exception.reason, "wav_unsupported_format")


class ZipValidationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="pkg-zip-")
        self.dir = Path(self.tmp.name)
        self.extract = self.dir / "out"

    def tearDown(self):
        self.tmp.cleanup()

    def _validate(self, zip_path: Path):
        return validate_package_zip(zip_path, self.extract)

    def test_shipped_good_package_accepted(self):
        result = self._validate(PACKAGES / "session_good.zip")
        self.assertEqual(len(result.entries), 4)
        names = [e.name for e in result.entries]
        self.assertEqual(len(set(names)), 4)
        for entry in result.entries:
            self.assertTrue(entry.staged_path.is_file())
            self.assertEqual(entry.wav.channels, 1)
            self.assertEqual(entry.wav.actual_frames, entry.wav.declared_frames)

    def test_missing_frame_package_rejected_as_entry(self):
        with self.assertRaises(PackageRejected) as ctx:
            self._validate(PACKAGES / "session_missing_frame.zip")
        exc = ctx.exception
        self.assertEqual(exc.scope, "entry")
        self.assertEqual(exc.reason, "wav_missing_frames")
        self.assertEqual(exc.entry,
                         "recorder01_sessionA_seg04_16k_mono_s16.wav")
        self.assertEqual(exc.details["missing_frames"], 1)

    def test_truncated_zip_is_package_damage(self):
        with self.assertRaises(PackageRejected) as ctx:
            self._validate(PACKAGES / "corrupt_truncated.zip")
        self.assertEqual(ctx.exception.scope, "package")
        self.assertEqual(ctx.exception.reason, "zip_truncated")

    def test_foreign_file_is_not_a_zip_not_truncated(self):
        foreign = self.dir / "foreign.zip"
        foreign.write_bytes(b"this is definitely not a zip archive" * 4)
        with self.assertRaises(PackageRejected) as ctx:
            self._validate(foreign)
        self.assertEqual(ctx.exception.scope, "package")
        self.assertEqual(ctx.exception.reason, "not_a_zip")

    def test_crc_mismatch_is_package_damage_with_entry_name(self):
        with self.assertRaises(PackageRejected) as ctx:
            self._validate(PACKAGES / "corrupt_crc.zip")
        exc = ctx.exception
        self.assertEqual(exc.scope, "package")
        self.assertEqual(exc.reason, "entry_crc_mismatch")
        self.assertTrue(exc.entry and exc.entry.endswith(".wav"))

    def test_nested_and_traversal_entries_rejected(self):
        zip_path = self.dir / "nested.zip"
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("dir/inside.wav", wav_bytes(10))
        with self.assertRaises(PackageRejected) as ctx:
            self._validate(zip_path)
        self.assertEqual(ctx.exception.scope, "package")
        self.assertEqual(ctx.exception.reason, "nested_entry")

        evil = self.dir / "evil.zip"
        with zipfile.ZipFile(evil, "w") as zf:
            zf.writestr("../escape.wav", wav_bytes(10))
        with self.assertRaises(PackageRejected) as ctx:
            validate_package_zip(evil, self.dir / "out2")
        self.assertEqual(ctx.exception.reason, "nested_entry")

    def test_non_wav_and_duplicate_names_rejected(self):
        bad = self.dir / "txt.zip"
        with zipfile.ZipFile(bad, "w") as zf:
            zf.writestr("notes.txt", "hello")
        with self.assertRaises(PackageRejected) as ctx:
            self._validate(bad)
        self.assertEqual(ctx.exception.reason, "non_wav_entry")

        dup = self.dir / "dup.zip"
        with zipfile.ZipFile(dup, "w") as zf:
            zf.writestr("a.wav", wav_bytes(10))
            zf.writestr("a.wav", wav_bytes(20))
        with self.assertRaises(PackageRejected) as ctx:
            self._validate(dup)
        self.assertEqual(ctx.exception.reason, "duplicate_entry")

    def test_empty_archive_rejected(self):
        empty = self.dir / "empty.zip"
        with zipfile.ZipFile(empty, "w"):
            pass
        with self.assertRaises(PackageRejected) as ctx:
            self._validate(empty)
        self.assertEqual(ctx.exception.reason, "empty_package")

    def test_spool_enforces_size_limit(self):
        dest = self.dir / "up.zip"
        with self.assertRaises(PackageRejected) as ctx:
            spool_upload(io.BytesIO(b"x" * 50), dest, max_bytes=10)
        self.assertEqual(ctx.exception.reason, "too_large")
        self.assertFalse(dest.exists() and dest.stat().st_size > 10)


class LargePackageMemoryShapeTests(unittest.TestCase):
    """The streaming path must handle a 4 x 32 MiB PCM package from disk."""

    def test_large_package_validates_without_accumulating(self):
        tmp = tempfile.TemporaryDirectory(prefix="pkg-large-")
        self.addCleanup(tmp.cleanup)
        out = Path(tmp.name)
        good_zip, _ = mpf.build_good_package(out, segments=4,
                                             frames=32 * 1024 * 1024 // 2)
        extract = out / "extract"
        result = validate_package_zip(good_zip, extract)
        self.assertEqual(len(result.entries), 4)
        for entry in result.entries:
            self.assertEqual(entry.wav.actual_data_bytes, 32 * 1024 * 1024)
            self.assertEqual(entry.wav.declared_frames,
                             entry.wav.actual_frames)


if __name__ == "__main__":
    unittest.main(verbosity=2)
