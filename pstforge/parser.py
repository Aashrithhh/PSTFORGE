"""PST extraction: a thin wrapper over the libpff binding plus pure
transformation helpers.

Layering rule: everything that touches ``pypff`` lives in :class:`PSTParser`
and the ``verify_libpff``/``validate_pst`` functions and imports the binding
lazily — unit tests exercise the pure helpers and mocked ``ParsedEmail``
objects without libpff installed. Each worker process opens its own PST;
libpff handles are NEVER shared or pickled.

Corruption tolerance: real PSTs contain items whose individual accessors raise
(the spike found messages where ``number_of_attachments`` fails while every
other field reads fine), so extraction guards per FIELD, not per message.
"""
from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.parser import HeaderParser
from email.utils import getaddresses
from functools import partial
from pathlib import Path
from typing import Any

import structlog

logger = structlog.get_logger(__name__)

DOCS_LINK = "https://github.com/pstforge/pstforge/blob/main/docs/troubleshooting.md"

# MAPI property tags used below.
_PR_MESSAGE_FLAGS = 0x0E07
_PR_FLAG_STATUS = 0x1090
_PR_IMPORTANCE = 0x0017
_PR_INTERNET_MESSAGE_ID = 0x1035
_PR_IN_REPLY_TO = 0x1042
_PR_INTERNET_REFERENCES = 0x1039
_PR_CONVERSATION_ID = 0x3013
_PR_SENDER_SMTP = 0x5D01
_PR_SENDER_EMAIL = 0x0C1F
_PR_SENDER_ADDRTYPE = 0x0C1E
_PR_DISPLAY_TO = 0x0E04
_PR_DISPLAY_CC = 0x0E03
_PR_DISPLAY_BCC = 0x0E02
_PR_RECIP_DISPLAY_NAME = 0x3001
_PR_RECIP_ADDRTYPE = 0x3002
_PR_RECIP_EMAIL = 0x3003
_PR_RECIP_SMTP = 0x39FE
_PR_RECIP_TYPE = 0x0C15
_PR_ATTACH_METHOD = 0x3705
_PR_ATTACH_FILENAME = 0x3704
_PR_ATTACH_LONG_FILENAME = 0x3707
_ATTACH_METHOD_EMBEDDED_MSG = 5


class PSTBindingError(Exception):
    """libpff-python is missing or the wrong module is installed."""


class PSTValidationError(Exception):
    """PST is corrupt, locked, or password-protected (CLI exit code 3)."""


@dataclass(frozen=True)
class Recipient:
    name: str | None
    email: str | None
    kind: str  # "to" | "cc" | "bcc"


@dataclass(frozen=True)
class AttachmentMeta:
    """Pass-1 attachment metadata; bytes are re-read (streamed) in Pass 2."""

    record_id: int | str  # libpff attachment identifier, or index fallback
    index: int
    filename: str | None
    size_bytes: int
    content_hash: str
    is_embedded_message: bool = False
    detected_kind: str = "unknown"  # magic-byte kind sniffed from the head chunk


@dataclass
class ParsedEmail:
    """Plain, picklable extraction result — the unit crossing process bounds."""

    intrinsic_id: int | str
    folder_path: str
    folder_traversal_index: int
    item_ordinal: int
    parent_intrinsic: str | None = None  # intrinsic key of the containing email
    depth: int = 0
    subject: str = ""
    sender_name: str | None = None
    sender_email: str | None = None
    recipients: list[Recipient] = field(default_factory=list)
    recipients_source: str = "unavailable"
    message_id: str | None = None
    in_reply_to: str | None = None
    references: list[str] = field(default_factory=list)
    conversation_id: str | None = None
    internet_headers: dict[str, Any] = field(default_factory=dict)
    sent_timestamp: str | None = None
    received_timestamp: str | None = None
    timestamp_tz_assumed: bool = False
    plain_text_body: str = ""
    html_body: str = ""
    read: bool = False
    flagged: bool = False
    importance: str = "normal"
    categories: list[str] = field(default_factory=list)
    attachments: list[AttachmentMeta] = field(default_factory=list)
    field_errors: dict[str, str] = field(default_factory=dict)


# --------------------------------------------------------------------------
# Pure helpers (unit-tested without libpff)
# --------------------------------------------------------------------------


