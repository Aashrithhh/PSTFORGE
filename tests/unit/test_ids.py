"""ID determinism, occurrence-vs-content separation, and the A2 assumption."""
import uuid

import pytest

from pstforge.ids import (
    attachment_content_hash,
    attachment_id,
    content_id,
    email_id,
    html_to_text,
    normalize_text,
    normalized_body_hash,
    source_pst_fingerprint,
)

FP = "ab" * 32 + ":12345"


def make_content_id(**overrides):
    kwargs = dict(
        message_id="<msg-1@example.com>",
        sender_email="alice@example.com",
        recipient_emails=["bob@example.com", "carol@example.com"],
        subject="Quarterly Report",
        sent_timestamp_utc_iso="2024-03-01T10:00:00+00:00",
        body_hash=normalized_body_hash("Hello world", None),
    )
    kwargs.update(overrides)
    return content_id(**kwargs)


class TestContentId:
    def test_deterministic(self):
        assert make_content_id() == make_content_id()

    def test_is_uuid(self):
        uuid.UUID(make_content_id())

    def test_recipient_order_and_case_irrelevant(self):
        a = make_content_id(recipient_emails=["Bob@Example.com", "carol@example.com"])
        b = make_content_id(recipient_emails=["carol@example.com", "bob@example.com"])
        assert a == b

    def test_missing_message_id_still_deterministic(self):
        assert make_content_id(message_id=None) == make_content_id(message_id=None)
        assert make_content_id(message_id=None) != make_content_id()

    def test_subject_normalization(self):
        a = make_content_id(subject="  Quarterly   REPORT ")
        assert a == make_content_id()

    def test_body_changes_content_id(self):
        other = make_content_id(body_hash=normalized_body_hash("Different body", None))
        assert other != make_content_id()


class TestEmailId:
    def test_a2_same_intrinsic_id_same_email_id(self):
        """Feed the same intrinsic id twice => identical occurrence id (A2)."""
        assert email_id(FP, 2097188) == email_id(FP, 2097188)

    def test_differs_by_intrinsic_id(self):
        assert email_id(FP, 2097188) != email_id(FP, 2097252)

    def test_differs_by_pst(self):
        assert email_id(FP, 2097188) != email_id("cd" * 32 + ":999", 2097188)

    def test_nested_parent_changes_id(self):
        parent = email_id(FP, 2097188)
        assert email_id(FP, 42, parent) != email_id(FP, 42)

    def test_occurrence_vs_content_separation(self):
        """Identical content in two PSTs: same content_id, different email_id."""
        c1, c2 = make_content_id(), make_content_id()
        e1 = email_id(FP, 100)
        e2 = email_id("ef" * 32 + ":500", 100)
        assert c1 == c2
        assert e1 != e2


class TestAttachment:
    def test_attachment_id_deterministic(self):
        parent = email_id(FP, 1)
        assert attachment_id(parent, 32837, "scan.pdf", 7582) == attachment_id(
            parent, 32837, "scan.pdf", 7582
        )

    def test_attachment_id_varies(self):
        parent = email_id(FP, 1)
        base = attachment_id(parent, 32837, "scan.pdf", 7582)
        assert attachment_id(parent, 32838, "scan.pdf", 7582) != base
        assert attachment_id(parent, 32837, "scan2.pdf", 7582) != base
        assert attachment_id(parent, 32837, None, 7582) != base

    def test_content_hash_is_full_sha256(self):
        digest = attachment_content_hash(b"payload")
        assert len(digest) == 64
        int(digest, 16)


class TestBodyNormalization:
    def test_plain_preferred_over_html(self):
        with_plain = normalized_body_hash("text", "<p>html</p>")
        assert with_plain == normalized_body_hash("text", None)

    def test_html_stripped_not_regexed(self):
        assert normalized_body_hash(None, "<p>Hello <b>world</b></p>") == normalized_body_hash(
            "hello world", None
        )

    def test_script_and_style_excluded(self):
        html = "<html><head><style>p{}</style></head><body><script>x()</script>Hi</body></html>"
        assert html_to_text(html).strip() == "Hi"

    def test_whitespace_case_unicode_folding(self):
        assert normalize_text("  Héllo\n\tWORLD  ") == normalize_text("héllo world")

    def test_empty_bodies(self):
        assert normalized_body_hash(None, None) == normalized_body_hash("", None)


class TestFingerprint:
    def test_fingerprint_format_and_stability(self, tmp_path):
        pst = tmp_path / "a.pst"
        pst.write_bytes(b"\x21BDN" + b"\x00" * 100)
        first = source_pst_fingerprint(pst)
        digest, _, size = first.partition(":")
        assert len(digest) == 64 and size == "104"
        assert source_pst_fingerprint(pst) == first

    def test_fingerprint_reads_only_first_mb(self, tmp_path):
        base = b"x" * (1024 * 1024)
        a, b = tmp_path / "a.pst", tmp_path / "b.pst"
        a.write_bytes(base + b"tail-one")
        b.write_bytes(base + b"tail-two")
        # same first MB and same size -> same fingerprint (documented limitation)
        assert source_pst_fingerprint(a) == source_pst_fingerprint(b)
        c = tmp_path / "c.pst"
        c.write_bytes(base + b"tail-longer")
        assert source_pst_fingerprint(c) != source_pst_fingerprint(a)


@pytest.mark.parametrize("bad_html", ["<p><unclosed", "<<<>>>", "&#xZZ;<b"])
def test_hostile_html_never_raises(bad_html):
    html_to_text(bad_html)
