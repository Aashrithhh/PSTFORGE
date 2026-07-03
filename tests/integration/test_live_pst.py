"""Live-PST integration tests.

Require a working libpff-python (Docker image) — skipped otherwise. Tests
needing a *healthy* PST additionally require ``PSTFORGE_TEST_PST_DIR`` to point
at a directory of synthetic PSTs (see tests/fixtures/README.md) and are
skipped when unset.
"""
import json
import os
import shutil
from pathlib import Path

import pytest

pypff = pytest.importorskip("pypff", reason="libpff-python not installed")
pytestmark = pytest.mark.integration

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
PST_DIR = os.environ.get("PSTFORGE_TEST_PST_DIR")

needs_healthy_pst = pytest.mark.skipif(
    not PST_DIR or not any(Path(PST_DIR).glob("*.pst")),
    reason="PSTFORGE_TEST_PST_DIR not set or contains no PSTs",
)


def make_config(tmp_path, input_path, **limit_overrides):
    from pstforge.config import PSTForgeConfig

    config = PSTForgeConfig()
    config.input.path = Path(input_path)
    config.output.directory = tmp_path / "output"
    config.deduplication.db_path = tmp_path / "state.db"
    config.logging.log_file = tmp_path / "run.log"
    config.pipeline.parser_workers = 1  # in-process pass 1: simpler debugging
    for key, value in limit_overrides.items():
        setattr(config.limits, key, value)
    return config


class TestBadPSTs:
    def test_corrupt_pst_exits_3(self, tmp_path):
        from pstforge.parser import PSTValidationError, validate_pst

        with pytest.raises(PSTValidationError):
            validate_pst(FIXTURES / "corrupt.pst")

    def test_truncated_pst_exits_3(self, tmp_path):
        from pstforge.parser import PSTValidationError, validate_pst

        with pytest.raises(PSTValidationError):
            validate_pst(FIXTURES / "truncated.pst")

    def test_pipeline_rejects_corrupt_input(self, tmp_path):
        from pstforge.parser import PSTValidationError
        from pstforge.pipeline import run_pipeline

        work = tmp_path / "in"
        work.mkdir()
        shutil.copy(FIXTURES / "corrupt.pst", work / "corrupt.pst")
        config = make_config(tmp_path, work)
        with pytest.raises(PSTValidationError):
            run_pipeline(config)
        # report is still produced (report-in-finally)
        report = json.loads(
            (config.output.directory / "pipeline_report.json").read_text("utf-8")
        )
        assert report["exit_code"] == 3


@needs_healthy_pst
class TestFullRun:
    def test_validate_reports_message_count(self):
        from pstforge.parser import validate_pst

        pst = next(Path(PST_DIR).glob("*.pst"))
        info = validate_pst(pst)
        assert info["messages"] > 0

    def test_dry_run_projects_without_writing_emails(self, tmp_path):
        from pstforge.pipeline import run_pipeline

        config = make_config(tmp_path, PST_DIR)
        result = run_pipeline(config, dry_run=True)
        assert result.exit_code == 0
        report = json.loads(
            (config.output.directory / "pipeline_report.json").read_text("utf-8")
        )
        assert report["mode"] == "dry-run"
        assert report["projected"]["emails"] > 0
        assert report["projected"]["estimated_cost_usd"] >= 0
        # no email JSONs were written
        written = [p for p in config.output.directory.rglob("*.json")
                   if p.name != "pipeline_report.json"]
        assert written == []

    def test_full_offline_run_validates_all_schemas(self, tmp_path):
        from pstforge.output import validate_email_payload, validate_report_payload
        from pstforge.pipeline import run_pipeline

        config = make_config(tmp_path, PST_DIR)
        result = run_pipeline(config)
        assert result.exit_code in (0, 1)  # demo PSTs contain corrupt items
        assert result.emails_processed > 0

        report_payload = json.loads(
            (config.output.directory / "pipeline_report.json").read_text("utf-8")
        )
        validate_report_payload(report_payload)

        email_files = [p for p in config.output.directory.rglob("*.json")
                       if p.name != "pipeline_report.json"]
        assert len(email_files) == result.emails_processed
        canonical_count = 0
        for email_file in email_files:
            payload = json.loads(email_file.read_text("utf-8"))
            validate_email_payload(payload)
            if not payload["is_duplicate"]:
                canonical_count += 1
            else:
                assert payload["duplicate_of"] is not None
        assert canonical_count > 0

        # manifest agrees with what's on disk
        manifest_lines = (
            (config.output.directory / "manifest.jsonl").read_text().splitlines()
        )
        assert len(manifest_lines) == result.emails_processed

    def test_checkpoint_gate_then_resume_is_idempotent(self, tmp_path):
        from pstforge.pipeline import CheckpointRequired, run_pipeline

        config = make_config(tmp_path, PST_DIR)
        first = run_pipeline(config)
        assert first.emails_processed > 0

        # same state DB, no --resume -> exit-4 gate
        with pytest.raises(CheckpointRequired):
            run_pipeline(config)

        # --resume with identical config: nothing to redo
        resumed = run_pipeline(config, resume=True)
        assert resumed.emails_processed == 0
        assert resumed.exit_code in (0, 1)

    def test_resume_with_changed_config_requires_force(self, tmp_path):
        from pstforge.pipeline import CheckpointRequired, run_pipeline

        config = make_config(tmp_path, PST_DIR)
        run_pipeline(config)
        changed = make_config(tmp_path, PST_DIR)
        changed.pipeline.recursion_depth = 3  # non-secret config change
        with pytest.raises(CheckpointRequired, match="--force"):
            run_pipeline(changed, resume=True)
        result = run_pipeline(changed, resume=True, force=True)
        assert result.exit_code in (0, 1)

    def test_dedup_across_copied_pst(self, tmp_path):
        """The same PST twice under different names: every email in the copy
        is a duplicate of the original's canonical occurrence."""
        from pstforge.pipeline import run_pipeline

        source = next(Path(PST_DIR).glob("*.pst"))
        work = tmp_path / "in"
        work.mkdir()
        shutil.copy(source, work / "aaa.pst")
        shutil.copy(source, work / "bbb.pst")
        config = make_config(tmp_path, work)
        result = run_pipeline(config)
        assert result.emails_processed > 0
        # identical byte-for-byte PSTs share a fingerprint -> identical
        # email_ids -> occurrences collapse; every content resolves to exactly
        # one canonical. (Distinct-fingerprint duplication is covered by the
        # unit dedup tests.)
        email_files = [p for p in config.output.directory.rglob("*.json")
                       if p.name != "pipeline_report.json"]
        payloads = [json.loads(p.read_text("utf-8")) for p in email_files]
        canonicals = [p for p in payloads if not p["is_duplicate"]]
        assert len({p["content_id"] for p in canonicals}) == len(canonicals)