def parse_internet_headers(raw_headers: str | None) -> dict[str, Any]:
    """Parse a transport-header block into {name: value-or-list-of-values}."""
    if not raw_headers:
        return {}
    message = HeaderParser().parsestr(raw_headers)
    parsed: dict[str, Any] = {}
    for name, value in message.items():
        cleaned = " ".join(str(value).split())
        if name in parsed:
            existing = parsed[name]
            if isinstance(existing, list):
                existing.append(cleaned)
            else:
                parsed[name] = [existing, cleaned]
        else:
            parsed[name] = cleaned
    return parsed


def _header(headers: dict[str, Any], name: str) -> str | None:
    for key, value in headers.items():
        if key.lower() == name.lower():
            return str(value[0]) if isinstance(value, list) else str(value)
    return None


def extract_references(headers: dict[str, Any], record_value: str | None) -> list[str]:
    """References: record entry preferred, else the References header."""
    raw = record_value or _header(headers, "References") or ""
    return [token for token in raw.split() if token]


def resolve_recipients(
    mapi_rows: list[dict[str, Any]] | None,
    headers: dict[str, Any],
    display_to: str | None,
    display_cc: str | None,
    display_bcc: str | None,
) -> tuple[list[Recipient], str]:
    """Recipient resolution in fidelity order (user decision, 2026-07-02):

    MAPI recipient table -> transport headers -> display fields -> unavailable.
    SMTP addresses are NEVER fabricated: a display string that merely looks
    like an address is kept as a name. Bcc is only guaranteed by the MAPI table.
    """
    if mapi_rows:
        kind_map = {1: "to", 2: "cc", 3: "bcc"}
        recipients = []
        for row in mapi_rows:
            email = row.get("smtp")
            if not email and str(row.get("addrtype", "")).upper() == "SMTP":
                email = row.get("email")
            row_type = row.get("type")
            kind = kind_map.get(row_type, "to") if isinstance(row_type, int) else "to"
            recipients.append(Recipient(name=row.get("name"), email=email or None, kind=kind))
        if recipients:
            return recipients, "mapi_table"

    header_recipients: list[Recipient] = []
    for header_name, kind in (("To", "to"), ("Cc", "cc"), ("Bcc", "bcc")):
        value = _header(headers, header_name)
        if value:
            for name, email in getaddresses([value]):
                if name or email:
                    header_recipients.append(
                        Recipient(name=name or None, email=email or None, kind=kind)
                    )
    if header_recipients:
        return header_recipients, "transport_headers"

    display_recipients: list[Recipient] = []
    for display, kind in ((display_to, "to"), (display_cc, "cc"), (display_bcc, "bcc")):
        if display:
            for part in display.split(";"):
                cleaned = part.strip()
                if cleaned:
                    display_recipients.append(Recipient(name=cleaned, email=None, kind=kind))
    if display_recipients:
        return display_recipients, "display_fields"

    return [], "unavailable"


def timestamp_to_iso(value: datetime | None) -> tuple[str | None, bool]:
    """Serialize a pypff datetime to ISO 8601, always tz-aware.

    pypff returns naive datetimes decoded from FILETIME, which the PST format
    defines as UTC; per the output contract, tz-naive sources are serialized
    as UTC with ``timestamp_tz_assumed=True``.
    """
    if value is None:
        return None, False
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc).isoformat().replace("+00:00", "Z"), True
    return value.isoformat(), False


def importance_label(value: Any) -> str:
    key = value if isinstance(value, int) else 1
    return {0: "low", 1: "normal", 2: "high"}.get(key, "normal")


# --------------------------------------------------------------------------
# libpff access (lazy imports; per-process handles)
# --------------------------------------------------------------------------


_EXPECTED_FILE_ATTRS = ("open", "get_root_folder")
_EXPECTED_MESSAGE_ATTRS = (
    "get_identifier",
    "get_transport_headers",
    "get_plain_text_body",
    "get_html_body",
    "get_number_of_attachments",
    "get_attachment",
    "get_record_set",
)


