"""Zip safety, temp hygiene, log redaction."""
import io
import logging
import zipfile

import pytest

from pstforge.security import (
    ArchiveLimitExceeded,
    ArchiveLimits,
    RedactionFilter,
    UnsafeArchiveMember,
    clean_leftover_temp_roots,
    find_leftover_temp_roots,
    run_temp_root,
    safe_extract_zip,
    safe_member_target,
)

LIMITS = ArchiveLimits(
    max_expanded_bytes=1024 * 1024, max_file_count=10, max_compression_ratio=100
)


def write_zip(path, members):
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in members.items():
            archive.writestr(name, data)
    return path


class TestZipTraversal:
    def test_traversal_member_rejected(self, tmp_path):
        with pytest.raises(UnsafeArchiveMember):
            safe_member_target(tmp_path, "../../outside.txt")

    def test_absolute_member_rejected_or_contained(self, tmp_path):
        # Windows/POSIX differ on how absolute names resolve; escaping must
        # either raise or be contained inside the extraction root.
        try:
            target = safe_member_target(tmp_path, "/etc/passwd")
        except UnsafeArchiveMember:
            return
        assert tmp_path.resolve() in target.resolve().parents

    def test_normal_member_gets_uuid_name(self, tmp_path):
        target = safe_member_target(tmp_path, "docs/report.pdf")
        assert target.parent == tmp_path.resolve()
        assert "report" not in target.name

    def test_extraction_skips_archive_with_traversal(self, tmp_path):
        bad = tmp_path / "bad.zip"
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("../escape.txt", b"pwned")
        bad.write_bytes(buffer.getvalue())
        out = tmp_path / "out"
        out.mkdir()
        with pytest.raises(UnsafeArchiveMember):
            safe_extract_zip(bad, out, LIMITS)
        assert list(out.iterdir()) == []  # partial extractions cleaned up


class TestZipLimits:
    def test_member_count_limit(self, tmp_path):
        archive = write_zip(
            tmp_path / "many.zip", {f"file{i}.txt": b"x" for i in range(11)}
        )
        with pytest.raises(ArchiveLimitExceeded, match="members"):
            safe_extract_zip(archive, tmp_path, LIMITS)

    def test_expanded_size_limit_on_actual_bytes(self, tmp_path):
        import random

        incompressible = random.Random(42).randbytes(2 * 1024 * 1024)
        archive = write_zip(tmp_path / "big.zip", {"big.bin": incompressible})
        out = tmp_path / "out"
        out.mkdir()
        with pytest.raises(ArchiveLimitExceeded, match="expanded"):
            safe_extract_zip(archive, out, LIMITS)
        assert list(out.iterdir()) == []

    def test_compression_ratio_limit(self, tmp_path):
        # Highly compressible: 512 KB of zeros compresses > 100x
        archive = write_zip(tmp_path / "bomb.zip", {"zeros.bin": b"\x00" * (512 * 1024)})
        out = tmp_path / "out"
        out.mkdir()
        with pytest.raises(ArchiveLimitExceeded, match="ratio"):
            safe_extract_zip(archive, out, LIMITS)

    def test_good_archive_extracts_with_metadata(self, tmp_path):
        archive = write_zip(
            tmp_path / "ok.zip", {"a/nested.txt": b"hello", "b.txt": b"world!"}
        )
        out = tmp_path / "out"
        out.mkdir()
        members = safe_extract_zip(archive, out, LIMITS)
        assert {m.archive_path for m in members} == {"a/nested.txt", "b.txt"}
        assert all(m.disk_path.parent == out.resolve() for m in members)
        assert all(m.disk_path.read_bytes() in (b"hello", b"world!") for m in members)
        # duplicate-name safety: members never keep their original names
        assert all("txt" not in m.disk_path.name for m in members)

    def test_corrupt_zip_raises_badzipfile(self, tmp_path):
        bad = tmp_path / "corrupt.zip"
        bad.write_bytes(b"PK\x03\x04 not really a zip")
        with pytest.raises(zipfile.BadZipFile):
            safe_extract_zip(bad, tmp_path, LIMITS)


class TestTempHygiene:
    def test_temp_root_created_and_removed(self):
        with run_temp_root() as root:
            assert root.is_dir()
            (root / "scratch.bin").write_bytes(b"data")
        assert not root.exists()

    def test_temp_root_removed_on_exception(self):
        captured = {}
        with pytest.raises(RuntimeError):
            with run_temp_root() as root:
                captured["root"] = root
                raise RuntimeError("boom")
        assert not captured["root"].exists()

    def test_leftover_detection_and_cleanup(self, monkeypatch, tmp_path):
        import tempfile as tempfile_module

        monkeypatch.setattr(tempfile_module, "gettempdir", lambda: str(tmp_path))
        leftover = tmp_path / "pstforge-tmp-deadbeef"
        leftover.mkdir()
        assert leftover in find_leftover_temp_roots()
        assert clean_leftover_temp_roots() == 1
        assert not leftover.exists()


class TestRedaction:
    def make_logger(self, name, secrets=None):
        logger = logging.getLogger(name)
        logger.setLevel(logging.INFO)
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        handler.addFilter(RedactionFilter(secrets or []))
        logger.addHandler(handler)
        return logger, stream

    def test_api_key_scrubbed(self):
        logger, stream = self.make_logger("t.key", secrets=["sk-secret-key-123"])
        logger.info("request failed with auth sk-secret-key-123 header")
        output = stream.getvalue()
        assert "sk-secret-key-123" not in output
        assert "[REDACTED]" in output

    def test_email_addresses_scrubbed(self):
        logger, stream = self.make_logger("t.email")
        logger.info("problem parsing mail from alice.smith@example.com today")
        output = stream.getvalue()
        assert "alice.smith@example.com" not in output
        assert "[EMAIL REDACTED]" in output

    def test_long_fields_truncated(self):
        logger, stream = self.make_logger("t.long")
        logger.info("body: " + "A" * 5000)
        assert "[TRUNCATED]" in stream.getvalue()
        assert len(stream.getvalue()) < 1000

    def test_args_scrubbed_too(self):
        logger, stream = self.make_logger("t.args", secrets=["hunter2"])
        logger.info("token=%s user=%s", "hunter2", "bob@corp.io")
        output = stream.getvalue()
        assert "hunter2" not in output
        assert "bob@corp.io" not in output
