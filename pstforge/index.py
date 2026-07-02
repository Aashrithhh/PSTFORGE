"""Pass 1: metadata indexing.

Workers (one PST each) parse messages, compute both identifiers, hash
attachments, and return lightweight picklable rows. No OCR, no output writes.
The coordinator is the ONLY SQLite writer.

Windows uses the ``spawn`` start method: the worker entry point is a plain
module-level function taking primitives, and each worker opens its own libpff
handle — handles never cross the process boundary.
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from multiprocessing import get_context
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

if TYPE_CHECKING:
    from pstforge.parser import ParsedEmail

from pstforge.checkpoint import PASS_INDEX
from pstforge.config import PSTForgeConfig
from pstforge.dedup import OccurrenceRow, StateDB
from pstforge.ids import content_id, email_id, normalized_body_hash, source_pst_fingerprint

logger = structlog.get_logger(__name__)

#: Dry-run page heuristic: an image is one page; a PDF is estimated from size.
_PDF_BYTES_PER_PAGE_ESTIMATE = 75 * 1024


@dataclass
class Pass1Stats:
    emails: int = 0
    attachments: int = 0
    ocr_eligible_attachments: int = 0
    ocr_pages_estimate: int = 0
    attachment_kinds: dict[str, int] = field(default_factory=dict)


@dataclass
class PSTIndexResult:
    pst_path: str
    fingerprint: str
    rows: list[OccurrenceRow] = field(default_factory=list)
    stats: Pass1Stats = field(default_factory=Pass1Stats)
    error: str | None = None


def compute_occurrence_ids(
    parsed: ParsedEmail,
    fingerprint: str,
    email_ids_by_intrinsic: dict[str, str],
) -> tuple[str, str, str | None]:
    """Derive (email_id, content_id, parent_email_id) for a parsed message.

    The SINGLE code path for identity in both passes — Pass 2 must reproduce
    Pass-1 ids bit-for-bit or resume and dedup fall apart.
    """
    parent_email_id = (
        email_ids_by_intrinsic.get(parsed.parent_intrinsic)
        if parsed.parent_intrinsic
        else None
    )
    occurrence_email_id = email_id(fingerprint, parsed.intrinsic_id, parent_email_id)
    email_ids_by_intrinsic[str(parsed.intrinsic_id)] = occurrence_email_id

    # Dedup key material: recipient SMTP when known, else the display name —
    # hash input only, never output fabrication.
    recipient_keys = [
        (recipient.email or recipient.name or "") for recipient in parsed.recipients
    ]
    occurrence_content_id = content_id(
        parsed.message_id,
        parsed.sender_email,
        [key for key in recipient_keys if key],
        parsed.subject,
        parsed.sent_timestamp,
        normalized_body_hash(parsed.plain_text_body, parsed.html_body),
    )
    return occurrence_email_id, occurrence_content_id, parent_email_id


def index_single_pst(args: tuple[str, int]) -> PSTIndexResult:
    """Worker entry point (module-level: picklable under spawn)."""
    pst_path_str, max_depth = args
    pst_path = Path(pst_path_str)
    # Import inside the worker so parent-process state never leaks in.
    from pstforge.parser import PSTParser, PSTValidationError

    fingerprint = source_pst_fingerprint(pst_path)
    result = PSTIndexResult(pst_path=pst_path_str, fingerprint=fingerprint)
    email_ids_by_intrinsic: dict[str, str] = {}

    try:
        with PSTParser(pst_path) as parser:
            for parsed in parser.iter_messages(hash_attachments=True, max_depth=max_depth):
                occurrence_email_id, occurrence_content_id, parent_email_id = (
                    compute_occurrence_ids(parsed, fingerprint, email_ids_by_intrinsic)
                )
                result.rows.append(
                    OccurrenceRow(
                        email_id=occurrence_email_id,
                        content_id=occurrence_content_id,
                        pst_fingerprint=fingerprint,
                        folder_traversal_index=parsed.folder_traversal_index,
                        item_ordinal=parsed.item_ordinal,
                        intrinsic_id=str(parsed.intrinsic_id),
                        parent_email_id=parent_email_id,
                        source_filename=pst_path.name,
                    )
                )
                _accumulate_stats(result.stats, parsed)
    except PSTValidationError as exc:
        result.error = str(exc)
    except Exception as exc:  # a worker must never take down the run
        result.error = f"{type(exc).__name__}: {str(exc)[:300]}"
    return result


def _accumulate_stats(stats: Pass1Stats, parsed: ParsedEmail) -> None:
    stats.emails += 1
    for meta in parsed.attachments:
        if meta.is_embedded_message:
            continue  # nested emails count as emails, not attachments
        stats.attachments += 1
        stats.attachment_kinds[meta.detected_kind] = (
            stats.attachment_kinds.get(meta.detected_kind, 0) + 1
        )
        if meta.detected_kind == "image":
            stats.ocr_eligible_attachments += 1
            stats.ocr_pages_estimate += 1
        elif meta.detected_kind == "pdf":
            # Text-layer inspection happens in Pass 2; the dry-run projection
            # assumes PDFs may need OCR and estimates pages from size.
            stats.ocr_eligible_attachments += 1
            stats.ocr_pages_estimate += max(
                1, meta.size_bytes // _PDF_BYTES_PER_PAGE_ESTIMATE
            )


@dataclass
class Pass1Result:
    stats: Pass1Stats
    failed_psts: dict[str, str] = field(default_factory=dict)  # path -> error


def run_pass1(
    config: PSTForgeConfig,
    state: StateDB,
    pst_paths: list[Path],
) -> Pass1Result:
    """Index every PST (parallel across PSTs); coordinator writes SQLite."""
    total = Pass1Stats()
    result = Pass1Result(stats=total)

    progress = state.pst_progress(PASS_INDEX)
    pending: list[Path] = []
    for pst_path in pst_paths:
        fingerprint = source_pst_fingerprint(pst_path)
        already = progress.get(fingerprint)
        if already and already["status"] == "done":
            logger.info("pass1_skip_indexed", filename=pst_path.name)
            total.emails += already["messages_indexed"]
            continue
        if already:  # partial previous attempt: replace its rows wholesale
            state.clear_occurrences_for_pst(fingerprint)
        state.update_pst_progress(fingerprint, PASS_INDEX, pst_path.name, "in_progress")
        pending.append(pst_path)

    if not pending:
        return result

    worker_args = [(str(path), config.pipeline.recursion_depth) for path in pending]
    workers = min(config.pipeline.parser_workers, len(pending))

    outcomes: Iterable[PSTIndexResult]
    if workers == 1:
        outcomes = map(index_single_pst, worker_args)
    else:
        context = get_context("spawn")
        pool = context.Pool(processes=workers)
        outcomes = pool.imap_unordered(index_single_pst, worker_args)

    try:
        for outcome in outcomes:
            if outcome.error is not None:
                logger.error(
                    "pass1_pst_failed", filename=Path(outcome.pst_path).name,
                    error=outcome.error,
                )
                state.update_pst_progress(
                    outcome.fingerprint, PASS_INDEX,
                    Path(outcome.pst_path).name, "failed",
                )
                result.failed_psts[outcome.pst_path] = outcome.error
                continue
            state.record_occurrences(outcome.rows)
            state.update_pst_progress(
                outcome.fingerprint,
                PASS_INDEX,
                Path(outcome.pst_path).name,
                "done",
                messages_indexed=outcome.stats.emails,
            )
            total.emails += outcome.stats.emails
            total.attachments += outcome.stats.attachments
            total.ocr_eligible_attachments += outcome.stats.ocr_eligible_attachments
            total.ocr_pages_estimate += outcome.stats.ocr_pages_estimate
            for kind, count in outcome.stats.attachment_kinds.items():
                total.attachment_kinds[kind] = total.attachment_kinds.get(kind, 0) + count
            logger.info(
                "pass1_pst_indexed",
                filename=Path(outcome.pst_path).name,
                emails=outcome.stats.emails,
            )
    finally:
        if workers > 1:
            pool.close()
            pool.join()
    return result
