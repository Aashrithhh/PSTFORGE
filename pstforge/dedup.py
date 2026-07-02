"""SQLite state store: occurrence index, canonical map, OCR cache, progress.

Concurrency contract: ONLY the coordinator process writes to this database.
Workers send results over the queue; they never touch SQLite. WAL mode keeps
reads cheap while the single writer commits.
"""
from __future__ import annotations

import sqlite3
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_SCHEMA = """
CREATE TABLE IF NOT EXISTS run_meta (
    key TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE IF NOT EXISTS pst_progress (
    pst_fingerprint TEXT NOT NULL,
    pass TEXT NOT NULL,
    filename TEXT NOT NULL,
    status TEXT NOT NULL,               -- pending | in_progress | done | failed
    messages_indexed INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL,
    PRIMARY KEY (pst_fingerprint, pass)
);
CREATE TABLE IF NOT EXISTS occurrences (
    email_id TEXT PRIMARY KEY,
    content_id TEXT NOT NULL,
    pst_fingerprint TEXT NOT NULL,
    folder_traversal_index INTEGER NOT NULL,
    item_ordinal INTEGER NOT NULL,
    intrinsic_id TEXT NOT NULL,
    parent_email_id TEXT,
    source_filename TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_occurrences_content ON occurrences(content_id);
CREATE TABLE IF NOT EXISTS content_seen (
    content_id TEXT PRIMARY KEY,
    canonical_email_id TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS completed_emails (
    email_id TEXT PRIMARY KEY,
    content_id TEXT NOT NULL,
    completed_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS ocr_cache (
    attachment_content_hash TEXT PRIMARY KEY,
    extracted_text TEXT,
    confidence REAL,
    confidence_granularity TEXT,
    pages INTEGER NOT NULL DEFAULT 0
);
"""


@dataclass(frozen=True)
class OccurrenceRow:
    email_id: str
    content_id: str
    pst_fingerprint: str
    folder_traversal_index: int
    item_ordinal: int
    intrinsic_id: str
    parent_email_id: str | None
    source_filename: str


@dataclass(frozen=True)
class OCRCacheEntry:
    extracted_text: str | None
    confidence: float | None
    confidence_granularity: str | None
    pages: int


