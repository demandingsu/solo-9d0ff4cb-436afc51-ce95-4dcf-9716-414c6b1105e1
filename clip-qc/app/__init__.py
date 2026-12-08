"""Clip-QC application package."""

__version__ = "2.1.0"

# Runtime release channel. The Dockerfile bakes QC_RELEASE via a build arg;
# the local rollback drill restarts the same code with QC_RELEASE=v1.
RELEASE_V2 = "v2"
RELEASE_V1 = "v1"

# Log pipeline modes for scanner subprocesses.
MODE_FILE = "file"                 # stderr -> per-attempt regular log file (safe)
MODE_PIPE_DRAIN = "pipe-drain"      # stderr=PIPE + dedicated reader thread (safe)
MODE_LEGACY_BLOCK = "legacy-block"  # stderr=PIPE, drained only after stdout (buggy)

LOG_MODES = (MODE_FILE, MODE_PIPE_DRAIN, MODE_LEGACY_BLOCK)
