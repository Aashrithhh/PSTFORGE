"""Security primitives: log redaction, archive safety, temp-file hygiene.

Every attachment is treated as hostile. Nothing in this module trusts
filenames, member paths, declared sizes, or compression metadata.
"""
from __future__ import annotations

import atexit
import contextlib
import logging
import os
import re
import shutil
import signal
import stat
import tempfile
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

_TEMP_PREFIX = "pstforge-tmp-"
_MAX_LOG_FIELD_CHARS = 512

# Redacting addresses in log text is defense-in-depth on top of the rule that
# log calls only reference email_id/attachment_id. (The no-regex rule applies
# to HTML stripping, not log scrubbing.)
_EMAIL_PATTERN = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


class RedactionFilter(logging.Filter):
    """Root-logger filter: scrub secrets and address-like strings, cap length.

    Registered secrets (the loaded API key) are replaced wherever they appear;
    email addresses are masked; oversized fields are truncated so a hostile
    subject/body can never be dumped wholesale by a careless log call.
    """

    def __init__(self, secrets: list[str] | None = None) -> None:
        super().__init__()
        self._secrets = [secret for secret in (secrets or []) if secret]

    def add_secret(self, secret: str | None) -> None:
        if secret:
            self._secrets.append(secret)

    def _scrub_text(self, text: str) -> str:
        for secret in self._secrets:
            text = text.replace(secret, "[REDACTED]")
        text = _EMAIL_PATTERN.sub("[EMAIL REDACTED]", text)
        if len(text) > _MAX_LOG_FIELD_CHARS:
            text = text[:_MAX_LOG_FIELD_CHARS] + "...[TRUNCATED]"
        return text

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = self._scrub_text(str(record.msg))
        if record.args:
            record.args = tuple(
                self._scrub_text(arg) if isinstance(arg, str) else arg
                for arg in record.args
            )
        return True


def install_redaction_filter(secrets: list[str] | None = None) -> RedactionFilter:
    """Attach a shared RedactionFilter to the root logger (and return it)."""
    redaction = RedactionFilter(secrets)
    root = logging.getLogger()
    root.addFilter(redaction)
    for handler in root.handlers:
        handler.addFilter(redaction)
    return redaction


class ArchiveLimitExceeded(Exception):
    """An archive tripped a safety limit; skip it with reason archive_limit_exceeded."""


class UnsafeArchiveMember(Exception):
    """A member path attempts to escape the extraction directory."""


@dataclass(frozen=True)
class ArchiveLimits:
    max_expanded_bytes: int
    max_file_count: int
    max_compression_ratio: int


def safe_member_target(extract_dir: Path, member_name: str) -> Path:
    """Return a safe on-disk target for an archive member.

    Members are NEVER written under their own names — each gets a UUID name —
    so this guard is belt-and-braces; it still rejects any traversal attempt
    outright rather than silently renaming hostile paths.
    """
    resolved_root = extract_dir.resolve()
    candidate = (resolved_root / member_name).resolve()
    if candidate != resolved_root and resolved_root not in candidate.parents:
        raise UnsafeArchiveMember(f"archive member escapes extraction dir: {member_name!r}")
    return resolved_root / uuid4().hex


@dataclass(frozen=True)
class ExtractedMember:
    archive_path: str  # original member path (recorded in JSON only)
    disk_path: Path  # UUID-named temp file
    size_bytes: int


def safe_extract_zip(
    archive_path: Path,
    extract_dir: Path,
    limits: ArchiveLimits,
) -> list[ExtractedMember]:
    """Extract a ZIP member-by-member under running safety totals.

    Raises ArchiveLimitExceeded / UnsafeArchiveMember / zipfile.BadZipFile;
    callers skip the whole archive on any of these.
    """
    extracted: list[ExtractedMember] = []
    total_bytes = 0
    try:
        with zipfile.ZipFile(archive_path) as archive:
            infos = [info for info in archive.infolist() if not info.is_dir()]
            if len(infos) > limits.max_file_count:
                raise ArchiveLimitExceeded(
                    f"archive has {len(infos)} members (limit {limits.max_file_count})"
                )
            for info in infos:
                target = safe_member_target(extract_dir, info.filename)
                compressed = max(info.compress_size, 1)
                if info.file_size / compressed > limits.max_compression_ratio:
                    raise ArchiveLimitExceeded(
                        f"member compression ratio {info.file_size / compressed:.0f} "
                        f"exceeds {limits.max_compression_ratio}"
                    )
                member_bytes = 0
                try:
                    with archive.open(info) as source, open(target, "wb") as sink:
                        os.chmod(target, stat.S_IRUSR | stat.S_IWUSR)
                        while True:
                            chunk = source.read(1024 * 1024)
                            if not chunk:
                                break
                            member_bytes += len(chunk)
                            total_bytes += len(chunk)
                            # Enforce on ACTUAL decompressed bytes, not declared
                            # sizes — zip bombs lie in their headers.
                            if total_bytes > limits.max_expanded_bytes:
                                raise ArchiveLimitExceeded(
                                    f"expanded size exceeds {limits.max_expanded_bytes} bytes"
                                )
                            sink.write(chunk)
                except BaseException:
                    target.unlink(missing_ok=True)
                    raise
                extracted.append(ExtractedMember(info.filename, target, member_bytes))
    except (ArchiveLimitExceeded, UnsafeArchiveMember):
        for member in extracted:
            member.disk_path.unlink(missing_ok=True)
        raise
    return extracted


_active_temp_roots: set[Path] = set()
_handlers_installed = False


def _cleanup_all_temp_roots() -> None:
    for root in list(_active_temp_roots):
        shutil.rmtree(root, ignore_errors=True)
        _active_temp_roots.discard(root)


def _install_cleanup_handlers() -> None:
    global _handlers_installed
    if _handlers_installed:
        return
    _handlers_installed = True
    atexit.register(_cleanup_all_temp_roots)
    for signum in (signal.SIGINT, signal.SIGTERM):
        previous = signal.getsignal(signum)

        def _handler(sig: int, frame: object, _previous=previous) -> None:  # type: ignore[no-untyped-def]
            _cleanup_all_temp_roots()
            if callable(_previous):
                _previous(sig, frame)
            else:
                signal.default_int_handler(sig, frame)  # type: ignore[arg-type]

        # Not the main thread / unsupported platform: atexit still applies.
        with contextlib.suppress(ValueError, OSError):
            signal.signal(signum, _handler)


@contextmanager
def run_temp_root() -> Iterator[Path]:
    """A private per-run temp root (0o700), guaranteed cleanup.

    Cleanup fires on normal exit, exceptions, atexit, SIGINT, and SIGTERM.
    """
    _install_cleanup_handlers()
    root = Path(tempfile.mkdtemp(prefix=_TEMP_PREFIX))
    os.chmod(root, stat.S_IRWXU)
    _active_temp_roots.add(root)
    try:
        yield root
    finally:
        shutil.rmtree(root, ignore_errors=True)
        _active_temp_roots.discard(root)


def find_leftover_temp_roots() -> list[Path]:
    """Temp roots from previous crashed runs (startup warns about these)."""
    base = Path(tempfile.gettempdir())
    return sorted(
        path
        for path in base.glob(f"{_TEMP_PREFIX}*")
        if path.is_dir() and path not in _active_temp_roots
    )


def clean_leftover_temp_roots() -> int:
    """Delete leftover temp roots (--clean-temp); returns how many were removed."""
    removed = 0
    for root in find_leftover_temp_roots():
        shutil.rmtree(root, ignore_errors=True)
        removed += 1
    return removed
