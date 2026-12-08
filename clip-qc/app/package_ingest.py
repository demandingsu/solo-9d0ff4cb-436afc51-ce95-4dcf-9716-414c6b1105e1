"""Streaming package (ZIP) intake and per-entry WAV validation.

The recorder hands over one ZIP per recording session; each archive member is a
16-bit mono PCM WAV with a distinct filename.  This module turns an uploaded
archive into either:

* a validated, fully extracted staging directory (only then may jobs be
  created and scanner subprocesses spawned), or
* a :class:`PackageRejected` that says whether the *package* itself is broken
  (truncated ZIP, bad entry CRC, unsafe structure, ...) or one *entry* is bad
  (declared audio frames missing, not 16-bit mono PCM, ...).

Memory contract
---------------
Nothing here accumulates file content in memory.  The upload is spooled to a
staging file in fixed chunks, each ZIP member is streamed through
``ZipExtFile.read(chunk)`` into its own staging file, and WAV validation only
reads the 44-ish byte RIFF headers plus the on-disk chunk offsets.  A
4 x 32 MiB package therefore never needs more than the configured chunk size
of resident file data at any point.
"""

from __future__ import annotations

import os
import struct
import zipfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO

# Streaming chunk size for every copy/decompress loop (1 MiB).
CHUNK_SIZE = 1 << 20

# Hard safety rails; the normal recorder package is a handful of WAV members.
DEFAULT_MAX_ENTRIES = 64
# A single member may not claim more than 2 GiB of PCM in the central directory.
DEFAULT_MAX_ENTRY_BYTES = 2 * 1024 ** 3


class PackageRejected(Exception):
    """Raised when an uploaded package cannot be accepted.

    ``scope`` distinguishes a damaged archive (``"package"``) from a single
    faulty member (``"entry"``).  ``entry`` is the offending member name when
    the failure can be attributed to one.
    """

    def __init__(self, scope: str, reason: str, message: str,
                 entry: str | None = None, details: dict | None = None):
        if scope not in ("package", "entry"):
            raise ValueError(f"invalid scope: {scope}")
        self.scope = scope
        self.reason = reason
        self.message = message
        self.entry = entry
        self.details = details or {}
        super().__init__(message)

    def to_detail(self) -> dict:
        return {
            "code": "package_rejected",
            "scope": self.scope,
            "reason": self.reason,
            "message": self.message,
            "entry": self.entry,
            "details": self.details,
        }


@dataclass(frozen=True)
class WavSpec:
    """Header-level verdict for one extracted WAV member."""

    channels: int
    sample_rate: int
    sample_width_bytes: int
    format_tag: int
    declared_frames: int
    actual_frames: int
    declared_data_bytes: int
    actual_data_bytes: int


@dataclass
class ValidatedEntry:
    name: str
    staged_path: Path
    wav: WavSpec
    position: int


@dataclass
class ValidatedPackage:
    zip_path: Path
    extract_dir: Path
    entries: list[ValidatedEntry] = field(default_factory=list)


# --------------------------------------------------------------------- upload
def spool_upload(fileobj: BinaryIO, dest: Path, max_bytes: int) -> int:
    """Stream an uploaded file object to ``dest`` without loading it in memory.

    Raises :class:`PackageRejected` (``package / too_large``) once the upload
    exceeds ``max_bytes``; the partial file is removed by the caller's
    cleanup, but we stop reading immediately.
    """
    written = 0
    try:
        with open(dest, "wb") as out:
            while True:
                chunk = fileobj.read(CHUNK_SIZE)
                if not chunk:
                    break
                written += len(chunk)
                if written > max_bytes:
                    raise PackageRejected(
                        "package", "too_large",
                        f"upload exceeds the {max_bytes} byte package limit "
                        f"(at least {written} bytes received)",
                        details={"limit_bytes": max_bytes, "received_bytes": written},
                    )
                out.write(chunk)
    except OSError as exc:
        raise PackageRejected(
            "package", "spool_failed", f"cannot stage upload: {exc}",
        ) from exc
    if written == 0:
        raise PackageRejected("package", "empty_upload", "uploaded package is empty")
    return written


# --------------------------------------------------------------- WAV parsing
def _read_exact(handle: BinaryIO, size: int, what: str, entry: str) -> bytes:
    data = handle.read(size)
    if len(data) != size:
        raise PackageRejected(
            "entry", "wav_malformed",
            f"{entry}: truncated {what}: needed {size} bytes, got {len(data)}",
            entry=entry,
        )
    return data


