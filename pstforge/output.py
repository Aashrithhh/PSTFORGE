"""Output writing: sharded atomic JSON, manifest, and the pipeline report.

Atomicity contract: email JSON is written to ``{path}.tmp``, fsynced, then
``os.replace``d — a crash never leaves partial JSON at a final path. The
manifest line for an email is appended only AFTER its JSON is committed, and
the ``completed_emails`` row only after the manifest line (see §4 completion
ordering). The report is written by the pipeline's ``finally`` — always.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from importlib import resources
from pathlib import Path
from typing import IO, Any

import structlog

logger = structlog.get_logger(__name__)


def atomic_write_json(path: Path, payload: dict[str, Any], *, pretty: bool = True) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    encoded = json.dumps(
        payload, ensure_ascii=False, indent=2 if pretty else None, sort_keys=False
    )
    with tmp_path.open("w", encoding="utf-8") as handle:
        handle.write(encoded)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp_path, path)


def email_json_path(output_dir: Path, email_id: str, *, shard_by_prefix: bool = True) -> Path:
    """git-object-style sharding: output/ab/{email_id}.json."""
    if shard_by_prefix:
        return output_dir / email_id[:2] / f"{email_id}.json"
    return output_dir / f"{email_id}.json"


class ManifestWriter:
    """Append-only JSONL manifest; one line per committed email occurrence."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._handle: IO[str] = path.open("a", encoding="utf-8")
        self._since_fsync = 0

    def append(
        self,
        *,
        email_id: str,
        content_id: str,
        subject: str,
        folder_path: str,
        is_duplicate: bool,
        source_pst: str,
    ) -> None:
        line = json.dumps(
            {
                "email_id": email_id,
                "content_id": content_id,
                "subject": subject,
                "folder_path": folder_path,
                "is_duplicate": is_duplicate,
                "source_pst": source_pst,
            },
            ensure_ascii=False,
        )
        self._handle.write(line + "\n")
        self._handle.flush()
        self._since_fsync += 1
        if self._since_fsync >= 100:
            os.fsync(self._handle.fileno())
            self._since_fsync = 0

    def existing_email_ids(self) -> set[str]:
        """Read back committed ids (resume support); tolerates a torn last line."""
        if not self.path.exists():
            return set()
        ids: set[str] = set()
        with self.path.open("r", encoding="utf-8") as handle:
            for line in handle:
                try:
                    ids.add(json.loads(line)["email_id"])
                except (json.JSONDecodeError, KeyError):
                    continue
        return ids

    def close(self) -> None:
        if not self._handle.closed:
            self._handle.flush()
            os.fsync(self._handle.fileno())
            self._handle.close()


@dataclass
class ReportBuilder:
    """Accumulates counters during the run; serialized in the pipeline finally."""

    pstforge_version: str
    config_hash: str
    mode: str = "run"
    status: str = "interrupted"  # pessimistic default until the run finishes
    exit_code: int = 130
    source_psts: list[dict[str, Any]] = field(default_factory=list)
    emails_indexed: int = 0
    emails_processed: int = 0
    duplicates_skipped: int = 0
    attachments_processed: int = 0
    ocr_pages_processed: int = 0
    ocr_cache_hits: int = 0
    estimated_ocr_cost_usd: float = 0.0
    projected: dict[str, Any] | None = None
    skip_reasons: dict[str, int] = field(default_factory=dict)
    errors: list[dict[str, Any]] = field(default_factory=list)

    def add_skip(self, reason: str) -> None:
        self.skip_reasons[reason] = self.skip_reasons.get(reason, 0) + 1

    def add_error(
        self,
        error: str,
        *,
        email_id: str | None = None,
        attachment_id: str | None = None,
        stack_trace: str | None = None,
    ) -> None:
        self.errors.append(
            {
                "email_id": email_id,
                "attachment_id": attachment_id,
                "error": error,
                "stack_trace": stack_trace,
            }
        )

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "pstforge_version": self.pstforge_version,
            "generated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "status": self.status,
            "exit_code": self.exit_code,
            "mode": self.mode,
            "config_hash": self.config_hash,
            "source_psts": self.source_psts,
            "emails_indexed": self.emails_indexed,
            "emails_processed": self.emails_processed,
            "duplicates_skipped": self.duplicates_skipped,
            "attachments_processed": self.attachments_processed,
            "ocr_pages_processed": self.ocr_pages_processed,
            "ocr_cache_hits": self.ocr_cache_hits,
            "estimated_ocr_cost_usd": round(self.estimated_ocr_cost_usd, 4),
            "skip_reasons": self.skip_reasons,
            "errors": self.errors,
        }
        if self.projected is not None:
            payload["projected"] = self.projected
        return payload

    def write(self, path: Path) -> None:
        atomic_write_json(path, self.to_dict(), pretty=True)
        logger.info("report_written", path=str(path), status=self.status)


def load_schema(name: str) -> dict[str, Any]:
    """Load a packaged public schema ('email' or 'report')."""
    text = (
        resources.files("pstforge.schemas").joinpath(f"{name}.schema.json").read_text("utf-8")
    )
    schema: dict[str, Any] = json.loads(text)
    return schema


def validate_email_payload(payload: dict[str, Any]) -> None:
    """Schema-validate an email JSON (used by tests and integration checks)."""
    import jsonschema

    jsonschema.validate(payload, load_schema("email"))


def validate_report_payload(payload: dict[str, Any]) -> None:
    import jsonschema

    jsonschema.validate(payload, load_schema("report"))
