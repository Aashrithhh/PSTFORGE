"""Magic-byte detection; extension is only ever a tiebreaker."""
import io
import zipfile

from pstforge.detect import detect


def make_zip(members):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in members.items():
            archive.writestr(name, data)
    return buffer.getvalue()


class TestMagicBytes:
    def test_pdf(self):
        assert detect(b"%PDF-1.7 rest-of-file").kind == "pdf"

    def test_png(self):
        result = detect(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
        assert result.kind == "image"
        assert result.mime == "image/png"

    def test_jpeg(self):
        assert detect(b"\xff\xd8\xff\xe0" + b"\x00" * 16).kind == "image"

    def test_heic(self):
        assert detect(b"\x00\x00\x00\x18ftypheic" + b"\x00" * 16).kind == "image"

    def test_cfbf_ole(self):
        """Legacy Office and .msg share the OLE signature -> kind 'cfbf'."""
        assert detect(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 32).kind == "cfbf"

    def test_unknown_binary(self):
        assert detect(b"\x00\x01\x02\x03" * 100).kind == "unknown"


class TestExtensionNeverTrusted:
    def test_txt_that_is_zip_routed_as_zip(self):
        data = make_zip({"payload.txt": b"hello"})
        result = detect(data, "innocent.txt")
        assert result.kind == "zip"

    def test_jpg_that_is_pdf_routed_as_pdf(self):
        assert detect(b"%PDF-1.4 whatever", "photo.jpg").kind == "pdf"

    def test_exe_named_docx_not_ooxml(self):
        assert detect(b"MZ\x90\x00" + b"\x00" * 64, "report.docx").kind != "ooxml"


class TestOOXMLRefinement:
    def test_real_docx_layout_detected_without_extension(self):
        data = make_zip({"[Content_Types].xml": b"<Types/>", "word/document.xml": b"<w/>"})
        assert detect(data, None).kind == "ooxml"

    def test_plain_zip_stays_zip(self):
        data = make_zip({"a.txt": b"a", "b.txt": b"b"})
        assert detect(data, None).kind == "zip"


class TestTextAndEml:
    def test_rfc822_headers_detected(self):
        data = b"Received: from mail.example.com\r\nFrom: a@b.c\r\nSubject: hi\r\n\r\nBody"
        assert detect(data).kind == "eml"

    def test_plain_text(self):
        result = detect(b"just some notes\nsecond line\n", "notes.txt")
        assert result.kind == "text"

    def test_csv_mime_from_extension_tiebreak(self):
        result = detect(b"a,b,c\n1,2,3\n", "data.csv")
        assert result.kind == "text"
        assert result.mime == "text/csv"

    def test_eml_extension_tiebreak_on_text(self):
        data = b"X-Custom: 1\nSubject: hello\n\nbody text"
        assert detect(data, "mail.eml").kind == "eml"

    def test_empty_bytes(self):
        assert detect(b"").kind in ("text", "unknown")
