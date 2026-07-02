"""Mistral OCR adapter.

Flow per document (all endpoints under ``https://api.mistral.ai``):

1. ``POST /v1/files`` (multipart, purpose=ocr) — the file is streamed from
   disk in chunks, never fully buffered.
2. ``GET /v1/files/{id}/url`` — short-lived signed URL.
3. ``POST /v1/ocr`` — model + document URL; word-level detail requested.

Retry policy (only steps that hit the API): exponential backoff with jitter on
429/5xx/timeouts, honoring ``Retry-After``; 4xx client errors (400/401/413/...)
fail the attachment immediately. A semaphore caps concurrent requests.
"""
from __future__ import annotations

import asyncio
import json
import random
from pathlib import Path
from typing import Any

import aiohttp
import structlog

from pstforge.ocr.base import BaseOCRAdapter, OCRResult

logger = structlog.get_logger(__name__)

_RETRYABLE_STATUSES = {429, 500, 502, 503, 504}
_UPLOAD_CHUNK_BYTES = 1024 * 1024


class _RetryableError(Exception):
    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class _FatalAPIError(Exception):
    pass


def _file_sender(path: Path):  # type: ignore[no-untyped-def]
    async def sender():  # type: ignore[no-untyped-def]
        with path.open("rb") as handle:
            while True:
                chunk = handle.read(_UPLOAD_CHUNK_BYTES)
                if not chunk:
                    break
                yield chunk

    return sender()