def verify_libpff() -> Any:
    """Import and sanity-check the binding at runtime, not just import time.

    Catches both a missing binding and the PANOSETI ``pypff`` astronomy package
    that `pip install pypff` silently installs.
    """
    try:
        import pypff
    except ImportError as exc:
        raise PSTBindingError(
            "The PST binding is not installed. PSTforge needs 'libpff-python' "
            "(NOT the unrelated 'pypff' package on PyPI). The provided Docker "
            f"image is the recommended runtime; see {DOCS_LINK}"
        ) from exc

    file_type = getattr(pypff, "file", None)
    message_type = getattr(pypff, "message", None)
    missing = [attr for attr in _EXPECTED_FILE_ATTRS if not hasattr(file_type, attr)]
    missing += [attr for attr in _EXPECTED_MESSAGE_ATTRS if not hasattr(message_type, attr)]
    if file_type is None or message_type is None or missing:
        raise PSTBindingError(
            "An incompatible 'pypff' module is installed (missing: "
            f"{', '.join(missing) or 'pypff.file/pypff.message'}). Install "
            f"'libpff-python' — see {DOCS_LINK}"
        )
    if not hasattr(message_type, "get_recipients"):
        raise PSTBindingError(
            "This libpff-python build lacks the recipients patch "
            "(docker/pypff-recipients.patch); To/Cc/Bcc extraction requires it. "
            f"Use the provided Docker image or apply the patch — see {DOCS_LINK}"
        )
    return pypff


def validate_pst(pst_path: Path) -> dict[str, Any]:
    """Open-and-probe validation; raises PSTValidationError (exit 3) on problems."""
    pypff = verify_libpff()
    if not pst_path.is_file():
        raise PSTValidationError(f"not a file: {pst_path}")
    handle = pypff.file()
    try:
        try:
            handle.open(str(pst_path))
        except (OSError, MemoryError) as exc:
            raise PSTValidationError(
                f"cannot open PST (corrupt, truncated, or locked by another "
                f"process): {pst_path.name}: {str(exc)[:200]}"
            ) from exc
        try:
            root = handle.get_root_folder()
            message_count = _count_messages(root)
        except OSError as exc:
            raise PSTValidationError(
                f"PST structure unreadable (corrupt or undecryptable): "
                f"{pst_path.name}: {str(exc)[:200]}"
            ) from exc
        info = {
            "filename": pst_path.name,
            "size_bytes": pst_path.stat().st_size,
            "content_type": _safe(handle, "get_content_type"),
            "encryption_type": _safe(handle, "get_encryption_type"),
            "messages": message_count,
        }
        return info
    finally:
        import contextlib

        with contextlib.suppress(OSError):
            handle.close()


def _count_messages(folder: Any) -> int:
    total = int(folder.number_of_sub_messages)
    for index in range(folder.number_of_sub_folders):
        total += _count_messages(folder.get_sub_folder(index))
    return total


def _safe(obj: Any, method: str, *args: Any) -> Any:
    try:
        return getattr(obj, method)(*args)
    except Exception:
        return None


