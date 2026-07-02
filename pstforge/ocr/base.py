"""Abstract OCR adapter. Adapters are path-based: they read from disk and
stream/chunk uploads where the provider supports it, never loading whole files
into memory when streaming is available.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path


@dataclass
class OCRResult:
    text: str | None
    confidence: float | None
    confidence_granularity: str | None  # "word" | "page" | None
    pages_processed: int
    status: str  # "success" | "failed" | "skipped"
    error: str | None


class BaseOCRAdapter(ABC):
    @abstractmethod
    async def process(self, file_path: Path, mime_type: str) -> OCRResult:
        """OCR the file at ``file_path``.

        Must never raise for a single document: provider failures come back as
        ``status="failed"`` with a reason in ``error``.
        """

    @abstractmethod
    async def close(self) -> None:
        """Release network resources; called once at pipeline shutdown."""
