"""OCR adapters. ``create_adapter`` picks the implementation from config."""
from __future__ import annotations

from pstforge.config import OCRConfig
from pstforge.ocr.base import BaseOCRAdapter, OCRResult
from pstforge.ocr.noop import NoopOCRAdapter

__all__ = ["BaseOCRAdapter", "NoopOCRAdapter", "OCRResult", "create_adapter"]


def create_adapter(config: OCRConfig) -> BaseOCRAdapter:
    if config.provider == "none":
        return NoopOCRAdapter()
    from pstforge.ocr.mistral import MistralOCRAdapter

    assert config.api_key is not None  # enforced by config validation
    return MistralOCRAdapter(
        api_key=config.api_key,
        model=config.model,
        max_retries=config.max_retries,
        retry_base_delay=config.retry_base_delay,
        timeout_seconds=config.timeout_seconds,
        concurrent_requests=config.concurrent_requests,
    )
