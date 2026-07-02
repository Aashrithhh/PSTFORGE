"""Pass-2 attachment routing (§11) against synthetic files, with offline OCR."""
import hashlib
import io
import threading
import zipfile

import pytest

from pstforge.config import PSTForgeConfig
from pstforge.dedup import StateDB
from pstforge.ocr.noop import NoopOCRAdapter
from pstforge.output import ReportBuilder
from pstforge.parser import ParsedEmail
from pstforge.pipeline import (
    AttachmentJob,
    EmailUnit,
    OCRBudget,
    Pass2Context,
    _materialize_unit,
    process_attachment,
)


def make_job(tmp_path, data: bytes, filename: str, **kwargs) -> AttachmentJob:
    disk = tmp_path / f"blob-{hashlib.sha256(data).hexdigest()[:8]}"
    disk.write_bytes(data)
    defaults = dict(
        record_key=1, index=0, filename=filename, size_bytes=len(data),
        disk_path=disk, content_hash=hashlib.sha256(data).hexdigest(),
        head=data[:8192],
    )
    defaults.update(kwargs)
    return AttachmentJob(**defaults)


def make_unit(email_id="11111111-2222-5333-8444-555555555555", canonical=True):
    parsed = ParsedEmail(intrinsic_id=1, folder_path="/Inbox",
                         folder_traversal_index=0, item_ordinal=0, subject="s")
    return EmailUnit(parsed=parsed, email_id=email_id,
                     content_id="66666666-7777-5888-9999-aaaaaaaaaaaa",
                     parent_email_id=None, source_pst="t.pst",
                     is_canonical=canonical)


@pytest.fixture
def ctx(tmp_path):
    config = PSTForgeConfig()
    config.output.directory = tmp_path / "out"
    state = StateDB(tmp_path / "state.db")
    context = Pass2Context(
        config=config,
        state=state,
        report=ReportBuilder(pstforge_version="0.1.0", config_hash="ab" * 32),
        ocr=NoopOCRAdapter(),
        budget=OCRBudget(0, 0, 0, 4.0),
        temp_root=tmp_path / "temp",
        manifest=None,
        canonical_map={},
        stop_event=threading.Event(),
    )
    context.temp_root.mkdir()
    yield context
    state.close()


class TestTextRouting:
    async def test_plain_text_native(self, ctx, tmp_path):
        job = make_job(tmp_path, b"meeting notes\nline two", "notes.txt")
        entry, nested = await process_attachment(ctx, make_unit(), job, 0)
        assert entry["status"] == "success"
        assert entry["extraction_method"] == "native"
        assert "meeting notes" in entry["extracted_text"]
        assert nested == []


class TestSizeLimit:
    async def test_oversized_skipped(self, ctx, tmp_path):
        ctx.config.pipeline.max_attachment_size_mb = 1
        job = make_job(tmp_path, b"x" * (2 * 1024 * 1024), "big.txt")
        entry, _ = await process_attachment(ctx, make_unit(), job, 0)
        assert entry["status"] == "skipped"
        assert entry["reason"] == "exceeds_size_limit"


class TestImageRouting:
    def _png(self, width, height):
        from PIL import Image

        buffer = io.BytesIO()
        Image.new("RGB", (width, height), "white").save(buffer, "PNG")
        return buffer.getvalue()

    async def test_tiny_image_below_threshold(self, ctx, tmp_path):
        entry, _ = await process_attachment(
            ctx, make_unit(), make_job(tmp_path, self._png(50, 50), "logo.png"), 0
        )
        assert entry["reason"] == "below_ocr_threshold"

    async def test_large_image_offline_skips_ocr_disabled(self, ctx, tmp_path):
        data = self._png(800, 800)
        # ensure the byte-size gate doesn't trip first
        ctx.config.ocr.min_ocr_image_kb = 0
        entry, _ = await process_attachment(
            ctx, make_unit(), make_job(tmp_path, data, "scan.png"), 0
        )
        assert entry["type"] == "image"
        assert entry["reason"] == "ocr_disabled"

    async def test_ocr_cache_hit_works_even_offline(self, ctx, tmp_path):
        data = self._png(800, 800)
        ctx.config.ocr.min_ocr_image_kb = 0
        job = make_job(tmp_path, data, "contract.png")
        ctx.state.ocr_cache_put(job.content_hash, "cached text", 0.95, "word", 1)
        entry, _ = await process_attachment(ctx, make_unit(), job, 0)
        assert entry["status"] == "success"
        assert entry["ocr_cache_hit"] is True
        assert entry["extracted_text"] == "cached text"
        assert ctx.report.ocr_cache_hits == 1