def validate_wav_file(path: Path, entry: str) -> WavSpec:
    """Parse the RIFF/WAVE headers and verify the declared audio frames exist.

    Only headers and file offsets are inspected; PCM payload is never decoded
    here (the scanner subprocess owns the numerical scan).  A member whose
    data chunk declares more frames than physically present fails with
    ``entry / wav_missing_frames``.
    """
    try:
        file_size = path.stat().st_size
    except OSError as exc:
        raise PackageRejected(
            "entry", "wav_malformed", f"{entry}: cannot stat staged file: {exc}",
            entry=entry,
        ) from exc
    if file_size < 44:
        raise PackageRejected(
            "entry", "wav_malformed",
            f"{entry}: only {file_size} bytes, smaller than a minimal WAV header",
            entry=entry, details={"file_size": file_size},
        )

    try:
        with open(path, "rb") as handle:
            if _read_exact(handle, 4, "RIFF id", entry) != b"RIFF":
                raise PackageRejected(
                    "entry", "not_a_wav",
                    f"{entry}: file does not start with RIFF id", entry=entry,
                )
            struct.unpack("<I", _read_exact(handle, 4, "RIFF size", entry))
            if _read_exact(handle, 4, "WAVE id", entry) != b"WAVE":
                raise PackageRejected(
                    "entry", "not_a_wav",
                    f"{entry}: RIFF file is not a WAVE container", entry=entry,
                )

            fmt_body: bytes | None = None
            data_offset = -1
            data_size = -1
            fmt_seen = 0
            data_seen = 0

            while True:
                header = handle.read(8)
                if not header:
                    break
                if len(header) != 8:
                    raise PackageRejected(
                        "entry", "wav_malformed",
                        f"{entry}: dangling {len(header)}-byte chunk header",
                        entry=entry,
                    )
                chunk_id, chunk_size = struct.unpack("<4sI", header)
                chunk_start = handle.tell()
                if chunk_id == b"fmt ":
                    fmt_seen += 1
                    if fmt_seen > 1:
                        raise PackageRejected(
                            "entry", "wav_malformed",
                            f"{entry}: multiple fmt chunks", entry=entry,
                        )
                    fmt_body = _read_exact(handle, min(chunk_size, 16),
                                           "fmt chunk", entry)
                elif chunk_id == b"data":
                    data_seen += 1
                    if data_seen > 1:
                        raise PackageRejected(
                            "entry", "wav_malformed",
                            f"{entry}: multiple data chunks", entry=entry,
                        )
                    data_offset = chunk_start
                    data_size = chunk_size

                # Skip the remainder of this chunk, honouring RIFF word
                # alignment (odd-sized chunks carry one padding byte).
                aligned_total = chunk_size + (chunk_size & 1)
                handle.seek(chunk_start + aligned_total)
                # A chunk header claimed space past end-of-file: stop walking.
                if handle.tell() > file_size:
                    break

            if fmt_body is None or len(fmt_body) < 16:
                raise PackageRejected(
                    "entry", "wav_malformed",
                    f"{entry}: missing or incomplete fmt chunk", entry=entry,
                )
            if data_offset < 0:
                raise PackageRejected(
                    "entry", "wav_malformed",
                    f"{entry}: no data chunk", entry=entry,
                )

            (format_tag, channels, sample_rate, avg_bytes_per_sec,
             block_align, bits_per_sample) = struct.unpack("<HHIIHH", fmt_body)

            if format_tag != 1:
                raise PackageRejected(
                    "entry", "wav_unsupported_format",
                    f"{entry}: compression tag {format_tag}; need PCM (1)",
                    entry=entry, details={"wFormatTag": format_tag},
                )
            if channels != 1:
                raise PackageRejected(
                    "entry", "wav_unsupported_format",
                    f"{entry}: channel count is {channels}; need mono (1 channel)",
                    entry=entry, details={"channels": channels},
                )
            if bits_per_sample != 16:
                raise PackageRejected(
                    "entry", "wav_unsupported_format",
                    f"{entry}: sample width is {bits_per_sample} bits; need 16-bit",
                    entry=entry, details={"bits_per_sample": bits_per_sample},
                )
            if block_align != 2:
                raise PackageRejected(
                    "entry", "wav_unsupported_format",
                    f"{entry}: block align {block_align}; expected 2 for 16-bit mono",
                    entry=entry, details={"block_align": block_align},
                )
            if sample_rate == 0 or avg_bytes_per_sec != sample_rate * 2:
                raise PackageRejected(
                    "entry", "wav_malformed",
                    f"{entry}: inconsistent fmt header "
                    f"(rate={sample_rate}, avg_bytes/sec={avg_bytes_per_sec})",
                    entry=entry,
                )
            if data_size & 1:
                raise PackageRejected(
                    "entry", "wav_malformed",
                    f"{entry}: data chunk has an odd byte count {data_size}",
                    entry=entry, details={"data_bytes": data_size},
                )

            actual_data_bytes = max(0, min(data_size, file_size - data_offset))
            declared_frames = data_size // 2
            actual_frames = actual_data_bytes // 2

            if actual_data_bytes < data_size:
                missing_frames = declared_frames - actual_frames
                raise PackageRejected(
                    "entry", "wav_missing_frames",
                    f"{entry}: header declares {declared_frames} frames but only "
                    f"{actual_frames} are present ({missing_frames} frame(s) missing)",
                    entry=entry,
                    details={
                        "declared_frames": declared_frames,
                        "actual_frames": actual_frames,
                        "missing_frames": missing_frames,
                        "declared_data_bytes": data_size,
                        "actual_data_bytes": actual_data_bytes,
                    },
                )
    except struct.error as exc:
        raise PackageRejected(
            "entry", "wav_malformed", f"{entry}: cannot parse RIFF headers: {exc}",
            entry=entry,
        ) from exc

    return WavSpec(
        channels=channels,
        sample_rate=sample_rate,
        sample_width_bytes=bits_per_sample // 8,
        format_tag=format_tag,
        declared_frames=declared_frames,
        actual_frames=actual_frames,
        declared_data_bytes=data_size,
        actual_data_bytes=actual_data_bytes,
    )


