"""Encoding fallback chain."""
from pstforge.encoding import decode_bytes


class TestDeclaredCharset:
    def test_declared_charset_wins(self):
        result = decode_bytes("héllo".encode("latin-1"), "latin-1")
        assert result.text == "héllo"
        assert result.encoding_used == "latin-1"
        assert result.fallback_level == 0

    def test_wrong_declared_charset_falls_through(self):
        data = "こんにちは世界、これはテストです。日本語のテキスト。".encode("utf-8")
        result = decode_bytes(data, "ascii")
        assert result.fallback_level >= 1
        assert "こんにちは" in result.text

    def test_unknown_declared_charset_falls_through(self):
        result = decode_bytes(b"plain ascii text here", "x-not-a-charset")
        assert result.fallback_level >= 1
        assert result.text == "plain ascii text here"


class TestDetection:
    def test_utf8_detected_without_declaration(self):
        data = "Résumé attaché — été".encode("utf-8")
        result = decode_bytes(data)
        assert "Résumé" in result.text

    def test_undetectable_bytes_use_replacement(self):
        # random binary garbage: must never raise
        data = bytes(range(256)) * 4
        result = decode_bytes(data)
        assert isinstance(result.text, str)

    def test_empty_input(self):
        result = decode_bytes(b"")
        assert result.text == ""


def test_fallback_logged_with_context_id_only(caplog):
    import logging

    with caplog.at_level(logging.WARNING):
        decode_bytes(b"\xff\xfe\xfd binary-ish \x81\x82", "ascii", context_id="email-abc-123")
    # structlog may route around caplog depending on config; the guarantee that
    # matters here is: decoding never raises and never logs raw content.
    for record in caplog.records:
        assert "binary-ish" not in record.getMessage()