class PSTParser:
    """Iterates a single PST. One instance per process; not picklable."""

    def __init__(self, pst_path: Path) -> None:
        self._pypff = verify_libpff()
        self.pst_path = pst_path
        self._file: Any = None

    def __enter__(self) -> PSTParser:
        self._file = self._pypff.file()
        try:
            self._file.open(str(self.pst_path))
        except (OSError, MemoryError) as exc:
            raise PSTValidationError(
                f"cannot open PST {self.pst_path.name}: {str(exc)[:200]}"
            ) from exc
        return self

    def __exit__(self, *exc_info: Any) -> None:
        if self._file is not None:
            _safe(self._file, "close")
            self._file = None

    # -- iteration ---------------------------------------------------------

    def iter_messages(
        self,
        *,
        hash_attachments: bool = True,
        max_depth: int = 10,
    ) -> Iterator[ParsedEmail]:
        """Depth-first traversal yielding one ParsedEmail per message,
        including embedded ``.msg`` messages (parents always yield before
        their children).

        ``folder_traversal_index``/``item_ordinal`` are deterministic ordering
        keys for canonical selection only; identity comes from the intrinsic id.
        """
        root = self._file.get_root_folder()
        folder_counter = [0]
        yield from self._walk_folder(root, "", folder_counter, hash_attachments, max_depth)

    def _walk_folder(
        self,
        folder: Any,
        path: str,
        folder_counter: list[int],
        hash_attachments: bool,
        max_depth: int,
    ) -> Iterator[ParsedEmail]:
        name = _safe(folder, "get_name") or ""
        here = f"{path}/{name}" if name else path
        folder_index = folder_counter[0]
        folder_counter[0] += 1

        try:
            message_count = folder.number_of_sub_messages
        except OSError as exc:
            logger.warning("folder_messages_unreadable", folder_index=folder_index,
                           error=str(exc)[:120])
            message_count = 0
        for ordinal in range(message_count):
            try:
                message = folder.get_sub_message(ordinal)
                parsed = self._parse_message(
                    message, here, folder_index, ordinal, hash_attachments
                )
            except OSError as exc:
                logger.warning(
                    "message_unreadable",
                    folder_index=folder_index,
                    item_ordinal=ordinal,
                    error=str(exc)[:120],
                )
                continue
            yield parsed
            yield from self._walk_embedded(
                message, parsed, hash_attachments, max_depth
            )

        try:
            subfolder_count = folder.number_of_sub_folders
        except OSError:
            subfolder_count = 0
        for index in range(subfolder_count):
            try:
                subfolder = folder.get_sub_folder(index)
            except OSError as exc:
                logger.warning("subfolder_unreadable", parent=folder_index,
                               error=str(exc)[:120])
                continue
            yield from self._walk_folder(
                subfolder, here, folder_counter, hash_attachments, max_depth
            )

    def _walk_embedded(
        self,
        message: Any,
        parent: ParsedEmail,
        hash_attachments: bool,
        max_depth: int,
    ) -> Iterator[ParsedEmail]:
        """Yield embedded .msg attachments as independent occurrences."""
        if parent.depth + 1 > max_depth:
            logger.warning("recursion_depth_exceeded", depth=parent.depth + 1)
            return
        for meta in parent.attachments:
            if not meta.is_embedded_message:
                continue
            try:
                attachment = message.get_attachment(meta.index)
                sub_message = attachment.get_sub_item(0)
                nested = self._parse_message(
                    sub_message,
                    parent.folder_path,
                    parent.folder_traversal_index,
                    parent.item_ordinal,
                    hash_attachments,
                )
            except (OSError, IndexError, ValueError) as exc:
                logger.warning(
                    "embedded_message_unreadable",
                    parent_intrinsic=str(parent.intrinsic_id),
                    attachment_index=meta.index,
                    error=str(exc)[:120],
                )
                continue
            # Embedded items' own identifiers are not spike-verified to be
            # stable, so nested identity chains the parent's verified key
            # with the attachment record id (intrinsic, stable).
            nested.intrinsic_id = f"{parent.intrinsic_id}/att{meta.record_id}"
            nested.parent_intrinsic = str(parent.intrinsic_id)
            nested.depth = parent.depth + 1
            yield nested
            yield from self._walk_embedded(sub_message, nested,
                                           hash_attachments, max_depth)

    # -- message extraction --------------------------------------------------

    def _parse_message(
        self,
        message: Any,
        folder_path: str,
        folder_index: int,
        ordinal: int,
        hash_attachments: bool,
    ) -> ParsedEmail:
        parsed = ParsedEmail(
            intrinsic_id=message.get_identifier(),
            folder_path=folder_path,
            folder_traversal_index=folder_index,
            item_ordinal=ordinal,
        )

        def grab(field_name: str, getter: Callable[[], Any]) -> Any:
            try:
                return getter()
            except Exception as exc:  # per-FIELD tolerance (see module docstring)
                parsed.field_errors[field_name] = str(exc)[:120]
                return None

        parsed.subject = grab("subject", message.get_subject) or ""
        parsed.sender_name = grab("sender_name", message.get_sender_name)
        parsed.plain_text_body = _decode_body(grab("plain_text_body",
                                                   message.get_plain_text_body))
        parsed.html_body = _decode_body(grab("html_body", message.get_html_body))

        raw_headers = grab("transport_headers", message.get_transport_headers)
        parsed.internet_headers = parse_internet_headers(raw_headers)

        entries = grab("record_entries", lambda: _record_entries(message)) or {}
        parsed.message_id = entries.get(_PR_INTERNET_MESSAGE_ID) or _header(
            parsed.internet_headers, "Message-ID"
        )
        parsed.in_reply_to = entries.get(_PR_IN_REPLY_TO) or _header(
            parsed.internet_headers, "In-Reply-To"
        )
        parsed.references = extract_references(
            parsed.internet_headers, entries.get(_PR_INTERNET_REFERENCES)
        )
        conversation = entries.get(_PR_CONVERSATION_ID)
        parsed.conversation_id = (
            conversation.hex() if isinstance(conversation, bytes) else conversation
        )

        sender_smtp = entries.get(_PR_SENDER_SMTP)
        if not sender_smtp and str(entries.get(_PR_SENDER_ADDRTYPE, "")).upper() == "SMTP":
            sender_smtp = entries.get(_PR_SENDER_EMAIL)
        parsed.sender_email = sender_smtp or None

        mapi_rows = grab("recipients", lambda: _recipient_rows(message))
        parsed.recipients, parsed.recipients_source = resolve_recipients(
            mapi_rows,
            parsed.internet_headers,
            entries.get(_PR_DISPLAY_TO),
            entries.get(_PR_DISPLAY_CC),
            entries.get(_PR_DISPLAY_BCC),
        )

        sent, sent_assumed = timestamp_to_iso(grab("client_submit_time",
                                                   message.get_client_submit_time))
        received, received_assumed = timestamp_to_iso(grab("delivery_time",
                                                           message.get_delivery_time))
        parsed.sent_timestamp = sent
        parsed.received_timestamp = received
        parsed.timestamp_tz_assumed = sent_assumed or received_assumed

        message_flags = entries.get(_PR_MESSAGE_FLAGS)
        parsed.read = bool(message_flags & 1) if isinstance(message_flags, int) else False
        flag_status = entries.get(_PR_FLAG_STATUS)
        parsed.flagged = flag_status == 2
        parsed.importance = importance_label(entries.get(_PR_IMPORTANCE))
        parsed.categories = []  # Keywords named-prop mapping: documented v1 limitation

        attachment_count = grab("number_of_attachments",
                                lambda: message.number_of_attachments) or 0
        for index in range(attachment_count):
            meta = grab(
                f"attachment_{index}",
                partial(self._attachment_meta, message, index, hash_attachments),
            )
            if meta is not None:
                parsed.attachments.append(meta)
        return parsed

    def _attachment_meta(
        self, message: Any, index: int, hash_attachments: bool
    ) -> AttachmentMeta:
        import hashlib

        attachment = message.get_attachment(index)
        record_id = _safe(attachment, "get_identifier")
        entries = _record_entries(attachment)
        filename = entries.get(_PR_ATTACH_LONG_FILENAME) or entries.get(_PR_ATTACH_FILENAME)
        size = attachment.get_size()
        method = entries.get(_PR_ATTACH_METHOD)
        embedded = method == _ATTACH_METHOD_EMBEDDED_MSG or bool(
            _safe(attachment, "get_number_of_sub_items")
        )

        digest = hashlib.sha256()
        detected_kind = "unknown"
        if hash_attachments and not embedded and size:
            from pstforge.detect import detect

            read_buffer = attachment.read_buffer
            remaining = size
            head: bytes | None = None
            while remaining > 0:
                chunk = read_buffer(min(remaining, 1024 * 1024))
                if not chunk:
                    break
                if head is None:
                    head = chunk[:8192]
                digest.update(chunk)
                remaining -= len(chunk)
            if head is not None:
                detected_kind = detect(head, filename).kind
        return AttachmentMeta(
            record_id=record_id if record_id is not None else index,
            index=index,
            filename=filename,
            size_bytes=size,
            content_hash=digest.hexdigest(),
            is_embedded_message=embedded,
            detected_kind=detected_kind,
        )

    def iter_message_handles(
        self, *, max_depth: int = 10
    ) -> Iterator[tuple[Any, ParsedEmail]]:
        """Pass 2 traversal: yields (live pypff message, ParsedEmail) pairs in a
        single walk so the caller can stream attachment bytes while the handle
        is current. Attachment hashing is deferred to write time (single read).
        """
        root = self._file.get_root_folder()
        folder_counter = [0]
        yield from self._walk_handles(root, "", folder_counter, max_depth)

    def _walk_handles(
        self, folder: Any, path: str, folder_counter: list[int], max_depth: int
    ) -> Iterator[tuple[Any, ParsedEmail]]:
        name = _safe(folder, "get_name") or ""
        here = f"{path}/{name}" if name else path
        folder_index = folder_counter[0]
        folder_counter[0] += 1

        try:
            message_count = folder.number_of_sub_messages
        except OSError:
            message_count = 0
        for ordinal in range(message_count):
            try:
                message = folder.get_sub_message(ordinal)
                parsed = self._parse_message(message, here, folder_index, ordinal, False)
            except OSError as exc:
                logger.warning("message_unreadable", folder_index=folder_index,
                               item_ordinal=ordinal, error=str(exc)[:120])
                continue
            yield message, parsed
            yield from self._walk_embedded_handles(message, parsed, max_depth)

        try:
            subfolder_count = folder.number_of_sub_folders
        except OSError:
            subfolder_count = 0
        for index in range(subfolder_count):
            try:
                subfolder = folder.get_sub_folder(index)
            except OSError:
                continue
            yield from self._walk_handles(subfolder, here, folder_counter, max_depth)

    def _walk_embedded_handles(
        self, message: Any, parent: ParsedEmail, max_depth: int
    ) -> Iterator[tuple[Any, ParsedEmail]]:
        if parent.depth + 1 > max_depth:
            return
        for meta in parent.attachments:
            if not meta.is_embedded_message:
                continue
            try:
                attachment = message.get_attachment(meta.index)
                sub_message = attachment.get_sub_item(0)
                nested = self._parse_message(
                    sub_message, parent.folder_path, parent.folder_traversal_index,
                    parent.item_ordinal, False,
                )
            except (OSError, IndexError, ValueError) as exc:
                logger.warning("embedded_message_unreadable",
                               parent_intrinsic=str(parent.intrinsic_id),
                               attachment_index=meta.index, error=str(exc)[:120])
                continue
            nested.intrinsic_id = f"{parent.intrinsic_id}/att{meta.record_id}"
            nested.parent_intrinsic = str(parent.intrinsic_id)
            nested.depth = parent.depth + 1
            yield sub_message, nested
            yield from self._walk_embedded_handles(sub_message, nested, max_depth)

    @staticmethod
    def write_attachment(message: Any, index: int, target: Path) -> tuple[int, str, bytes]:
        """Stream one attachment to ``target``; returns (bytes, sha256, head)."""
        import hashlib

        attachment = message.get_attachment(index)
        size = attachment.get_size()
        digest = hashlib.sha256()
        head = b""
        written = 0
        with target.open("wb") as sink:
            remaining = size
            while remaining > 0:
                chunk = attachment.read_buffer(min(remaining, 1024 * 1024))
                if not chunk:
                    break
                if not head:
                    head = chunk[:8192]
                digest.update(chunk)
                sink.write(chunk)
                written += len(chunk)
                remaining -= len(chunk)
        return written, digest.hexdigest(), head

    def _iter_folders(self, folder: Any) -> Iterator[Any]:
        yield folder
        try:
            count = folder.number_of_sub_folders
        except OSError:
            return
        for index in range(count):
            try:
                yield from self._iter_folders(folder.get_sub_folder(index))
            except OSError:
                continue


