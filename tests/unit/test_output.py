"""Atomic writes, sharding, manifest, report; schema validation of outputs."""
import json

import pytest

from pstforge.output import (
    ManifestWriter,
    ReportBuilder,
    atomic_write_json,
    email_json_path,
    load_schema,
    validate_email_payload,
    validate_report_payload,
)


class TestAtomicWrite:
    def test_writes_valid_json(self, tmp_path):
        path = tmp_path / "x.json"
        atomic_write_json(path, {"a": 1, "unicode": "héllo"})
        assert json.loads(path.read_text("utf-8")) == {"a": 1, "unicode": "héllo"}

    def test_no_tmp_residue(self, tmp_path):
        path = tmp_path / "x.json"
        atomic_write_json(path, {"a": 1})
        assert list(tmp_path.iterdir()) == [path]

    def test_creates_parent_dirs(self, tmp_path):
        path = tmp_path / "ab" / "cd" / "x.json"
        atomic_write_json(path, {})
        assert path.exists()

    def test_overwrites_atomically(self, tmp_path):
        path = tmp_path / "x.json"
        atomic_write_json(path, {"version": 1})
        atomic_write_json(path, {"version": 2})
        assert json.loads(path.read_text())["version"] == 2


def test_shard_path():
    email_id = "ab12cd34-0000-5000-8000-000000000000"
    from pathlib import Path

    sharded = email_json_path(Path("out"), email_id, shard_by_prefix=True)
    assert sharded == Path("out") / "ab" / f"{email_id}.json"
    flat = email_json_path(Path("out"), email_id, shard_by_prefix=False)
    assert flat == Path("out") / f"{email_id}.json"


class TestManifest:
    def test_roundtrip(self, tmp_path):
        writer = ManifestWriter(tmp_path / "manifest.jsonl")
        writer.append(email_id="e1", content_id="c1", subject="s",
                      folder_path="/Inbox", is_duplicate=False, source_pst="a.pst")
        writer.append(email_id="e2", content_id="c1", subject="s",
                      folder_path="/Inbox", is_duplicate=True, source_pst="b.pst")
        writer.close()
        lines = [json.loads(line) for line in
                 (tmp_path / "manifest.jsonl").read_text().splitlines()]
        assert [line["email_id"] for line in lines] == ["e1", "e2"]
        assert lines[1]["is_duplicate"] is True

    def test_torn_last_line_tolerated(self, tmp_path):
        path = tmp_path / "manifest.jsonl"
        writer = ManifestWriter(path)
        writer.append(email_id="e1", content_id="c1", subject="s",
                      folder_path="/", is_duplicate=False, source_pst="a.pst")
        writer.close()
        with path.open("a", encoding="utf-8") as handle:
            handle.write('{"email_id": "e2", "content')  # simulated crash
        assert ManifestWriter(path).existing_email_ids() == {"e1"}


class TestReport:
    def test_report_validates_against_schema(self, tmp_path):
        report = ReportBuilder(pstforge_version="0.1.0", config_hash="ab" * 32)
        report.status, report.exit_code = "success", 0
        report.add_skip("ocr_disabled")
        report.add_error("boom", email_id=None, attachment_id=None)
        validate_report_payload(report.to_dict())

    def test_dry_run_projection_validates(self):
        report = ReportBuilder(pstforge_version="0.1.0", config_hash="cd" * 32,
                               mode="dry-run")
        report.status, report.exit_code = "success", 0
        report.projected = {
            "emails": 100, "attachments": 40, "ocr_eligible_attachments": 10,
            "ocr_pages_estimate": 25, "estimated_cost_usd": 0.1,
        }
        validate_report_payload(report.to_dict())

    def test_report_written_file(self, tmp_path):
        report = ReportBuilder(pstforge_version="0.1.0", config_hash="ef" * 32)
        report.write(tmp_path / "report.json")
        payload = json.loads((tmp_path / "report.json").read_text("utf-8"))
        assert payload["status"] == "interrupted"  # pessimistic default
        assert payload["exit_code"] == 130

    def test_bad_report_rejected_by_schema(self):
        import jsonschema

        with pytest.raises(jsonschema.ValidationError):
            validate_report_payload({"status": "success"})


def test_schemas_load():
    assert load_schema("email")["title"]
    assert load_schema("report")["title"]


def test_email_payload_schema_roundtrip():
    """build_email_payload output must satisfy the packaged public schema."""
    from pstforge.parser import ParsedEmail, Recipient
    from pstforge.pipeline import EmailUnit, build_email_payload

    parsed = ParsedEmail(
        intrinsic_id=2097188, folder_path="/Top/Inbox",
        folder_traversal_index=1, item_ordinal=0,
        subject="Hello", sender_name="Alice", sender_email="alice@x.com",
        recipients=[Recipient("Bob", "bob@x.com", "to"),
                    Recipient("Eve Display", None, "bcc")],
        recipients_source="mapi_table",
        message_id="<m1@x>", references=["<r@x>"],
        sent_timestamp="2024-03-01T10:00:00Z",
        received_timestamp="2024-03-01T10:00:05Z",
        timestamp_tz_assumed=True,
        plain_text_body="body", html_body="<p>body</p>",
        read=True, importance="high",
        internet_headers={"Message-ID": "<m1@x>", "Received": ["a", "b"]},
    )
    unit = EmailUnit(
        parsed=parsed,
        email_id="11111111-2222-5333-8444-555555555555",
        content_id="66666666-7777-5888-9999-aaaaaaaaaaaa",
        parent_email_id=None,
        source_pst="case001.pst",
        is_canonical=True,
    )
    attachment_entry = {
        "attachment_id": "bbbbbbbb-cccc-5ddd-8eee-ffffffffffff",
        "parent_attachment_id": None,
        "archive_path": None,
        "filename": "scan.pdf",
        "detected_type": "application/pdf",
        "type": "scanned_pdf",
        "size_bytes": 1000,
        "content_hash": "ab" * 32,
        "has_macros": False,
        "extracted_text": "text",
        "extraction_method": "ocr",
        "ocr_cache_hit": False,
        "confidence": 0.9,
        "confidence_granularity": "word",
        "status": "success",
        "reason": None,
    }
    payload = build_email_payload(unit, [attachment_entry],
                                  is_duplicate=False, duplicate_of=None)
    validate_email_payload(payload)

    duplicate = build_email_payload(
        unit, [attachment_entry], is_duplicate=True,
        duplicate_of="11111111-2222-5333-8444-555555555555",
    )
    validate_email_payload(duplicate)