# --------------------------------------------------------------- ZIP parsing
def _safe_member_name(info: zipfile.ZipInfo) -> str:
    """Return the member name only when it is a flat, safe relative path."""
    raw = info.filename
    if not raw:
        raise PackageRejected(
            "package", "unsafe_entry_name", "archive contains an empty entry name",
        )
    # Normalise Windows separators; reject any directory traversal/abs path.
    normalized = raw.replace("\\", "/")
    parts = normalized.split("/")
    if info.is_dir() or normalized.endswith("/"):
        raise PackageRejected(
            "package", "nested_entry",
            f"directory entries are not accepted: {raw!r}", entry=raw,
        )
    if len(parts) != 1:
        raise PackageRejected(
            "package", "nested_entry",
            f"only flat archive members are accepted, got path: {raw!r}",
            entry=raw,
        )
    name = parts[0]
    if name in ("", ".", "..") or name.startswith(".") or ":" in name:
        raise PackageRejected(
            "package", "unsafe_entry_name",
            f"unsafe archive member name: {raw!r}", entry=raw,
        )
    return name


def _classify_zip_error(exc: Exception, entry: str | None) -> PackageRejected:
    """Map zipfile's exceptions onto the package/entry error vocabulary."""
    text = str(exc).lower()
    if "crc" in text:
        return PackageRejected(
            "package", "entry_crc_mismatch",
            f"CRC-32 mismatch for member {entry!r}: content does not match the "
            f"central directory checksum; archive is corrupt",
            entry=entry,
        )
    if "truncat" in text or "eof" in text or "underflow" in text:
        return PackageRejected(
            "package", "zip_truncated",
            f"ZIP archive is truncated while reading member {entry!r}: "
            f"{exc}",
            entry=entry,
        )
    return PackageRejected(
        "package", "zip_structure",
        f"malformed ZIP structure while reading member {entry!r}: {exc}",
        entry=entry,
    )