class TestPDFRouting:
    def _blank_pdf(self, tmp_path):
        import pikepdf

        path = tmp_path / "blank.pdf"
        pdf = pikepdf.new()
        pdf.add_blank_page()
        pdf.save(path)
        return path.read_bytes()

    async def test_textless_pdf_treated_as_scanned(self, ctx, tmp_path):
        """§11.8: any sampled page without a text layer => whole doc scanned."""
        entry, _ = await process_attachment(
            ctx, make_unit(), make_job(tmp_path, self._blank_pdf(tmp_path), "doc.pdf"), 0
        )
        assert entry["type"] == "scanned_pdf"
        assert entry["reason"] == "ocr_disabled"  # offline default

    async def test_encrypted_pdf_skipped(self, ctx, tmp_path):
        import pikepdf

        path = tmp_path / "enc.pdf"
        pdf = pikepdf.new()
        pdf.add_blank_page()
        pdf.save(path, encryption=pikepdf.Encryption(owner="o", user="u"))
        data = path.read_bytes()
        entry, _ = await process_attachment(
            ctx, make_unit(), make_job(tmp_path, data, "enc.pdf"), 0
        )
        assert entry["status"] == "skipped"
        assert entry["reason"] == "password_protected"


class TestOfficeRouting:
    def _docx(self):
        import docx

        buffer = io.BytesIO()
        document = docx.Document()
        document.add_paragraph("Quarterly numbers look strong.")
        document.save(buffer)
        return buffer.getvalue()

    async def test_docx_native_extraction(self, ctx, tmp_path):
        entry, _ = await process_attachment(
            ctx, make_unit(), make_job(tmp_path, self._docx(), "report.docx"), 0
        )
        assert entry["type"] == "office"
        assert entry["status"] == "success"
        assert "Quarterly numbers" in entry["extracted_text"]
        assert entry["has_macros"] is False
        assert entry["extraction_method"] == "native"

    async def test_docx_disguised_as_txt_still_extracted(self, ctx, tmp_path):
        """Magic bytes route; extension is a tiebreaker only."""
        entry, _ = await process_attachment(
            ctx, make_unit(), make_job(tmp_path, self._docx(), "innocent.txt"), 0
        )
        assert entry["type"] == "office"
        assert entry["status"] == "success"


class TestArchiveRouting:
    def _zip(self, members):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            for name, data in members.items():
                archive.writestr(name, data)
        return buffer.getvalue()

    async def test_members_become_derived_attachments(self, ctx, tmp_path):
        data = self._zip({"docs/a.txt": b"alpha text", "b.txt": b"beta text"})
        entry, nested = await process_attachment(
            ctx, make_unit(), make_job(tmp_path, data, "bundle.zip"), 0
        )
        assert entry["type"] == "archive"
        assert entry["status"] == "success"
        derived = entry["_derived"]
        assert {d["archive_path"] for d in derived} == {"docs/a.txt", "b.txt"}
        assert all(d["parent_attachment_id"] == entry["attachment_id"] for d in derived)
        assert all(d["status"] == "success" for d in derived)

    async def test_zip_bomb_skipped(self, ctx, tmp_path):
        ctx.config.archive_safety.max_compression_ratio = 10
        data = self._zip({"zeros.bin": b"\x00" * (5 * 1024 * 1024)})
        entry, _ = await process_attachment(
            ctx, make_unit(), make_job(tmp_path, data, "bomb.zip"), 0
        )
        assert entry["reason"] == "archive_limit_exceeded"

    async def test_recursion_depth_cap(self, ctx, tmp_path):
        ctx.config.pipeline.recursion_depth = 1
        inner = self._zip({"deep.txt": b"deep"})
        outer = self._zip({"inner.zip": inner})
        entry, _ = await process_attachment(
            ctx, make_unit(), make_job(tmp_path, outer, "outer.zip"), 0
        )
        # outer extracts at depth 0->1; inner.zip at depth 1 exceeds cap of 1
        derived = entry["_derived"]
        assert derived[0]["reason"] == "recursion_depth_exceeded"


