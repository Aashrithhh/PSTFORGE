"""Content-type detection by magic bytes. The filename extension is ONLY a
tiebreaker for content that has no reliable signature (e.g. .eml, plain text).

A ``.txt`` that is really a ZIP is detected as a ZIP and becomes subject to
archive safety limits — extensions are never trusted for routing.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import PurePath

import puremagic

#: Broad routing kinds. `zip` may be refined to OOXML office by inspection;
#: `cfbf` (OLE compound file) may be a legacy Office doc OR an Outlook .msg —
#: the pipeline refines it via olefile.
KINDS = ("image", "pdf", "zip", "ooxml", "cfbf", "eml", "text", "unknown")

_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".tiff", ".tif", ".bmp", ".gif", ".heic"}
_OOXML_EXTENSIONS = {
    ".docx", ".xlsx", ".pptx", ".docm", ".xlsm", ".pptm", ".dotx", ".xltx", ".potx"
}


@dataclass(frozen=True)
class Detection:
    mime: str
    kind: str
    extension_used: bool = False  # True when only the extension tiebreaker decided


_MAGIC_TABLE: list[tuple[bytes, int, str, str]] = [
    (b"%PDF-", 0, "application/pdf", "pdf"),
    (b"PK\x03\x04", 0, "application/zip", "zip"),
    (b"PK\x05\x06", 0, "application/zip", "zip"),  # empty archive
    (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1", 0, "application/x-ole-storage", "cfbf"),
    (b"\x89PNG\r\n\x1a\n", 0, "image/png", "image"),
    (b"\xff\xd8\xff", 0, "image/jpeg", "image"),
    (b"GIF87a", 0, "image/gif", "image"),
    (b"GIF89a", 0, "image/gif", "image"),
    (b"BM", 0, "image/bmp", "image"),
    (b"II*\x00", 0, "image/tiff", "image"),
    (b"MM\x00*", 0, "image/tiff", "image"),
    (b"ftypheic", 4, "image/heic", "image"),
    (b"ftypheix", 4, "image/heic", "image"),
    (b"ftypmif1", 4, "image/heif", "image"),
]


def _looks_like_email(data: bytes) -> bool:
    head = data[:2048].lstrip()
    for marker in (b"Received:", b"From:", b"Return-Path:", b"Message-ID:", b"MIME-Version:"):
        if head.startswith(marker):
            return True
    return False


def _looks_like_text(data: bytes) -> bool:
    sample = data[:4096]
    if not sample:
        return True
    if b"\x00" in sample:
        return False
    printable = sum(byte in (9, 10, 13) or 32 <= byte < 127 or byte >= 128 for byte in sample)
    return printable / len(sample) > 0.95


def _refine_zip(data: bytes, filename: str | None) -> Detection:
    """OOXML documents are ZIPs; look for their required first member."""
    # The [Content_Types].xml member name appears in the local file header
    # region for every OOXML file; a cheap prefix scan avoids full unzipping
    # of possibly hostile data here.
    if b"[Content_Types].xml" in data[:4096]:
        return Detection("application/vnd.openxmlformats-officedocument", "ooxml")
    if filename and PurePath(filename).suffix.lower() in _OOXML_EXTENSIONS:
        # Extension used only to break the zip/ooxml tie, never to invent a type.
        return Detection("application/vnd.openxmlformats-officedocument", "ooxml", True)
    return Detection("application/zip", "zip")


def detect(data: bytes, filename: str | None = None) -> Detection:
    """Detect the routing type of ``data`` from magic bytes."""
    for signature, offset, mime, kind in _MAGIC_TABLE:
        if data[offset : offset + len(signature)] == signature:
            if kind == "zip":
                return _refine_zip(data, filename)
            return Detection(mime, kind)

    # puremagic catches formats beyond the table (extension ignored on purpose).
    try:
        matches = puremagic.magic_string(data)
    except Exception:
        matches = []
    if matches:
        best = matches[0]
        mime = best.mime_type or "application/octet-stream"
        if mime.startswith("image/"):
            return Detection(mime, "image")
        if mime == "application/pdf":
            return Detection(mime, "pdf")
        if mime == "application/zip":
            return _refine_zip(data, filename)

    if _looks_like_email(data):
        return Detection("message/rfc822", "eml")

    if _looks_like_text(data):
        suffix = PurePath(filename).suffix.lower() if filename else ""
        if suffix == ".eml":
            return Detection("message/rfc822", "eml", True)
        mime = "text/csv" if suffix == ".csv" else "text/plain"
        return Detection(mime, "text", bool(suffix))

    return Detection("application/octet-stream", "unknown")
