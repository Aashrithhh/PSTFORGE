"""Pass 2 (materialization) and end-to-end pipeline orchestration.

Flow: discover PSTs -> validate -> checkpoint gate -> Pass 1 (index.py, one
process per PST) -> canonical resolution (resolve.py) -> Pass 2 -> report.

Pass 2 concurrency model: PSTs are materialized sequentially in ascending
fingerprint order — the same order canonical selection sorts by — so a
canonical occurrence is always written before its duplicates (rare intra-slot
ties go through a small deferred buffer). Within the run, a producer thread
parses ahead of the consumer through a BOUNDED queue (backpressure: a fast
parser blocks when OCR falls behind), attachment bytes are streamed to temp
files (never held in memory), OCR calls are async under the adapter's
semaphore, and the coordinator remains the only SQLite writer.

Completion ordering per email (crash safety): (1) attachments processed,
(2) JSON atomically written, (3) manifest line appended, (4) completed_emails
row committed. A crash between any steps means the email is reprocessed on
--resume; duplicate manifest lines are deduplicated by readers via email_id.

The pipeline report is written in a ``finally`` — ALWAYS, including on Ctrl+C.
"""
from __future__ import annotations

import asyncio
import queue as queue_module
import signal
import threading
import time
import traceback
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email import message_from_bytes, policy
from email.utils import getaddresses, parsedate_to_datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import structlog

import pstforge
from pstforge.checkpoint import (
    PASS_MATERIALIZE,
    checkpoint_summary,
    record_run_start,
    verify_resume,
)
from pstforge.config import PSTForgeConfig
from pstforge.dedup import OccurrenceRow, StateDB
from pstforge.detect import detect
from pstforge.encoding import decode_bytes
from pstforge.ids import attachment_id as make_attachment_id
from pstforge.index import compute_occurrence_ids, run_pass1
from pstforge.ocr import BaseOCRAdapter, create_adapter
from pstforge.output import (
    ManifestWriter,
    ReportBuilder,
    atomic_write_json,
    email_json_path,
)
from pstforge.parser import ParsedEmail, Recipient
from pstforge.resolve import resolve_canonicals
from pstforge.security import (
    ArchiveLimitExceeded,
    ArchiveLimits,
    UnsafeArchiveMember,
    run_temp_root,
    safe_extract_zip,
)

logger = structlog.get_logger(__name__)

_QUEUE_SENTINEL = None


class CheckpointRequired(Exception):
    """State exists and --resume was not given (CLI exit code 4)."""


@dataclass
class PipelineResult:
    status: str
    exit_code: int
    report_path: Path | None
    emails_indexed: int = 0
    emails_processed: int = 0
    duplicates_skipped: int = 0


# ---------------------------------------------------------------------------
# input discovery
# ---------------------------------------------------------------------------


def discover_psts(input_path: Path) -> list[Path]:
    if input_path.is_file():
        return [input_path]
    if input_path.is_dir():
        return sorted(input_path.glob("*.pst"))
    return []


# ---------------------------------------------------------------------------
# OCR budget (cost/volume guards §6, §11.12)
# ---------------------------------------------------------------------------


@dataclass
class OCRBudget:
    max_requests: int  # 0 = unlimited
    max_pages: int  # 0 = unlimited
    max_cost_usd: float  # 0 = unlimited
    price_per_1000_pages: float
    requests_used: int = 0
    pages_used: int = 0
    aborted: bool = False

    def cost_used(self) -> float:
        return self.pages_used / 1000.0 * self.price_per_1000_pages

    def allow(self, pages_estimate: int) -> bool:
        if self.aborted:
            return False
        projected_pages = self.pages_used + pages_estimate
        over_requests = bool(self.max_requests) and self.requests_used + 1 > self.max_requests
        over_pages = bool(self.max_pages) and projected_pages > self.max_pages
        over_cost = bool(self.max_cost_usd) and (
            projected_pages / 1000.0 * self.price_per_1000_pages > self.max_cost_usd
        )
        if over_requests or over_pages or over_cost:
            self.aborted = True
        if self.aborted:
            logger.warning("ocr_budget_exhausted", requests=self.requests_used,
                           pages=self.pages_used)
        return not self.aborted

    def record(self, pages: int) -> None:
        self.requests_used += 1
        self.pages_used += pages


# ---------------------------------------------------------------------------
# native extraction helpers (all treat input as hostile; failures -> skip)
# ---------------------------------------------------------------------------


def _pdf_is_encrypted(path: Path) -> bool:
    try:
        import pikepdf

        with pikepdf.open(path):
            return False
    except pikepdf.PasswordError:
        return True
    except Exception:
        return False  # not decodable as PDF at all; later steps will fail it


def _pdf_page_count(path: Path) -> int:
    try:
        import pikepdf

        with pikepdf.open(path) as pdf:
            return len(pdf.pages)
    except Exception:
        return 1


def _pdf_has_full_text_layer(path: Path) -> bool:
    """Sample pages; if ANY sampled page lacks text, treat the whole document
    as scanned (§11.8 — mixed text+scan legal documents must reach OCR)."""
    from pdfminer.high_level import extract_text

    page_count = _pdf_page_count(path)
    sample = sorted({0, 1, page_count // 2, page_count - 2, page_count - 1} & set(
        range(page_count)
    ))
    for page_number in sample:
        try:
            text = extract_text(str(path), page_numbers=[page_number]) or ""
        except Exception:
            return False
        if len(text.strip()) < 20:
            return False
    return True


def _extract_pdf_text(path: Path) -> str:
    from pdfminer.high_level import extract_text

    return extract_text(str(path)) or ""


_OOXML_MACRO_MEMBERS = ("vbaProject.bin",)
_OOXML_MAIN = {
    "word/document.xml": "docx",
    "xl/workbook.xml": "xlsx",
    "ppt/presentation.xml": "pptx",
}