class TestNestedEml:
    EML = (
        b"From: Alice <alice@x.com>\r\n"
        b"To: Bob <bob@x.com>\r\n"
        b"Subject: forwarded\r\n"
        b"Message-ID: <fw1@x>\r\n"
        b"Date: Mon, 4 Mar 2024 10:00:00 +0100\r\n"
        b"MIME-Version: 1.0\r\n"
        b"Content-Type: text/plain\r\n\r\n"
        b"forwarded body\r\n"
    )

    async def test_eml_attachment_becomes_nested_occurrence(self, ctx, tmp_path):
        unit = make_unit()
        unit.jobs = [make_job(tmp_path, self.EML, "fw.eml")]
        ctx.canonical_map[unit.content_id] = unit.email_id
        await _materialize_unit(ctx, unit)
        # parent + nested both materialized
        written = list((ctx.config.output.directory).rglob("*.json"))
        assert len(written) == 2
        assert ctx.report.emails_processed == 2
        # nested email registered as an occurrence with parent linkage
        rows = list(ctx.state.iter_occurrences())
        assert len(rows) == 1  # only the nested one is registered here
        assert rows[0].parent_email_id == unit.email_id


class TestCompletionOrdering:
    async def test_completed_email_not_reprocessed(self, ctx, tmp_path):
        unit = make_unit()
        ctx.canonical_map[unit.content_id] = unit.email_id
        ctx.state.mark_completed(unit.email_id, unit.content_id)
        await _materialize_unit(ctx, unit)
        assert ctx.report.emails_processed == 0
        assert not (ctx.config.output.directory).exists()

    async def test_crash_before_completion_row_reprocesses(self, ctx, tmp_path):
        """JSON on disk but no completed_emails row => written again (idempotent)."""
        unit = make_unit()
        ctx.canonical_map[unit.content_id] = unit.email_id
        await _materialize_unit(ctx, unit)
        assert ctx.state.is_completed(unit.email_id)
        # simulate the crash ordering: remove the completion row only
        ctx.state._conn.execute("DELETE FROM completed_emails")
        ctx.state._conn.commit()
        await _materialize_unit(ctx, unit)
        assert ctx.report.emails_processed == 2  # processed twice, harmlessly

    async def test_duplicate_copies_canonical_attachments(self, ctx, tmp_path):
        canonical = make_unit()
        ctx.canonical_map[canonical.content_id] = canonical.email_id
        canonical.jobs = [make_job(tmp_path, b"shared attachment text", "same.txt")]
        await _materialize_unit(ctx, canonical)

        duplicate = make_unit(email_id="99999999-2222-5333-8444-555555555555",
                              canonical=False)
        await _materialize_unit(ctx, duplicate)
        import json

        dup_files = [p for p in ctx.config.output.directory.rglob("*.json")
                     if "9999" in p.name]
        payload = json.loads(dup_files[0].read_text("utf-8"))
        assert payload["is_duplicate"] is True
        assert payload["duplicate_of"] == canonical.email_id
        assert payload["attachments"][0]["extracted_text"] == "shared attachment text"
        assert ctx.report.duplicates_skipped == 1


class TestBudget:
    def test_request_limit(self):
        budget = OCRBudget(max_requests=2, max_pages=0, max_cost_usd=0,
                           price_per_1000_pages=4.0)
        assert budget.allow(1)
        budget.record(1)
        assert budget.allow(1)
        budget.record(1)
        assert not budget.allow(1)
        assert budget.aborted

    def test_cost_limit(self):
        budget = OCRBudget(max_requests=0, max_pages=0, max_cost_usd=0.01,
                           price_per_1000_pages=4.0)
        assert budget.allow(2)  # 2 pages = $0.008
        budget.record(2)
        assert not budget.allow(1)  # 3 pages = $0.012 > $0.01

    def test_zero_means_unlimited(self):
        budget = OCRBudget(0, 0, 0, 4.0)
        budget.record(10_000)
        assert budget.allow(10_000)
