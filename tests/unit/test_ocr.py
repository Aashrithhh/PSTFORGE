"""OCR adapters: noop behavior and Mistral retry/parse logic via aioresponses."""
import asyncio
from pathlib import Path

import pytest
from aioresponses import aioresponses

from pstforge.config import OCRConfig
from pstforge.ocr import create_adapter
from pstforge.ocr.mistral import MistralOCRAdapter
from pstforge.ocr.noop import NoopOCRAdapter

BASE = "https://api.mistral.ai"
UPLOAD = f"{BASE}/v1/files"
SIGNED = f"{BASE}/v1/files/file-123/url"
OCR = f"{BASE}/v1/ocr"
DOC_URL = "https://signed.example.com/doc"


@pytest.fixture
def sample_file(tmp_path):
    path = tmp_path / "scan.pdf"
    path.write_bytes(b"%PDF-1.4 fake scanned doc")
    return path


def adapter(**kwargs):
    defaults = dict(
        api_key="sk-test",
        model="mistral-ocr-4-0",
        max_retries=2,
        retry_base_delay=0.01,
        timeout_seconds=5,
        concurrent_requests=2,
    )
    defaults.update(kwargs)
    return MistralOCRAdapter(**defaults)


def mock_happy_upload(mocked):
    mocked.post(UPLOAD, payload={"id": "file-123"})
    mocked.get(SIGNED, payload={"url": DOC_URL})


class TestNoop:
    async def test_noop_skips(self, sample_file):
        result = await NoopOCRAdapter().process(sample_file, "application/pdf")
        assert result.status == "skipped"
        assert result.error == "ocr_disabled"
        assert result.pages_processed == 0

    def test_factory_returns_noop_for_none(self):
        assert isinstance(create_adapter(OCRConfig(provider="none")), NoopOCRAdapter)

    def test_factory_returns_mistral(self):
        built = create_adapter(OCRConfig(provider="mistral", api_key="sk-x"))
        assert isinstance(built, MistralOCRAdapter)


class TestSuccess:
    async def test_word_level_confidence(self, sample_file):
        ocr = adapter()
        with aioresponses() as mocked:
            mock_happy_upload(mocked)
            mocked.post(
                OCR,
                payload={
                    "pages": [
                        {
                            "markdown": "Page one text",
                            "words": [{"confidence": 0.9}, {"confidence": 0.7}],
                        },
                        {"markdown": "Page two", "words": [{"confidence": 0.8}]},
                    ],
                    "usage_info": {"pages_processed": 2},
                },
            )
            result = await ocr.process(sample_file, "application/pdf")
        await ocr.close()
        assert result.status == "success"
        assert result.text == "Page one text\n\nPage two"
        assert result.confidence == pytest.approx(0.8)
        assert result.confidence_granularity == "word"
        assert result.pages_processed == 2

    async def test_page_level_fallback(self, sample_file):
        ocr = adapter()
        with aioresponses() as mocked:
            mock_happy_upload(mocked)
            mocked.post(
                OCR,
                payload={"pages": [{"markdown": "Text", "confidence": 0.6}]},
            )
            result = await ocr.process(sample_file, "application/pdf")
        await ocr.close()
        assert result.confidence == pytest.approx(0.6)
        assert result.confidence_granularity == "page"
        assert result.pages_processed == 1

    async def test_no_confidence_in_response(self, sample_file):
        ocr = adapter()
        with aioresponses() as mocked:
            mock_happy_upload(mocked)
            mocked.post(OCR, payload={"pages": [{"markdown": "Text"}]})
            result = await ocr.process(sample_file, "application/pdf")
        await ocr.close()
        assert result.status == "success"
        assert result.confidence is None
        assert result.confidence_granularity is None


class TestRetries:
    async def test_429_retried_then_succeeds(self, sample_file):
        ocr = adapter()
        with aioresponses() as mocked:
            mocked.post(UPLOAD, status=429, headers={"Retry-After": "0"})
            mocked.post(UPLOAD, payload={"id": "file-123"})
            mocked.get(SIGNED, payload={"url": DOC_URL})
            mocked.post(OCR, payload={"pages": [{"markdown": "ok"}]})
            result = await ocr.process(sample_file, "application/pdf")
        await ocr.close()
        assert result.status == "success"

    async def test_500_retried_then_succeeds(self, sample_file):
        ocr = adapter()
        with aioresponses() as mocked:
            mock_happy_upload(mocked)
            mocked.post(OCR, status=500)
            mocked.post(OCR, payload={"pages": [{"markdown": "recovered"}]})
            result = await ocr.process(sample_file, "application/pdf")
        await ocr.close()
        assert result.status == "success"
        assert result.text == "recovered"

    async def test_retries_exhausted_fails(self, sample_file):
        ocr = adapter(max_retries=1)
        with aioresponses() as mocked:
            mocked.post(UPLOAD, status=503)
            mocked.post(UPLOAD, status=503)
            result = await ocr.process(sample_file, "application/pdf")
        await ocr.close()
        assert result.status == "failed"
        assert "retries exhausted" in result.error

    async def test_timeout_retried(self, sample_file):
        ocr = adapter(max_retries=1)
        with aioresponses() as mocked:
            mocked.post(UPLOAD, exception=asyncio.TimeoutError())
            mocked.post(UPLOAD, payload={"id": "file-123"})
            mocked.get(SIGNED, payload={"url": DOC_URL})
            mocked.post(OCR, payload={"pages": [{"markdown": "ok"}]})
            result = await ocr.process(sample_file, "application/pdf")
        await ocr.close()
        assert result.status == "success"


class TestNonRetryable:
    @pytest.mark.parametrize("status", [400, 401, 413])
    async def test_client_errors_fail_immediately(self, sample_file, status):
        ocr = adapter()
        with aioresponses() as mocked:
            mocked.post(UPLOAD, status=status)
            result = await ocr.process(sample_file, "application/pdf")
        await ocr.close()
        assert result.status == "failed"
        assert f"HTTP {status}" in result.error
        # exactly one request: no retries for client errors
        assert len(mocked.requests) == 1

    async def test_missing_file_fails_cleanly(self, tmp_path):
        ocr = adapter()
        result = await ocr.process(tmp_path / "ghost.pdf", "application/pdf")
        await ocr.close()
        assert result.status == "failed"


class TestRequestShape:
    async def test_image_uses_image_url_document_type(self, tmp_path):
        image = tmp_path / "photo.png"
        image.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 10)
        ocr = adapter()
        with aioresponses() as mocked:
            mock_happy_upload(mocked)
            mocked.post(OCR, payload={"pages": [{"markdown": "sign text"}]})
            await ocr.process(image, "image/png")
            ocr_calls = [
                call for (method, url), calls in mocked.requests.items()
                if str(url).endswith("/v1/ocr") for call in calls
            ]
        await ocr.close()
        body = ocr_calls[0].kwargs["json"]
        assert body["document"]["type"] == "image_url"
        assert body["model"] == "mistral-ocr-4-0"