def validate_package_zip(
    zip_path: Path,
    extract_dir: Path,
    *,
    max_entries: int = DEFAULT_MAX_ENTRIES,
    max_entry_bytes: int = DEFAULT_MAX_ENTRY_BYTES,
    max_total_bytes: int | None = None,
) -> ValidatedPackage:
    """Validate a spooled ZIP end to end and stream every member to disk.

    Structural archive failures (truncation, CRC, layout) are reported with
    ``scope='package'``; WAV content failures are ``scope='entry'`` and carry
    the member name.  The first failure aborts validation; nothing is returned
    and the caller discards the staging directory.
    """
    extract_dir.mkdir(parents=True, exist_ok=True)

    try:
        zf = zipfile.ZipFile(zip_path, "r", allowZip64=True)
    except (zipfile.BadZipFile, EOFError) as exc:
        # Distinguish "cut short" from "not a ZIP at all". A truncated ZIP
        # still begins with a local file header (PK\x03\x04) or an
        # empty/spanned archive signature (PK\x05\x06 / PK\x07\x08), while a
        # foreign file format does not.
        # Bounded reads only: a truncated upload can itself be huge, and the
        # memory budget must hold on the rejection path too.
        try:
            with open(zip_path, "rb") as probe:
                head = probe.read(4)
                probe.seek(0, os.SEEK_END)
                size = probe.tell()
                probe.seek(max(0, size - 65557))
                tail = probe.read(65557)
            looks_truncated = (
                head[:2] == b"PK" and b"PK\x05\x06" not in tail
            )
        except OSError:
            looks_truncated = False
        if looks_truncated:
            raise PackageRejected(
                "package", "zip_truncated",
                "ZIP archive is truncated: it starts with a ZIP entry but its "
                "end-of-central-directory record is missing (upload cut short?)",
            ) from exc
        raise PackageRejected(
            "package", "not_a_zip",
            f"upload is not a readable ZIP archive: {exc}",
        ) from exc

    with zf:
        try:
            infos = zf.infolist()
        except (zipfile.BadZipFile, EOFError) as exc:
            raise _classify_zip_error(exc, None) from exc
        if not infos:
            raise PackageRejected(
                "package", "empty_package", "archive contains no entries",
            )
        if len(infos) > max_entries:
            raise PackageRejected(
                "package", "too_many_entries",
                f"archive has {len(infos)} members; limit is {max_entries}",
                details={"entry_count": len(infos), "limit": max_entries},
            )

        # Phase 1: central-directory structure checks (no payload read yet).
        names: set[str] = set()
        total_uncompressed = 0
        for info in infos:
            name = _safe_member_name(info)
            if name in names:
                raise PackageRejected(
                    "package", "duplicate_entry",
                    f"duplicate archive member name: {name!r}", entry=name,
                )
            names.add(name)
            if not name.lower().endswith(".wav"):
                raise PackageRejected(
                    "package", "non_wav_entry",
                    f"member {name!r} is not a .wav file", entry=name,
                )
            if info.flag_bits & 0x1:
                raise PackageRejected(
                    "package", "encrypted_entry",
                    f"encrypted archive members are not supported: {name!r}",
                    entry=name,
                )
            if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                raise PackageRejected(
                    "package", "entry_unsupported_compression",
                    f"member {name!r} uses compression type {info.compress_type}; "
                    f"only stored/deflated ZIP members are accepted",
                    entry=name, details={"compress_type": info.compress_type},
                )
            if info.file_size > max_entry_bytes:
                raise PackageRejected(
                    "package", "too_large",
                    f"member {name!r} declares {info.file_size} bytes; "
                    f"per-entry limit is {max_entry_bytes}",
                    entry=name,
                    details={"entry_bytes": info.file_size,
                             "limit_bytes": max_entry_bytes},
                )
            total_uncompressed += info.file_size
            if max_total_bytes is not None and total_uncompressed > max_total_bytes:
                raise PackageRejected(
                    "package", "too_large",
                    f"archive uncompressed size exceeds {max_total_bytes} bytes",
                    details={"total_bytes": total_uncompressed,
                             "limit_bytes": max_total_bytes},
                )

        result = ValidatedPackage(zip_path=zip_path, extract_dir=extract_dir)

        # Phase 2: stream each member out (CRC/truncation surface here), then
        # phase 3: validate the WAV headers of the staged file.
        for position, info in enumerate(infos):
            name = info.filename.replace("\\", "/")
            staged = extract_dir / name
            try:
                with zf.open(info, "r") as member, open(staged, "wb") as dst:
                    while True:
                        try:
                            chunk = member.read(CHUNK_SIZE)
                        except (zipfile.BadZipFile, EOFError, zlib.error) as exc:
                            raise _classify_zip_error(exc, name) from exc
                        if not chunk:
                            break
                        dst.write(chunk)
            except PackageRejected:
                raise
            except (zipfile.BadZipFile, EOFError, RuntimeError, OSError) as exc:
                # ZipExtFile verifies CRC-32 on close; a mismatch or a
                # truncated member reaches us here as BadZipFile.
                raise _classify_zip_error(exc, name) from exc

            if staged.stat().st_size != info.file_size:
                raise PackageRejected(
                    "package", "zip_truncated",
                    f"member {name!r} yielded {staged.stat().st_size} bytes but its "
                    f"central directory entry declares {info.file_size}; archive truncated",
                    entry=name,
                    details={"expected_bytes": info.file_size,
                             "actual_bytes": staged.stat().st_size},
                )

            spec = validate_wav_file(staged, name)
            result.entries.append(ValidatedEntry(
                name=name, staged_path=staged, wav=spec, position=position,
            ))

        return result


def cleanup_staging(path: Path) -> None:
    """Best-effort removal of a staging tree (partial uploads included)."""
    if not path.exists():
        return
    for root, dirs, files in os.walk(path, topdown=False):
        for fname in files:
            try:
                os.unlink(Path(root) / fname)
            except OSError:
                pass
        for dname in dirs:
            try:
                os.rmdir(Path(root) / dname)
            except OSError:
                pass
    try:
        path.rmdir()
    except OSError:
        pass