def _classify_ooxml(path: Path) -> tuple[str | None, bool]:
    """Return (office kind, has_macros) by inspecting the ZIP members."""
    try:
        with zipfile.ZipFile(path) as archive:
            names = set(archive.namelist())
    except Exception:
        return None, False
    has_macros = any(
        member.endswith(suffix) for member in names for suffix in _OOXML_MACRO_MEMBERS
    )
    for marker, kind in _OOXML_MAIN.items():
        if marker in names:
            return kind, has_macros
    return None, has_macros


def _extract_ooxml_text(path: Path, kind: str) -> str:
    if kind == "docx":
        import docx

        document = docx.Document(str(path))
        return "\n".join(paragraph.text for paragraph in document.paragraphs)
    if kind == "xlsx":
        import openpyxl

        workbook = openpyxl.load_workbook(str(path), read_only=True, data_only=True)
        try:
            chunks = []
            for sheet in workbook.worksheets:
                for row in sheet.iter_rows(values_only=True):
                    cells = [str(cell) for cell in row if cell is not None]
                    if cells:
                        chunks.append("\t".join(cells))
            return "\n".join(chunks)
        finally:
            workbook.close()
    if kind == "pptx":
        import pptx

        presentation = pptx.Presentation(str(path))
        chunks = []
        for slide in presentation.slides:
            for shape in slide.shapes:
                if getattr(shape, "has_text_frame", False):
                    chunks.append(shape.text_frame.text)
        return "\n".join(chunks)
    raise ValueError(f"unsupported ooxml kind: {kind}")


def _classify_cfbf(path: Path) -> tuple[str, bool]:
    """OLE compound file: 'msg' | 'encrypted_office' | 'legacy_office' | 'unknown_ole'."""
    try:
        import olefile

        ole = olefile.OleFileIO(str(path))
    except Exception:
        return "unknown_ole", False
    try:
        entries = {"/".join(entry) for entry in ole.listdir()}
        has_macros = any("Macros" in entry or "_VBA_PROJECT" in entry for entry in entries)
        if any(entry.startswith("__substg1.0_") or "__properties_version1.0" in entry
               for entry in entries):
            return "msg", has_macros
        if "EncryptionInfo" in entries or "EncryptedPackage" in entries:
            return "encrypted_office", has_macros
        if entries & {"WordDocument", "Workbook", "Book", "PowerPoint Document"}:
            return "legacy_office", has_macros
        return "unknown_ole", has_macros
    finally:
        ole.close()


def _image_dimensions(path: Path) -> tuple[int, int] | None:
    try:
        from PIL import Image

        with Image.open(path) as image:
            return image.width, image.height
    except Exception:
        return None


# ---------------------------------------------------------------------------
# nested email parsing (.eml via stdlib, .msg via extract-msg)
# ---------------------------------------------------------------------------


@dataclass
class NestedAttachment:
    filename: str | None
    disk_path: Path
    size_bytes: int


@dataclass
class NestedEmailData:
    parsed: ParsedEmail
    attachments: list[NestedAttachment] = field(default_factory=list)


def _parse_eml_file(path: Path, temp_dir: Path) -> NestedEmailData:
    message = message_from_bytes(path.read_bytes(), policy=policy.default)
    headers: dict[str, Any] = {}
    for name in message.keys():  # noqa: SIM118 — email.Message is not a dict
        values = message.get_all(name) or []
        cleaned = [" ".join(str(value).split()) for value in values]
        headers[name] = cleaned[0] if len(cleaned) == 1 else cleaned

    sender_name, sender_email = None, None
    from_addresses = getaddresses([str(message.get("From", ""))])
    if from_addresses:
        sender_name = from_addresses[0][0] or None
        sender_email = from_addresses[0][1] or None

    recipients: list[Recipient] = []
    for header_name, kind in (("To", "to"), ("Cc", "cc"), ("Bcc", "bcc")):
        for name, address in getaddresses([str(message.get(header_name, ""))]):
            if name or address:
                recipients.append(Recipient(name or None, address or None, kind))

    sent_iso, tz_assumed = None, False
    try:
        date_value = message.get("Date")
        if date_value:
            parsed_date = parsedate_to_datetime(str(date_value))
            if parsed_date.tzinfo is None:
                parsed_date = parsed_date.replace(tzinfo=timezone.utc)
                tz_assumed = True
            sent_iso = parsed_date.isoformat()
    except (TypeError, ValueError):
        pass

    plain_body, html_body = "", ""
    attachments: list[NestedAttachment] = []
    for part in message.walk():
        if part.is_multipart():
            continue
        disposition = str(part.get_content_disposition() or "")
        content_type = part.get_content_type()
        raw_payload = part.get_payload(decode=True)
        payload = raw_payload if isinstance(raw_payload, bytes) else b""
        if disposition == "attachment" or (disposition == "inline" and part.get_filename()):
            target = temp_dir / uuid4().hex
            target.write_bytes(payload)
            attachments.append(
                NestedAttachment(part.get_filename(), target, len(payload))
            )
        elif content_type == "text/plain" and not plain_body:
            plain_body = decode_bytes(payload, part.get_content_charset()).text
        elif content_type == "text/html" and not html_body:
            html_body = decode_bytes(payload, part.get_content_charset()).text

    parsed = ParsedEmail(
        intrinsic_id="",  # assigned by the caller
        folder_path="",
        folder_traversal_index=0,
        item_ordinal=0,
        subject=str(message.get("Subject", "") or ""),
        sender_name=sender_name,
        sender_email=sender_email,
        recipients=recipients,
        recipients_source="transport_headers" if recipients else "unavailable",
        message_id=str(message.get("Message-ID")) if message.get("Message-ID") else None,
        in_reply_to=str(message.get("In-Reply-To")) if message.get("In-Reply-To") else None,
        references=[ref for ref in str(message.get("References", "")).split() if ref],
        internet_headers=headers,
        sent_timestamp=sent_iso,
        timestamp_tz_assumed=tz_assumed,
        plain_text_body=plain_body,
        html_body=html_body,
    )
    return NestedEmailData(parsed=parsed, attachments=attachments)