class MistralOCRAdapter(BaseOCRAdapter):
    def __init__(
        self,
        api_key: str,
        model: str = "mistral-ocr-4-0",
        *,
        max_retries: int = 3,
        retry_base_delay: float = 2.0,
        timeout_seconds: float = 60.0,
        concurrent_requests: int = 5,
        base_url: str = "https://api.mistral.ai",
    ) -> None:
        self._api_key = api_key
        self._model = model
        self._max_retries = max_retries
        self._retry_base_delay = retry_base_delay
        self._timeout = aiohttp.ClientTimeout(total=timeout_seconds)
        self._semaphore = asyncio.Semaphore(concurrent_requests)
        self._base_url = base_url.rstrip("/")
        self._session: aiohttp.ClientSession | None = None

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._api_key}"}

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=self._timeout)
        return self._session

    async def _raise_for_status(self, response: aiohttp.ClientResponse) -> None:
        if response.status < 400:
            return
        body = (await response.text())[:200]
        if response.status in _RETRYABLE_STATUSES:
            retry_after: float | None = None
            header = response.headers.get("Retry-After")
            if header:
                try:
                    retry_after = float(header)
                except ValueError:
                    retry_after = None
            raise _RetryableError(f"HTTP {response.status}: {body}", retry_after)
        raise _FatalAPIError(f"HTTP {response.status}: {body}")

    async def _with_retries(self, description: str, coro_factory):  # type: ignore[no-untyped-def]
        attempt = 0
        while True:
            try:
                return await coro_factory()
            except _RetryableError as exc:
                if attempt >= self._max_retries:
                    raise _FatalAPIError(
                        f"{description}: retries exhausted after {attempt + 1} attempts: {exc}"
                    ) from exc
                delay = exc.retry_after
                if delay is None:
                    delay = self._retry_base_delay * (2**attempt) + random.uniform(0, 1)
                logger.warning(
                    "ocr_retry", step=description, attempt=attempt + 1, delay=round(delay, 2)
                )
                await asyncio.sleep(delay)
                attempt += 1
            except (asyncio.TimeoutError, aiohttp.ClientConnectionError) as exc:
                if attempt >= self._max_retries:
                    raise _FatalAPIError(
                        f"{description}: retries exhausted after {attempt + 1} attempts: "
                        f"{type(exc).__name__}"
                    ) from exc
                delay = self._retry_base_delay * (2**attempt) + random.uniform(0, 1)
                logger.warning(
                    "ocr_retry", step=description, attempt=attempt + 1, delay=round(delay, 2)
                )
                await asyncio.sleep(delay)
                attempt += 1

    async def _upload(self, file_path: Path) -> str:
        session = await self._get_session()

        async def attempt():  # type: ignore[no-untyped-def]
            form = aiohttp.FormData()
            form.add_field("purpose", "ocr")
            form.add_field(
                "file",
                _file_sender(file_path),
                filename=file_path.name,
                content_type="application/octet-stream",
            )
            async with session.post(
                f"{self._base_url}/v1/files", data=form, headers=self._headers()
            ) as response:
                await self._raise_for_status(response)
                payload = await response.json()
            file_id = payload.get("id")
            if not file_id:
                raise _FatalAPIError("upload response missing file id")
            return str(file_id)

        return str(await self._with_retries("upload", attempt))

    async def _signed_url(self, file_id: str) -> str:
        session = await self._get_session()

        async def attempt():  # type: ignore[no-untyped-def]
            async with session.get(
                f"{self._base_url}/v1/files/{file_id}/url", headers=self._headers()
            ) as response:
                await self._raise_for_status(response)
                payload = await response.json()
            url = payload.get("url")
            if not url:
                raise _FatalAPIError("signed-url response missing url")
            return str(url)

        return str(await self._with_retries("signed_url", attempt))

    async def _run_ocr(self, document_url: str, mime_type: str) -> dict[str, Any]:
        session = await self._get_session()
        document_type = "image_url" if mime_type.startswith("image/") else "document_url"
        body = {
            "model": self._model,
            "document": {"type": document_type, document_type: document_url},
            # Word-level detail is requested; the parser below degrades to
            # page-level or no confidence when the response lacks it.
            "include_word_confidence": True,
        }

        async def attempt():  # type: ignore[no-untyped-def]
            async with session.post(
                f"{self._base_url}/v1/ocr",
                json=body,
                headers={**self._headers(), "Content-Type": "application/json"},
            ) as response:
                await self._raise_for_status(response)
                return await response.json()

        payload: dict[str, Any] = await self._with_retries("ocr", attempt)
        return payload

    @staticmethod
    def _parse_response(payload: dict[str, Any]) -> tuple[str, float | None, str | None, int]:
        pages = payload.get("pages") or []
        text = "\n\n".join(str(page.get("markdown") or page.get("text") or "") for page in pages)

        word_confidences: list[float] = []
        page_confidences: list[float] = []
        for page in pages:
            for word in page.get("words") or []:
                value = word.get("confidence")
                if isinstance(value, (int, float)):
                    word_confidences.append(float(value))
            value = page.get("confidence")
            if isinstance(value, (int, float)):
                page_confidences.append(float(value))

        if word_confidences:
            confidence = sum(word_confidences) / len(word_confidences)
            granularity: str | None = "word"
        elif page_confidences:
            confidence = sum(page_confidences) / len(page_confidences)
            granularity = "page"
        else:
            confidence, granularity = None, None

        usage = payload.get("usage_info") or {}
        pages_processed = int(usage.get("pages_processed") or len(pages))
        return text, confidence, granularity, pages_processed

    async def process(self, file_path: Path, mime_type: str) -> OCRResult:
        async with self._semaphore:
            try:
                file_id = await self._upload(file_path)
                url = await self._signed_url(file_id)
                payload = await self._run_ocr(url, mime_type)
                text, confidence, granularity, pages = self._parse_response(payload)
                return OCRResult(
                    text=text,
                    confidence=confidence,
                    confidence_granularity=granularity,
                    pages_processed=pages,
                    status="success",
                    error=None,
                )
            except (_FatalAPIError, json.JSONDecodeError, aiohttp.ClientError, OSError) as exc:
                logger.warning("ocr_failed", file=file_path.name, error=str(exc)[:200])
                return OCRResult(
                    text=None,
                    confidence=None,
                    confidence_granularity=None,
                    pages_processed=0,
                    status="failed",
                    error=str(exc)[:500],
                )

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
