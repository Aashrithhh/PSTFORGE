"""Byte-to-text decoding with a deterministic fallback chain.

Chain: declared MIME charset -> charset-normalizer detection -> UTF-8 with
replacement characters. Every fallback step is logged (by context id only —
never content) so encoding damage is traceable per email.
"""
from __future__ import annotations

import codecs
from dataclasses import dataclass

import structlog
from charset_normalizer import from_bytes

logger = structlog.get_logger(__name__)


@dataclass(frozen=True)
class DecodedText:
    text: str
    encoding_used: str
    fallback_level: int  # 0 = declared charset, 1 = detected, 2 = utf-8/replace


def _charset_is_known(charset: str) -> bool:
    try:
        codecs.lookup(charset)
        return True
    except LookupError:
        return False


def decode_bytes(
    data: bytes,
    declared_charset: str | None = None,
    *,
    context_id: str | None = None,
) -> DecodedText:
    """Decode ``data`` to text, degrading gracefully and loudly."""
    if declared_charset and _charset_is_known(declared_charset):
        try:
            return DecodedText(data.decode(declared_charset), declared_charset, 0)
        except (UnicodeDecodeError, ValueError):
            logger.warning(
                "declared_charset_failed",
                context_id=context_id,
                declared_charset=declared_charset,
            )
    elif declared_charset:
        logger.warning(
            "declared_charset_unknown",
            context_id=context_id,
            declared_charset=declared_charset,
        )

    best = from_bytes(data).best()
    if best is not None and best.encoding:
        try:
            text = data.decode(best.encoding)
            logger.debug(
                "charset_detected",
                context_id=context_id,
                encoding=best.encoding,
            )
            return DecodedText(text, best.encoding, 1)
        except (UnicodeDecodeError, ValueError):
            pass

    logger.warning("charset_fallback_utf8_replace", context_id=context_id)
    return DecodedText(data.decode("utf-8", errors="replace"), "utf-8+replace", 2)