def _parse_msg_file(path: Path, temp_dir: Path) -> NestedEmailData:
    import extract_msg

    message: Any = extract_msg.openMsg(str(path))  # extract-msg ships no type stubs
    try:
        recipients: list[Recipient] = []
        kind_map = {1: "to", 2: "cc", 3: "bcc"}
        for recipient in message.recipients:
            recipients.append(
                Recipient(
                    getattr(recipient, "name", None),
                    getattr(recipient, "email", None),
                    kind_map.get(getattr(recipient, "type", 1) or 1, "to"),
                )
            )
        sent_iso, tz_assumed = None, False
        if message.date is not None:
            date_value = message.date
            if isinstance(date_value, datetime):
                if date_value.tzinfo is None:
                    date_value = date_value.replace(tzinfo=timezone.utc)
                    tz_assumed = True
                sent_iso = date_value.isoformat()
            else:
                sent_iso = str(date_value)

        attachments: list[NestedAttachment] = []
        for attachment in message.attachments:
            data = attachment.data
            if isinstance(data, bytes):
                target = temp_dir / uuid4().hex
                target.write_bytes(data)
                attachments.append(
                    NestedAttachment(
                        getattr(attachment, "longFilename", None)
                        or getattr(attachment, "shortFilename", None),
                        target,
                        len(data),
                    )
                )

        parsed = ParsedEmail(
            intrinsic_id="",
            folder_path="",
            folder_traversal_index=0,
            item_ordinal=0,
            subject=message.subject or "",
            sender_name=message.sender or None,
            sender_email=None,  # extract-msg's sender string is display text
            recipients=recipients,
            recipients_source="mapi_table" if recipients else "unavailable",
            message_id=message.messageId,
            internet_headers={},
            sent_timestamp=sent_iso,
            timestamp_tz_assumed=tz_assumed,
            plain_text_body=message.body or "",
            html_body="",
        )
        return NestedEmailData(parsed=parsed, attachments=attachments)
    finally:
        message.close()


# ---------------------------------------------------------------------------
# Pass 2 work units
# ---------------------------------------------------------------------------


@dataclass
class AttachmentJob:
    record_key: int | str
    index: int
    filename: str | None
    size_bytes: int
    disk_path: Path | None  # None => bytes intentionally not materialized
    content_hash: str = ""
    head: bytes = b""
    parent_attachment_id: str | None = None
    archive_path: str | None = None
    skip_reason: str | None = None  # pre-decided skip (e.g. exceeds_size_limit)


@dataclass
class EmailUnit:
    parsed: ParsedEmail
    email_id: str
    content_id: str
    parent_email_id: str | None
    source_pst: str
    is_canonical: bool
    jobs: list[AttachmentJob] = field(default_factory=list)


@dataclass
class Pass2Context:
    config: PSTForgeConfig
    state: StateDB
    report: ReportBuilder
    ocr: BaseOCRAdapter
    budget: OCRBudget
    temp_root: Path
    manifest: ManifestWriter | None
    canonical_map: dict[str, str]
    stop_event: threading.Event
    deferred_duplicates: list[EmailUnit] = field(default_factory=list)

    @property
    def archive_limits(self) -> ArchiveLimits:
        safety = self.config.archive_safety
        return ArchiveLimits(
            max_expanded_bytes=safety.max_archive_expanded_mb * 1024 * 1024,
            max_file_count=safety.max_archive_file_count,
            max_compression_ratio=safety.max_compression_ratio,
        )


# ---------------------------------------------------------------------------
# attachment routing (§11)
# ---------------------------------------------------------------------------


async def _ocr_with_cache(
    ctx: Pass2Context,
    job: AttachmentJob,
    mime: str,
    pages_estimate: int,
    entry: dict[str, Any],
) -> None:
    """Steps 1/12/13: cache lookup, provider gate, budget gate, OCR call."""
    cached = ctx.state.ocr_cache_get(job.content_hash)
    if cached is not None:
        entry.update(
            extracted_text=cached.extracted_text,
            extraction_method="ocr",
            ocr_cache_hit=True,
            confidence=cached.confidence,
            confidence_granularity=cached.confidence_granularity,
            status="success",
        )
        ctx.report.ocr_cache_hits += 1
        return

    if ctx.config.ocr.provider == "none":
        entry.update(status="skipped", reason="ocr_disabled", extraction_method="none")
        ctx.report.add_skip("ocr_disabled")
        return

    if not ctx.budget.allow(pages_estimate):
        entry.update(status="skipped", reason="cost_limit_reached", extraction_method="none")
        ctx.report.add_skip("cost_limit_reached")
        return

    assert job.disk_path is not None
    result = await ctx.ocr.process(job.disk_path, mime)
    if result.status == "success":
        ctx.budget.record(result.pages_processed)
        ctx.report.ocr_pages_processed += result.pages_processed
        ctx.state.ocr_cache_put(
            job.content_hash,
            result.text,
            result.confidence,
            result.confidence_granularity,
            result.pages_processed,
        )
        entry.update(
            extracted_text=result.text,
            extraction_method="ocr",
            confidence=result.confidence,
            confidence_granularity=result.confidence_granularity,
            status="success",
        )
    else:
        entry.update(status="failed", reason=result.error, extraction_method="none")
        ctx.report.add_error(
            f"ocr failed: {result.error}", attachment_id=entry["attachment_id"]
        )


