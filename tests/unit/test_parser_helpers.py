"""Pure parser helpers — no libpff required."""
import sys
import types
from datetime import datetime, timezone

import pytest

from pstforge.parser import (
    PSTBindingError,
    extract_references,
    importance_label,
    parse_internet_headers,
    resolve_recipients,
    timestamp_to_iso,
    verify_libpff,
)


class TestHeaderParsing:
    def test_basic_headers(self):
        raw = (
            "Message-ID: <abc@example.com>\r\n"
            "In-Reply-To: <parent@example.com>\r\n"
            "References: <a@x> <b@x>\r\n"
            "Subject: Hello\r\n"
        )
        headers = parse_internet_headers(raw)
        assert headers["Message-ID"] == "<abc@example.com>"
        assert headers["References"] == "<a@x> <b@x>"

    def test_folded_header_unfolded(self):
        raw = "Subject: a very\r\n  long folded subject\r\n"
        assert parse_internet_headers(raw)["Subject"] == "a very long folded subject"

    def test_repeated_headers_become_list(self):
        raw = "Received: hop1\r\nReceived: hop2\r\n"
        assert parse_internet_headers(raw)["Received"] == ["hop1", "hop2"]

    def test_none_and_empty(self):
        assert parse_internet_headers(None) == {}
        assert parse_internet_headers("") == {}

    def test_references_from_record_entry_preferred(self):
        headers = {"References": "<h@x>"}
        assert extract_references(headers, "<r1@x> <r2@x>") == ["<r1@x>", "<r2@x>"]
        assert extract_references(headers, None) == ["<h@x>"]
        assert extract_references({}, None) == []


class TestRecipientResolution:
    MAPI = [
        {"name": "Bob", "smtp": "bob@x.com", "type": 1},
        {"name": "Carol", "email": "carol@x.com", "addrtype": "SMTP", "type": 2},
        {"name": "Dave Hidden", "type": 3},
    ]

    def test_mapi_table_first(self):
        recipients, source = resolve_recipients(self.MAPI, {"To": "z@z.com"}, "T", "C", None)
        assert source == "mapi_table"
        assert [(r.kind, r.email) for r in recipients] == [
            ("to", "bob@x.com"),
            ("cc", "carol@x.com"),
            ("bcc", None),
        ]

    def test_smtp_never_fabricated_from_display_name(self):
        rows = [{"name": "eve@looks-like-email.com", "type": 1}]
        recipients, source = resolve_recipients(rows, {}, None, None, None)
        assert source == "mapi_table"
        assert recipients[0].email is None
        assert recipients[0].name == "eve@looks-like-email.com"

    def test_non_smtp_addrtype_not_promoted(self):
        rows = [{"name": "X", "email": "/o=Org/cn=Recip", "addrtype": "EX", "type": 1}]
        recipients, _ = resolve_recipients(rows, {}, None, None, None)
        assert recipients[0].email is None

    def test_headers_fallback(self):
        headers = {"To": "Bob <bob@x.com>, carol@x.com", "Cc": "Dan <dan@x.com>"}
        recipients, source = resolve_recipients(None, headers, None, None, None)
        assert source == "transport_headers"
        assert ("to", "bob@x.com") in [(r.kind, r.email) for r in recipients]
        assert ("cc", "dan@x.com") in [(r.kind, r.email) for r in recipients]

    def test_display_fields_fallback_names_only(self):
        recipients, source = resolve_recipients(None, {}, "Alice; Bob", "Carol", None)
        assert source == "display_fields"
        assert all(r.email is None for r in recipients)
        assert [(r.kind, r.name) for r in recipients] == [
            ("to", "Alice"),
            ("to", "Bob"),
            ("cc", "Carol"),
        ]

    def test_unavailable(self):
        recipients, source = resolve_recipients(None, {}, None, None, None)
        assert recipients == []
        assert source == "unavailable"

    def test_empty_mapi_falls_through(self):
        recipients, source = resolve_recipients([], {"To": "a@b.c"}, None, None, None)
        assert source == "transport_headers"


class TestTimestamps:
    def test_naive_becomes_utc_with_flag(self):
        iso, assumed = timestamp_to_iso(datetime(2024, 3, 1, 10, 30))
        assert iso == "2024-03-01T10:30:00Z"
        assert assumed is True

    def test_aware_kept_without_flag(self):
        aware = datetime(2024, 3, 1, 10, 30, tzinfo=timezone.utc)
        iso, assumed = timestamp_to_iso(aware)
        assert assumed is False
        assert "2024-03-01T10:30:00" in iso

    def test_none(self):
        assert timestamp_to_iso(None) == (None, False)


def test_importance_labels():
    assert importance_label(0) == "low"
    assert importance_label(1) == "normal"
    assert importance_label(2) == "high"
    assert importance_label(None) == "normal"
    assert importance_label(99) == "normal"


class TestBindingVerification:
    def test_missing_binding(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "pypff", None)
        with pytest.raises(PSTBindingError, match="libpff-python"):
            verify_libpff()

    def test_wrong_module_detected(self, monkeypatch):
        """The PANOSETI 'pypff' package lacks the libyal API surface."""
        impostor = types.ModuleType("pypff")
        impostor.some_astronomy_thing = object()
        monkeypatch.setitem(sys.modules, "pypff", impostor)
        with pytest.raises(PSTBindingError, match="libpff-python"):
            verify_libpff()

    def test_unpatched_binding_detected(self, monkeypatch):
        """A stock libpff-python build without the recipients patch is refused."""
        fake = types.ModuleType("pypff")

        class FakeFile:
            open = get_root_folder = lambda self: None

        class FakeMessage:
            pass

        for attr in (
            "get_identifier", "get_transport_headers", "get_plain_text_body",
            "get_html_body", "get_number_of_attachments", "get_attachment",
            "get_record_set",
        ):
            setattr(FakeMessage, attr, lambda self: None)
        fake.file = FakeFile
        fake.message = FakeMessage
        monkeypatch.setitem(sys.modules, "pypff", fake)
        with pytest.raises(PSTBindingError, match="recipients patch"):
            verify_libpff()