class StateDB:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(db_path))
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.executescript(_SCHEMA)
        self._conn.commit()

    # -- run metadata --------------------------------------------------------

    def set_meta(self, key: str, value: str) -> None:
        self._conn.execute(
            "INSERT INTO run_meta(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )
        self._conn.commit()

    def get_meta(self, key: str) -> str | None:
        row = self._conn.execute("SELECT value FROM run_meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    # -- PST progress ----------------------------------------------------------

    def update_pst_progress(
        self,
        fingerprint: str,
        pass_tag: str,
        filename: str,
        status: str,
        messages_indexed: int = 0,
    ) -> None:
        self._conn.execute(
            "INSERT INTO pst_progress(pst_fingerprint, pass, filename, status,"
            " messages_indexed, updated_at) VALUES(?,?,?,?,?,?) "
            "ON CONFLICT(pst_fingerprint, pass) DO UPDATE SET "
            "status=excluded.status, messages_indexed=excluded.messages_indexed,"
            " updated_at=excluded.updated_at",
            (fingerprint, pass_tag, filename, status, messages_indexed, time.time()),
        )
        self._conn.commit()

    def pst_progress(self, pass_tag: str) -> dict[str, dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT pst_fingerprint, filename, status, messages_indexed "
            "FROM pst_progress WHERE pass=?",
            (pass_tag,),
        ).fetchall()
        return {
            fingerprint: {
                "filename": filename,
                "status": status,
                "messages_indexed": indexed,
            }
            for fingerprint, filename, status, indexed in rows
        }

    # -- occurrences (Pass 1) -------------------------------------------------

    def record_occurrences(self, rows: list[OccurrenceRow]) -> None:
        self._conn.executemany(
            "INSERT OR REPLACE INTO occurrences VALUES (?,?,?,?,?,?,?,?)",
            [
                (
                    row.email_id,
                    row.content_id,
                    row.pst_fingerprint,
                    row.folder_traversal_index,
                    row.item_ordinal,
                    str(row.intrinsic_id),
                    row.parent_email_id,
                    row.source_filename,
                )
                for row in rows
            ],
        )
        self._conn.commit()

    def iter_occurrences(self) -> Iterator[OccurrenceRow]:
        cursor = self._conn.execute(
            "SELECT email_id, content_id, pst_fingerprint, folder_traversal_index,"
            " item_ordinal, intrinsic_id, parent_email_id, source_filename FROM occurrences"
        )
        for row in cursor:
            yield OccurrenceRow(*row)

    def occurrence_count(self) -> int:
        return int(self._conn.execute("SELECT COUNT(*) FROM occurrences").fetchone()[0])

    def clear_occurrences_for_pst(self, fingerprint: str) -> None:
        """Re-index support: a PST restarted in Pass 1 replaces its old rows."""
        self._conn.execute("DELETE FROM occurrences WHERE pst_fingerprint=?", (fingerprint,))
        self._conn.commit()

    # -- canonical map (between passes) ----------------------------------------

    def set_canonical_bulk(self, mapping: dict[str, str]) -> None:
        self._conn.executemany(
            "INSERT OR REPLACE INTO content_seen(content_id, canonical_email_id) VALUES(?,?)",
            list(mapping.items()),
        )
        self._conn.commit()

    def get_canonical(self, content_id: str) -> str | None:
        row = self._conn.execute(
            "SELECT canonical_email_id FROM content_seen WHERE content_id=?", (content_id,)
        ).fetchone()
        return row[0] if row else None

    def canonical_map(self) -> dict[str, str]:
        return dict(
            self._conn.execute("SELECT content_id, canonical_email_id FROM content_seen")
        )

    # -- completion (Pass 2 resume unit) ---------------------------------------

    def mark_completed(self, email_id: str, content_id: str) -> None:
        """Step 4 of the completion ordering — MUST be called only after the
        email's JSON is atomically on disk and its manifest line appended."""
        self._conn.execute(
            "INSERT OR REPLACE INTO completed_emails VALUES (?,?,?)",
            (email_id, content_id, time.time()),
        )
        self._conn.commit()

    def is_completed(self, email_id: str) -> bool:
        return (
            self._conn.execute(
                "SELECT 1 FROM completed_emails WHERE email_id=?", (email_id,)
            ).fetchone()
            is not None
        )

    def completed_ids(self) -> set[str]:
        return {
            row[0] for row in self._conn.execute("SELECT email_id FROM completed_emails")
        }

    def completed_count(self) -> int:
        return int(self._conn.execute("SELECT COUNT(*) FROM completed_emails").fetchone()[0])

    # -- OCR cache --------------------------------------------------------------

    def ocr_cache_get(self, content_hash: str) -> OCRCacheEntry | None:
        row = self._conn.execute(
            "SELECT extracted_text, confidence, confidence_granularity, pages "
            "FROM ocr_cache WHERE attachment_content_hash=?",
            (content_hash,),
        ).fetchone()
        return OCRCacheEntry(*row) if row else None

    def ocr_cache_put(
        self,
        content_hash: str,
        text: str | None,
        confidence: float | None,
        granularity: str | None,
        pages: int,
    ) -> None:
        self._conn.execute(
            "INSERT OR REPLACE INTO ocr_cache VALUES (?,?,?,?,?)",
            (content_hash, text, confidence, granularity, pages),
        )
        self._conn.commit()

    def ocr_cache_size(self) -> int:
        return int(self._conn.execute("SELECT COUNT(*) FROM ocr_cache").fetchone()[0])

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> StateDB:
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()