async def process_attachment(
    ctx: Pass2Context,
    unit: EmailUnit,
    job: AttachmentJob,
    depth: int,
) -> tuple[dict[str, Any], list[NestedEmailData]]:
    """Route one attachment; returns (attachment JSON entry, nested emails)."""
    attachment_uuid = make_attachment_id(
        unit.email_id, job.record_key, job.filename, job.size_bytes
    )
    entry: dict[str, Any] = {
        "attachment_id": attachment_uuid,
        "parent_attachment_id": job.parent_attachment_id,
        "archive_path": job.archive_path,
        "filename": job.filename,
        "detected_type": "application/octet-stream",
        "type": "unknown",
        "size_bytes": job.size_bytes,
        "content_hash": job.content_hash or "0" * 64,
        "has_macros": False,
        "extracted_text": None,
        "extraction_method": "none",
        "ocr_cache_hit": False,
        "confidence": None,
        "confidence_granularity": None,
        "status": "skipped",
        "reason": None,
    }
    nested: list[NestedEmailData] = []

    if job.skip_reason:
        entry["reason"] = job.skip_reason
        ctx.report.add_skip(job.skip_reason)
        return entry, nested
    if job.disk_path is None:
        entry["reason"] = "attachment_unreadable"
        ctx.report.add_skip("attachment_unreadable")
        return entry, nested

    max_bytes = ctx.config.pipeline.max_attachment_size_mb * 1024 * 1024
    if job.size_bytes > max_bytes:
        entry["reason"] = "exceeds_size_limit"
        ctx.report.add_skip("exceeds_size_limit")
        return entry, nested

    detection = detect(job.head, job.filename)
    entry["detected_type"] = detection.mime

    try:
        if detection.kind == "pdf":
            await _route_pdf(ctx, job, entry)
        elif detection.kind == "image":
            await _route_image(ctx, job, entry, detection.mime)
        elif detection.kind == "ooxml":
            _route_ooxml(ctx, job, entry)
        elif detection.kind == "cfbf":
            nested += _route_cfbf(ctx, job, entry, depth)
        elif detection.kind == "zip":
            nested += await _route_archive(ctx, unit, job, entry, attachment_uuid, depth)
        elif detection.kind == "eml":
            nested += _route_eml(ctx, job, entry, depth)
        elif detection.kind == "text":
            data = job.disk_path.read_bytes()
            entry.update(
                type="text",
                extracted_text=decode_bytes(data, context_id=attachment_uuid).text,
                extraction_method="native",
                status="success",
            )
        else:
            entry.update(status="skipped", reason="unsupported_type")
            ctx.report.add_skip("unsupported_type")
    except Exception as exc:
        entry.update(status="failed", reason=str(exc)[:300])
        ctx.report.add_error(
            f"attachment routing failed: {type(exc).__name__}: {str(exc)[:200]}",
            email_id=unit.email_id,
            attachment_id=attachment_uuid,
            stack_trace=traceback.format_exc()[-2000:],
        )
    if entry["status"] == "success":
        ctx.report.attachments_processed += 1
    return entry, nested


async def _route_pdf(ctx: Pass2Context, job: AttachmentJob, entry: dict[str, Any]) -> None:
    assert job.disk_path is not None
    if _pdf_is_encrypted(job.disk_path):
        entry.update(type="native_pdf", status="skipped", reason="password_protected")
        ctx.report.add_skip("password_protected")
        return
    if _pdf_has_full_text_layer(job.disk_path):
        entry.update(
            type="native_pdf",
            extracted_text=_extract_pdf_text(job.disk_path),
            extraction_method="native",
            status="success",
        )
        return
    entry["type"] = "scanned_pdf"
    pages = _pdf_page_count(job.disk_path)
    await _ocr_with_cache(ctx, job, "application/pdf", pages, entry)


async def _route_image(
    ctx: Pass2Context, job: AttachmentJob, entry: dict[str, Any], mime: str
) -> None:
    assert job.disk_path is not None
    entry["type"] = "image"
    if mime in ("image/heic", "image/heif"):
        try:
            import pillow_heif  # noqa: F401
        except ImportError:
            entry.update(status="skipped", reason="heic_support_missing")
            ctx.report.add_skip("heic_support_missing")
            return
    min_px = ctx.config.ocr.min_ocr_image_px
    min_bytes = ctx.config.ocr.min_ocr_image_kb * 1024
    dimensions = _image_dimensions(job.disk_path)
    too_small_px = dimensions is not None and (
        dimensions[0] < min_px or dimensions[1] < min_px
    )
    if too_small_px or job.size_bytes < min_bytes:
        entry.update(status="skipped", reason="below_ocr_threshold")
        ctx.report.add_skip("below_ocr_threshold")
        return
    await _ocr_with_cache(ctx, job, mime, 1, entry)


def _route_ooxml(ctx: Pass2Context, job: AttachmentJob, entry: dict[str, Any]) -> None:
    assert job.disk_path is not None
    kind, has_macros = _classify_ooxml(job.disk_path)
    entry["type"] = "office"
    entry["has_macros"] = has_macros  # macros are NEVER executed; text only
    if kind is None:
        entry.update(status="skipped", reason="unsupported_type")
        ctx.report.add_skip("unsupported_type")
        return
    entry.update(
        extracted_text=_extract_ooxml_text(job.disk_path, kind),
        extraction_method="native",
        status="success",
    )


def _route_cfbf(
    ctx: Pass2Context, job: AttachmentJob, entry: dict[str, Any], depth: int
) -> list[NestedEmailData]:
    assert job.disk_path is not None
    kind, has_macros = _classify_cfbf(job.disk_path)
    entry["has_macros"] = has_macros
    if kind == "msg":
        entry["type"] = "nested_email"
        if depth + 1 > ctx.config.pipeline.recursion_depth:
            entry.update(status="skipped", reason="recursion_depth_exceeded")
            ctx.report.add_skip("recursion_depth_exceeded")
            return []
        nested_dir = ctx.temp_root / uuid4().hex
        nested_dir.mkdir()
        data = _parse_msg_file(job.disk_path, nested_dir)
        entry["status"] = "success"
        return [data]
    if kind == "encrypted_office":
        entry.update(type="office", status="skipped", reason="password_protected")
        ctx.report.add_skip("password_protected")
        return []
    if kind == "legacy_office":
        entry.update(type="office", status="skipped", reason="legacy_office_unsupported")
        ctx.report.add_skip("legacy_office_unsupported")
        return []
    entry.update(status="skipped", reason="unsupported_type")
    ctx.report.add_skip("unsupported_type")
    return []