def _decode_body(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        from pstforge.encoding import decode_bytes

        return decode_bytes(value).text
    return str(value)


def _record_entries(item: Any) -> dict[int, Any]:
    """Flatten {entry_type: value} across an item's record sets."""
    entries: dict[int, Any] = {}
    for set_index in range(item.number_of_record_sets):
        record_set = item.get_record_set(set_index)
        for entry_index in range(record_set.number_of_entries):
            entry = record_set.get_entry(entry_index)
            value: Any = None
            for getter in ("get_data_as_string", "get_data_as_integer", "get_data"):
                try:
                    value = getattr(entry, getter)()
                    break
                except Exception:
                    continue
            entries.setdefault(entry.entry_type, value)
    return entries


def _recipient_rows(message: Any) -> list[dict[str, Any]] | None:
    """Read the MAPI recipients table (needs the pypff recipients patch)."""
    recipients_item = message.get_recipients()
    if recipients_item is None:
        return None
    rows = []
    for set_index in range(recipients_item.number_of_record_sets):
        record_set = recipients_item.get_record_set(set_index)
        row: dict[str, Any] = {}
        for entry_index in range(record_set.number_of_entries):
            entry = record_set.get_entry(entry_index)
            key = {
                _PR_RECIP_DISPLAY_NAME: "name",
                _PR_RECIP_SMTP: "smtp",
                _PR_RECIP_EMAIL: "email",
                _PR_RECIP_ADDRTYPE: "addrtype",
                _PR_RECIP_TYPE: "type",
            }.get(entry.entry_type)
            if key is None:
                continue
            for getter in ("get_data_as_string", "get_data_as_integer"):
                try:
                    row[key] = getattr(entry, getter)()
                    break
                except Exception:
                    continue
        if row:
            rows.append(row)
    return rows
