"""Offline mode: the safe default. No bytes ever leave the machine."""
from __future__ import annotations

from pathlib import Path

from pstforge.ocr.base import BaseOCRAdapter, OCRResult


class NoopOCRAdapter(BaseOCRAdapter):
    """Returns skipped/ocr_disabled for everything."""

    async def process(self, file_path: Path, mime_type: str) -> OCRResult:
        return OCRResult(
            text=None,
            confidence=None,
            confidence_granularity=None,
            pages_processed=0,
            status="skipped",
            error="ocr_disabled",
        )

    async def close(self) -> None:
        return None