def _route_eml(
    ctx: Pass2Context, job: AttachmentJob, entry: dict[str, Any], depth: int
) -> list[NestedEmailData]:
    assert job.disk_path is not None
    entry["type"] = "nested_email"
    if depth + 1 > ctx.config.pipeline.recursion_depth:
        entry.update(status="skipped", reason="recursion_depth_exceeded")
        ctx.report.add_skip("recursion_depth_exceeded")
        return []
    nested_dir = ctx.temp_root / uuid4().hex
    nested_dir.mkdir()
    data = _parse_eml_file(job.disk_path, nested_dir)
    entry["status"] = "success"
    return [data]


async def _route_archive(
    ctx: Pass2Context,
    unit: EmailUnit,
    job: AttachmentJob,
    entry: dict[str, Any],
    parent_attachment_uuid: str,
    depth: int,
) -> list[NestedEmailData]:
    assert job.disk_path is not None
    entry["type"] = "archive"
    if depth + 1 > ctx.config.pipeline.recursion_depth:
        entry.update(status="skipped", reason="recursion_depth_exceeded")
        ctx.report.add_skip("recursion_depth_exceeded")
        return []
    extract_dir = ctx.temp_root / uuid4().hex
    extract_dir.mkdir()
    try:
        members = safe_extract_zip(job.disk_path, extract_dir, ctx.archive_limits)
    except (ArchiveLimitExceeded, UnsafeArchiveMember) as exc:
        entry.update(status="skipped", reason="archive_limit_exceeded")
        ctx.report.add_skip("archive_limit_exceeded")
        logger.warning("archive_rejected", attachment_id=parent_attachment_uuid,
                       error=str(exc)[:200])
        return []
    except zipfile.BadZipFile:
        entry.update(status="failed", reason="corrupt_archive")
        return []

    entry["status"] = "success"
    nested: list[NestedEmailData] = []
    derived_entries: list[dict[str, Any]] = []
    for member_index, member in enumerate(members):
        import hashlib

        member_bytes = member.disk_path.read_bytes()
        derived_job = AttachmentJob(
            record_key=f"{job.record_key}/{member_index}",
            index=member_index,
            filename=Path(member.archive_path).name,
            size_bytes=member.size_bytes,
            disk_path=member.disk_path,
            content_hash=hashlib.sha256(member_bytes).hexdigest(),
            head=member_bytes[:8192],
            parent_attachment_id=parent_attachment_uuid,
            archive_path=member.archive_path,
        )
        derived_entry, derived_nested = await process_attachment(
            ctx, unit, derived_job, depth + 1
        )
        derived_entries.append(derived_entry)
        nested += derived_nested
    entry["_derived"] = derived_entries  # merged by the caller
    return nested


# ---------------------------------------------------------------------------
# email materialization
# ---------------------------------------------------------------------------


def build_email_payload(
    unit: EmailUnit,
    attachments: list[dict[str, Any]],
    *,
    is_duplicate: bool,
    duplicate_of: str | None,
) -> dict[str, Any]:
    parsed = unit.parsed
    grouped: dict[str, list[dict[str, Any]]] = {"to": [], "cc": [], "bcc": []}
    for recipient in parsed.recipients:
        grouped[recipient.kind].append({"name": recipient.name, "email": recipient.email})
    return {
        "pstforge_version": pstforge.__version__,
        "processed_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "email_id": unit.email_id,
        "content_id": unit.content_id,
        "message_id": parsed.message_id,
        "conversation_id": parsed.conversation_id,
        "in_reply_to": parsed.in_reply_to,
        "references": parsed.references,
        "parent_email_id": unit.parent_email_id,
        "source_pst": unit.source_pst,
        "folder_path": parsed.folder_path,
        "subject": parsed.subject,
        "sender": {"name": parsed.sender_name, "email": parsed.sender_email},
        "recipients": grouped,
        "recipients_source": parsed.recipients_source,
        "sent_timestamp": parsed.sent_timestamp,
        "received_timestamp": parsed.received_timestamp,
        "timestamp_tz_assumed": parsed.timestamp_tz_assumed,
        "plain_text_body": parsed.plain_text_body,
        "html_body": parsed.html_body,
        "flags": {"read": parsed.read, "flagged": parsed.flagged},
        "importance": parsed.importance,
        "categories": parsed.categories,
        "internet_headers": parsed.internet_headers,
        "is_duplicate": is_duplicate,
        "duplicate_of": duplicate_of,
        "attachments": attachments,
    }


