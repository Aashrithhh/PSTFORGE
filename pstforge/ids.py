"""Deterministic identifiers.

Occurrence identity and content identity are deliberately different:

- ``email_id`` names one *occurrence* of a message (this item, in this PST).
  It is built on libpff's intrinsic per-message record identifier, which the
  feasibility spike verified to be stable across runs (decision A2). Used for
  filenames, references, and logs.
- ``content_id`` names the message *content* and is used ONLY as the
  deduplication key: two occurrences with equal content collapse to one
  canonical copy.
- ``attachment_content_hash`` (plain SHA-256 of the bytes) keys the OCR cache.
"""
from __future__ import annotations

import hashlib
import unicodedata
import uuid
from html.parser import HTMLParser
from pathlib import Path

#: Fixed project namespace: uuid5(NAMESPACE_URL, "https://github.com/pstforge/pstforge").
#: Hardcoded so every PSTforge build derives identical IDs.
PSTFORGE_NAMESPACE = uuid.UUID("72a8a82e-9a72-5ddd-9ca5-ecb88c3461f2")

_FINGERPRINT_PREFIX_BYTES = 1024 * 1024


class _HTMLTextExtractor(HTMLParser):
    """Extract visible text from HTML using the stdlib parser (never regex)."""

    _SKIP = {"script", "style", "head", "title"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._chunks: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self._SKIP:
            self._skip_depth += 1

    def handle_endtag(self, tag: str) -> None:
        if tag in self._SKIP and self._skip_depth:
            self._skip_depth -= 1

    def handle_data(self, data: str) -> None:
        if not self._skip_depth:
            self._chunks.append(data)

    def text(self) -> str:
        return " ".join(self._chunks)


def html_to_text(html: str) -> str:
    """Strip HTML to visible text via html.parser; tolerant of malformed markup."""
    extractor = _HTMLTextExtractor()
    try:
        extractor.feed(html)
        extractor.close()
    except Exception:
        # html.parser is forgiving, but hostile input gets one guarantee:
        # whatever was extracted before the failure is still used.
        pass
    return extractor.text()


def normalize_text(value: str) -> str:
    """NFC -> collapse whitespace -> strip -> casefold."""
    normalized = unicodedata.normalize("NFC", value)
    collapsed = " ".join(normalized.split())
    return collapsed.strip().casefold()


def normalized_body_hash(plain_text_body: str | None, html_body: str | None) -> str:
    """Full SHA-256 of the normalized body (plain text preferred, else stripped HTML)."""
    if plain_text_body:
        text = plain_text_body
    elif html_body:
        text = html_to_text(html_body)
    else:
        text = ""
    return hashlib.sha256(normalize_text(text).encode("utf-8")).hexdigest()


def content_id(
    message_id: str | None,
    sender_email: str | None,
    recipient_emails: list[str],
    subject: str | None,
    sent_timestamp_utc_iso: str | None,
    body_hash: str,
) -> str:
    """Dedup key for equivalent message content. NEVER used as a filename.

    ``recipient_emails`` is to+cc+bcc combined; order and case are irrelevant.
    ``body_hash`` is the full digest from :func:`normalized_body_hash`.
    """
    recipients_joined = ",".join(sorted(e.casefold() for e in recipient_emails))
    material = "|".join(
        [
            message_id or "",
            (sender_email or "").casefold(),
            recipients_joined,
            normalize_text(subject or ""),
            sent_timestamp_utc_iso or "",
            body_hash,
        ]
    )
    return str(uuid.uuid5(PSTFORGE_NAMESPACE, material))


def source_pst_fingerprint(pst_path: Path) -> str:
    """sha256(first 1 MB of the PST) + ':' + byte size."""
    size = pst_path.stat().st_size
    digest = hashlib.sha256()
    with pst_path.open("rb") as handle:
        digest.update(handle.read(_FINGERPRINT_PREFIX_BYTES))
    return f"{digest.hexdigest()}:{size}"


def email_id(
    pst_fingerprint: str,
    intrinsic_item_id: int | str,
    parent_email_id: str | None = None,
) -> str:
    """Occurrence ID (A2): built on libpff's stable intrinsic record identifier.

    ``parent_email_id`` chains nested occurrences (.msg/.eml/archive members)
    to their container so nesting never collides with top-level items.
    """
    material = f"{pst_fingerprint}|{intrinsic_item_id}|{parent_email_id or ''}"
    return str(uuid.uuid5(PSTFORGE_NAMESPACE, material))


def attachment_id(
    parent_email_id: str,
    attachment_record_id_or_index: int | str,
    filename: str | None,
    size_bytes: int,
) -> str:
    material = f"{parent_email_id}|{attachment_record_id_or_index}|{filename or ''}|{size_bytes}"
    return str(uuid.uuid5(PSTFORGE_NAMESPACE, material))


def attachment_content_hash(data: bytes) -> str:
    """SHA-256 of the raw attachment bytes; keys the OCR result cache."""
    return hashlib.sha256(data).hexdigest()