def _flatten_attachment_entries(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Archive-derived entries are produced nested; flatten depth-first."""
    flat: list[dict[str, Any]] = []
    for entry in entries:
        derived = entry.pop("_derived", [])
        flat.append(entry)
        flat.extend(_flatten_attachment_entries(derived))
    return flat


async def _materialize_unit(ctx: Pass2Context, unit: EmailUnit) -> None:
    """Full completion ordering for one occurrence."""
    output = ctx.config.output
    json_path = email_json_path(
        output.directory, unit.email_id, shard_by_prefix=output.shard_by_prefix
    )

    if ctx.state.is_completed(unit.email_id):
        return

    if unit.is_canonical:
        entries: list[dict[str, Any]] = []
        nested_all: list[NestedEmailData] = []
        for job in unit.jobs:
            entry, nested = await process_attachment(ctx, unit, job, unit.parsed.depth)
            entries.append(entry)
            nested_all += nested
        attachments = _flatten_attachment_entries(entries)
        payload = build_email_payload(
            unit, attachments, is_duplicate=False, duplicate_of=None
        )
    else:
        canonical_id = ctx.canonical_map.get(unit.content_id)
        canonical_path = email_json_path(
            output.directory, canonical_id, shard_by_prefix=output.shard_by_prefix
        ) if canonical_id else None
        if canonical_path is None or not canonical_path.exists():
            # canonical not written yet (intra-slot tie); retry at the end
            ctx.deferred_duplicates.append(unit)
            return
        import json as json_module

        canonical_payload = json_module.loads(canonical_path.read_text("utf-8"))
        payload = build_email_payload(
            unit,
            canonical_payload.get("attachments", []),
            is_duplicate=True,
            duplicate_of=canonical_id,
        )
        ctx.report.duplicates_skipped += 1
        nested_all = []

    # (2) atomic JSON -> (3) manifest -> (4) completed_emails
    atomic_write_json(json_path, payload, pretty=output.pretty_json)
    if ctx.manifest is not None:
        ctx.manifest.append(
            email_id=unit.email_id,
            content_id=unit.content_id,
            subject=unit.parsed.subject,
            folder_path=unit.parsed.folder_path,
            is_duplicate=not unit.is_canonical,
            source_pst=unit.source_pst,
        )
    ctx.state.mark_completed(unit.email_id, unit.content_id)
    ctx.report.emails_processed += 1

    for nested_data in nested_all:
        await _materialize_nested(ctx, unit, nested_data)


async def _materialize_nested(
    ctx: Pass2Context, parent_unit: EmailUnit, data: NestedEmailData
) -> None:
    """Nested emails discovered in Pass 2 (.eml/.msg-on-disk/archive members).

    These are registered as late occurrences: content already canonical in
    Pass 1 -> duplicate; unseen content -> becomes canonical (first-seen wins;
    see docs/architecture.md for the determinism caveat).
    """
    import hashlib

    parsed = data.parsed
    body_material = (parsed.plain_text_body or parsed.html_body or parsed.subject).encode(
        "utf-8", "replace"
    )
    nested_key = (
        f"nested:{hashlib.sha256(body_material).hexdigest()[:16]}:"
        f"{parsed.message_id or parsed.subject}"
    )
    parsed.intrinsic_id = f"{parent_unit.parsed.intrinsic_id}/{nested_key}"
    parsed.parent_intrinsic = str(parent_unit.parsed.intrinsic_id)
    parsed.depth = parent_unit.parsed.depth + 1
    parsed.folder_path = parent_unit.parsed.folder_path
    parsed.folder_traversal_index = parent_unit.parsed.folder_traversal_index
    parsed.item_ordinal = parent_unit.parsed.item_ordinal

    id_seed = {str(parent_unit.parsed.intrinsic_id): parent_unit.email_id}
    fingerprint = ctx.state.get_meta(f"fingerprint:{parent_unit.source_pst}") or ""
    nested_email_id, nested_content_id, parent_email_id = compute_occurrence_ids(
        parsed, fingerprint, id_seed
    )

    canonical_id = ctx.canonical_map.get(nested_content_id)
    if canonical_id is None:
        canonical_id = ctx.state.get_canonical(nested_content_id)
    if canonical_id is None:
        ctx.state.set_canonical_bulk({nested_content_id: nested_email_id})
        ctx.canonical_map[nested_content_id] = nested_email_id
        is_canonical = True
    else:
        is_canonical = canonical_id == nested_email_id

    ctx.state.record_occurrences(
        [
            OccurrenceRow(
                email_id=nested_email_id,
                content_id=nested_content_id,
                pst_fingerprint=fingerprint,
                folder_traversal_index=parsed.folder_traversal_index,
                item_ordinal=parsed.item_ordinal,
                intrinsic_id=str(parsed.intrinsic_id),
                parent_email_id=parent_email_id,
                source_filename=parent_unit.source_pst,
            )
        ]
    )

    jobs = []
    for attachment_index, nested_attachment in enumerate(data.attachments):
        import hashlib as hashlib_module

        content = nested_attachment.disk_path.read_bytes()
        jobs.append(
            AttachmentJob(
                record_key=f"n{attachment_index}",
                index=attachment_index,
                filename=nested_attachment.filename,
                size_bytes=nested_attachment.size_bytes,
                disk_path=nested_attachment.disk_path,
                content_hash=hashlib_module.sha256(content).hexdigest(),
                head=content[:8192],
            )
        )
    unit = EmailUnit(
        parsed=parsed,
        email_id=nested_email_id,
        content_id=nested_content_id,
        parent_email_id=parent_email_id,
        source_pst=parent_unit.source_pst,
        is_canonical=is_canonical,
        jobs=jobs,
    )
    await _materialize_unit(ctx, unit)


# ---------------------------------------------------------------------------
# Pass 2 driver
# ---------------------------------------------------------------------------


def _produce_units(
    pst_path: Path,
    fingerprint: str,
    config: PSTForgeConfig,
    canonical_map: dict[str, str],
    completed: set[str],
    temp_root: Path,
    work_queue: queue_module.Queue,
    stop_event: threading.Event,
    failures: list[str],
) -> None:
    """Producer thread: parse one PST, stream attachment bytes to temp files,
    enqueue EmailUnits. Blocks on the bounded queue when the consumer lags."""
    from pstforge.parser import PSTParser

    email_ids_by_intrinsic: dict[str, str] = {}
    try:
        with PSTParser(pst_path) as parser:
            for message, parsed in parser.iter_message_handles(
                max_depth=config.pipeline.recursion_depth
            ):
                if stop_event.is_set():
                    return
                occurrence_email_id, occurrence_content_id, parent_email_id = (
                    compute_occurrence_ids(parsed, fingerprint, email_ids_by_intrinsic)
                )
                if occurrence_email_id in completed:
                    continue
                is_canonical = canonical_map.get(occurrence_content_id) == occurrence_email_id
                jobs: list[AttachmentJob] = []
                if is_canonical:
                    max_bytes = config.pipeline.max_attachment_size_mb * 1024 * 1024
                    for meta in parsed.attachments:
                        if meta.is_embedded_message:
                            continue  # embedded .msg are separate occurrences
                        if meta.size_bytes > max_bytes:
                            jobs.append(
                                AttachmentJob(
                                    record_key=meta.record_id,
                                    index=meta.index,
                                    filename=meta.filename,
                                    size_bytes=meta.size_bytes,
                                    disk_path=None,
                                    skip_reason="exceeds_size_limit",
                                )
                            )
                            continue
                        target = temp_root / uuid4().hex
                        try:
                            written, digest, head = PSTParser.write_attachment(
                                message, meta.index, target
                            )
                            jobs.append(
                                AttachmentJob(
                                    record_key=meta.record_id,
                                    index=meta.index,
                                    filename=meta.filename,
                                    size_bytes=written,
                                    disk_path=target,
                                    content_hash=digest,
                                    head=head,
                                )
                            )
                        except OSError as exc:
                            target.unlink(missing_ok=True)
                            jobs.append(
                                AttachmentJob(
                                    record_key=meta.record_id,
                                    index=meta.index,
                                    filename=meta.filename,
                                    size_bytes=meta.size_bytes,
                                    disk_path=None,
                                    skip_reason="attachment_unreadable",
                                )
                            )
                            logger.warning(
                                "attachment_read_failed",
                                email_id=occurrence_email_id,
                                error=str(exc)[:150],
                            )
                unit = EmailUnit(
                    parsed=parsed,
                    email_id=occurrence_email_id,
                    content_id=occurrence_content_id,
                    parent_email_id=parent_email_id,
                    source_pst=pst_path.name,
                    is_canonical=is_canonical,
                    jobs=jobs,
                )
                work_queue.put(unit)  # bounded: backpressure happens here
    except Exception as exc:
        failures.append(f"{pst_path.name}: {type(exc).__name__}: {str(exc)[:300]}")
    finally:
        work_queue.put(_QUEUE_SENTINEL)


async def _consume_units(
    ctx: Pass2Context, work_queue: queue_module.Queue, total_expected: int
) -> None:
    loop = asyncio.get_running_loop()
    last_progress = time.monotonic()
    started = time.monotonic()
    while True:
        unit = await loop.run_in_executor(None, work_queue.get)
        if unit is _QUEUE_SENTINEL:
            return
        try:
            await _materialize_unit(ctx, unit)
        except Exception as exc:
            ctx.report.add_error(
                f"email materialization failed: {type(exc).__name__}: {str(exc)[:200]}",
                email_id=unit.email_id,
                stack_trace=traceback.format_exc()[-2000:],
            )
            logger.error("email_failed", email_id=unit.email_id,
                         error=f"{type(exc).__name__}: {str(exc)[:200]}")
        finally:
            for job in unit.jobs:
                if job.disk_path is not None:
                    job.disk_path.unlink(missing_ok=True)

        interval = ctx.config.logging.progress_interval_seconds
        if time.monotonic() - last_progress >= interval:
            done = ctx.report.emails_processed
            rate = done / max(time.monotonic() - started, 1)
            remaining = max(total_expected - done, 0)
            logger.info(
                "progress",
                processed=done,
                total=total_expected,
                eta_seconds=int(remaining / rate) if rate > 0 else None,
            )
            last_progress = time.monotonic()


def run_pass2(
    config: PSTForgeConfig,
    state: StateDB,
    report: ReportBuilder,
    pst_paths: list[Path],
    fingerprints: dict[Path, str],
    stop_event: threading.Event,
) -> None:
    canonical_map = state.canonical_map()
    completed = state.completed_ids()
    ocr = create_adapter(config.ocr)
    limits = config.limits
    budget = OCRBudget(
        max_requests=limits.max_ocr_requests_per_run,
        max_pages=limits.max_ocr_pages_per_run,
        max_cost_usd=limits.max_estimated_cost_usd,
        price_per_1000_pages=limits.price_per_1000_pages_usd,
    )
    manifest = (
        ManifestWriter(config.output.directory / "manifest.jsonl")
        if config.output.emit_manifest
        else None
    )
    # Ascending fingerprint order == canonical selection order: canonical
    # occurrences are always materialized before their cross-PST duplicates.
    ordered = sorted(pst_paths, key=lambda path: fingerprints[path])
    total_expected = state.occurrence_count()

    with run_temp_root() as temp_root:
        ctx = Pass2Context(
            config=config,
            state=state,
            report=report,
            ocr=ocr,
            budget=budget,
            temp_root=temp_root,
            manifest=manifest,
            canonical_map=canonical_map,
            stop_event=stop_event,
        )
        try:
            for pst_path in ordered:
                if stop_event.is_set():
                    break
                fingerprint = fingerprints[pst_path]
                state.set_meta(f"fingerprint:{pst_path.name}", fingerprint)
                state.update_pst_progress(
                    fingerprint, PASS_MATERIALIZE, pst_path.name, "in_progress"
                )
                work_queue: queue_module.Queue = queue_module.Queue(
                    maxsize=config.pipeline.queue_maxsize
                )
                failures: list[str] = []
                producer = threading.Thread(
                    target=_produce_units,
                    args=(pst_path, fingerprint, config, canonical_map, completed,
                          temp_root, work_queue, stop_event, failures),
                    daemon=True,
                )
                producer.start()
                asyncio.run(_consume_units(ctx, work_queue, total_expected))
                producer.join()
                for failure in failures:
                    report.add_error(f"pass2 producer failed: {failure}")
                state.update_pst_progress(
                    fingerprint,
                    PASS_MATERIALIZE,
                    pst_path.name,
                    "done" if not failures and not stop_event.is_set() else "failed",
                )

            # Deferred duplicates: canonical is guaranteed written by now.
            if ctx.deferred_duplicates and not stop_event.is_set():
                deferred = list(ctx.deferred_duplicates)
                ctx.deferred_duplicates.clear()
                asyncio.run(_flush_deferred(ctx, deferred))
        finally:
            report.estimated_ocr_cost_usd = budget.cost_used()
            if manifest is not None:
                manifest.close()
            asyncio.run(ocr.close())


async def _flush_deferred(ctx: Pass2Context, deferred: list[EmailUnit]) -> None:
    for unit in deferred:
        try:
            await _materialize_unit(ctx, unit)
        except Exception as exc:
            ctx.report.add_error(
                f"deferred duplicate failed: {type(exc).__name__}: {str(exc)[:200]}",
                email_id=unit.email_id,
            )
    # Anything still deferred points at a canonical that was never written
    # (its PST failed): write it with skipped attachment stubs.
    for unit in ctx.deferred_duplicates:
        payload = build_email_payload(
            unit, [], is_duplicate=True,
            duplicate_of=ctx.canonical_map.get(unit.content_id),
        )
        json_path = email_json_path(
            ctx.config.output.directory, unit.email_id,
            shard_by_prefix=ctx.config.output.shard_by_prefix,
        )
        atomic_write_json(json_path, payload, pretty=ctx.config.output.pretty_json)
        if ctx.manifest is not None:
            ctx.manifest.append(
                email_id=unit.email_id, content_id=unit.content_id,
                subject=unit.parsed.subject, folder_path=unit.parsed.folder_path,
                is_duplicate=True, source_pst=unit.source_pst,
            )
        ctx.state.mark_completed(unit.email_id, unit.content_id)
        ctx.report.emails_processed += 1
        ctx.report.duplicates_skipped += 1


# ---------------------------------------------------------------------------
# orchestration
# ---------------------------------------------------------------------------


def run_pipeline(
    config: PSTForgeConfig,
    *,
    resume: bool = False,
    force: bool = False,
    accumulate: bool = False,
    dry_run: bool = False,
) -> PipelineResult:
    """Run the two-pass pipeline; the report is produced no matter what."""
    from pstforge.ids import source_pst_fingerprint
    from pstforge.parser import PSTValidationError, validate_pst

    report = ReportBuilder(
        pstforge_version=pstforge.__version__,
        config_hash=config.config_hash(),
        mode="dry-run" if dry_run else "run",
    )
    report_path = config.output.directory / config.output.report_filename
    stop_event = threading.Event()
    previous_handler = signal.getsignal(signal.SIGINT)

    def _sigint(signum: int, frame: Any) -> None:
        logger.warning("interrupt_received_finishing_current_email")
        stop_event.set()

    result = PipelineResult(status="interrupted", exit_code=130, report_path=report_path)
    state: StateDB | None = None
    try:
        signal.signal(signal.SIGINT, _sigint)

        pst_paths = discover_psts(config.input.path)
        if not pst_paths:
            raise PSTValidationError(
                f"no .pst files found at input path: {config.input.path}"
            )
        fingerprints = {path: source_pst_fingerprint(path) for path in pst_paths}
        report.source_psts = [
            {"filename": path.name, "fingerprint": fingerprints[path],
             "messages_indexed": 0}
            for path in pst_paths
        ]

        if config.input.validate_before_processing:
            for path in pst_paths:
                validate_pst(path)  # raises PSTValidationError -> exit 3

        if config.ocr.provider != "none" and not dry_run:
            print(
                "NOTICE: cloud OCR is enabled — attachment contents will be "
                "sent to Mistral's API (see docs/privacy.md)."
            )

        db_path = config.deduplication.db_path
        summary = checkpoint_summary(db_path)
        if summary.exists and not resume:
            raise CheckpointRequired(
                summary.describe()
                + "\nRun with --resume to continue, or delete the state DB to start over."
            )

        state = StateDB(db_path)
        if summary.exists and resume:
            check = verify_resume(
                state, config.config_hash(), set(fingerprints.values()),
                accumulate=accumulate,
            )
            if not check.compatible and not force:
                raise CheckpointRequired("\n".join(check.problems))

        record_run_start(
            state,
            config.config_hash(),
            set(fingerprints.values()),
            report.mode,
            datetime.now(timezone.utc).isoformat(),
        )

        # ---- Pass 1 ----
        pass1 = run_pass1(config, state, pst_paths)
        report.emails_indexed = pass1.stats.emails
        for source in report.source_psts:
            progress = state.pst_progress("pass1").get(source["fingerprint"])
            if progress:
                source["messages_indexed"] = progress["messages_indexed"]
        for pst_path_str, error in pass1.failed_psts.items():
            report.add_error(f"pass1 failed for {Path(pst_path_str).name}: {error}")

        # ---- canonical resolution (between passes) ----
        resolve_canonicals(state)

        if dry_run:
            projected_pages = pass1.stats.ocr_pages_estimate
            report.projected = {
                "emails": pass1.stats.emails,
                "attachments": pass1.stats.attachments,
                "ocr_eligible_attachments": pass1.stats.ocr_eligible_attachments,
                "ocr_pages_estimate": projected_pages,
                "estimated_cost_usd": round(
                    projected_pages / 1000.0 * config.limits.price_per_1000_pages_usd, 2
                ),
            }
            report.status = "success"
            report.exit_code = 0
            result = PipelineResult(
                status="success", exit_code=0, report_path=report_path,
                emails_indexed=pass1.stats.emails,
            )
            return result

        # ---- Pass 2 ----
        run_pass2(config, state, report, pst_paths, fingerprints, stop_event)

        if stop_event.is_set():
            report.status, report.exit_code = "interrupted", 130
        elif report.errors or pass1.failed_psts:
            report.status, report.exit_code = "partial", 1
        else:
            report.status, report.exit_code = "success", 0
        result = PipelineResult(
            status=report.status,
            exit_code=report.exit_code,
            report_path=report_path,
            emails_indexed=report.emails_indexed,
            emails_processed=report.emails_processed,
            duplicates_skipped=report.duplicates_skipped,
        )
        return result
    except CheckpointRequired:
        report.status, report.exit_code = "partial", 4
        raise
    except PSTValidationError:
        report.status, report.exit_code = "partial", 3
        raise
    finally:
        signal.signal(signal.SIGINT, previous_handler)
        if state is not None:
            state.close()
        try:
            report.write(report_path)
        except OSError as exc:
            logger.error("report_write_failed", error=str(exc)[:200])
