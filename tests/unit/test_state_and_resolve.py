"""StateDB roundtrips, checkpoint gating, and deterministic canonical resolution."""
import random

import pytest

from pstforge.checkpoint import (
    PASS_INDEX,
    checkpoint_summary,
    record_run_start,
    verify_resume,
)
from pstforge.dedup import OccurrenceRow, StateDB
from pstforge.resolve import resolve_canonicals


def occurrence(email_id, content_id, fingerprint="fp-a", folder=0, ordinal=0, parent=None):
    return OccurrenceRow(
        email_id=email_id,
        content_id=content_id,
        pst_fingerprint=fingerprint,
        folder_traversal_index=folder,
        item_ordinal=ordinal,
        intrinsic_id=f"i-{email_id}",
        parent_email_id=parent,
        source_filename=f"{fingerprint}.pst",
    )


@pytest.fixture
def state(tmp_path):
    with StateDB(tmp_path / "state.db") as db:
        yield db


class TestStateDB:
    def test_occurrence_roundtrip(self, state):
        rows = [occurrence("e1", "c1"), occurrence("e2", "c1", ordinal=1)]
        state.record_occurrences(rows)
        assert state.occurrence_count() == 2
        assert sorted(o.email_id for o in state.iter_occurrences()) == ["e1", "e2"]

    def test_occurrence_replacement_is_idempotent(self, state):
        state.record_occurrences([occurrence("e1", "c1")])
        state.record_occurrences([occurrence("e1", "c1")])
        assert state.occurrence_count() == 1

    def test_clear_for_pst(self, state):
        state.record_occurrences(
            [occurrence("e1", "c1", "fp-a"), occurrence("e2", "c2", "fp-b")]
        )
        state.clear_occurrences_for_pst("fp-a")
        assert [o.email_id for o in state.iter_occurrences()] == ["e2"]

    def test_completion_tracking(self, state):
        assert not state.is_completed("e1")
        state.mark_completed("e1", "c1")
        assert state.is_completed("e1")
        assert state.completed_ids() == {"e1"}

    def test_ocr_cache_roundtrip(self, state):
        digest = "ab" * 32
        assert state.ocr_cache_get(digest) is None
        state.ocr_cache_put(digest, "extracted text", 0.87, "word", 3)
        entry = state.ocr_cache_get(digest)
        assert entry.extracted_text == "extracted text"
        assert entry.confidence == pytest.approx(0.87)
        assert entry.confidence_granularity == "word"
        assert entry.pages == 3

    def test_progress_upsert(self, state):
        state.update_pst_progress("fp-a", PASS_INDEX, "a.pst", "in_progress")
        state.update_pst_progress("fp-a", PASS_INDEX, "a.pst", "done", 42)
        progress = state.pst_progress(PASS_INDEX)
        assert progress["fp-a"]["status"] == "done"
        assert progress["fp-a"]["messages_indexed"] == 42


class TestResolve:
    def test_lowest_tuple_wins(self, state):
        state.record_occurrences(
            [
                occurrence("e-late", "c1", "fp-b", folder=0, ordinal=0),
                occurrence("e-early", "c1", "fp-a", folder=5, ordinal=9),
                occurrence("e-mid", "c1", "fp-b", folder=0, ordinal=1),
            ]
        )
        mapping = resolve_canonicals(state)
        # fp-a sorts before fp-b regardless of folder/ordinal
        assert mapping == {"c1": "e-early"}
        assert state.get_canonical("c1") == "e-early"

    def test_shuffled_input_is_deterministic(self, tmp_path):
        rows = [
            occurrence(f"e{i}", f"c{i % 7}", f"fp-{i % 3}", folder=i % 5, ordinal=i)
            for i in range(50)
        ]
        results = []
        for seed in (1, 2, 3):
            shuffled = rows[:]
            random.Random(seed).shuffle(shuffled)
            with StateDB(tmp_path / f"state{seed}.db") as db:
                db.record_occurrences(shuffled)
                results.append(resolve_canonicals(db))
        assert results[0] == results[1] == results[2]

    def test_exact_tie_broken_by_email_id(self, state):
        state.record_occurrences(
            [
                occurrence("e-zzz", "c1", "fp-a", folder=1, ordinal=1),
                occurrence("e-aaa", "c1", "fp-a", folder=1, ordinal=1),
            ]
        )
        assert resolve_canonicals(state) == {"c1": "e-aaa"}

    def test_unique_contents_are_their_own_canonical(self, state):
        state.record_occurrences([occurrence("e1", "c1"), occurrence("e2", "c2")])
        mapping = resolve_canonicals(state)
        assert mapping == {"c1": "e1", "c2": "e2"}


class TestCheckpointGate:
    def test_no_db_no_checkpoint(self, tmp_path):
        assert checkpoint_summary(tmp_path / "missing.db").exists is False

    def test_summary_describes_state(self, tmp_path):
        db_path = tmp_path / "state.db"
        with StateDB(db_path) as db:
            record_run_start(db, "hash-1", {"fp-a"}, "run", "2026-07-02T00:00:00Z")
            db.record_occurrences([occurrence("e1", "c1")])
            db.update_pst_progress("fp-a", PASS_INDEX, "a.pst", "in_progress", 1)
        summary = checkpoint_summary(db_path)
        assert summary.exists
        assert summary.config_hash == "hash-1"
        assert summary.occurrences == 1
        assert "a.pst" in summary.describe()

    def test_resume_same_config_compatible(self, state):
        record_run_start(state, "hash-1", {"fp-a"}, "run", "t")
        check = verify_resume(state, "hash-1", {"fp-a"}, accumulate=False)
        assert check.compatible
        assert not check.config_changed

    def test_resume_config_changed_requires_force(self, state):
        record_run_start(state, "hash-1", {"fp-a"}, "run", "t")
        check = verify_resume(state, "hash-CHANGED", {"fp-a"}, accumulate=False)
        assert not check.compatible
        assert check.config_changed
        assert any("--force" in problem for problem in check.problems)

    def test_resume_added_pst_rejected_without_accumulate(self, state):
        record_run_start(state, "h", {"fp-a"}, "run", "t")
        check = verify_resume(state, "h", {"fp-a", "fp-new"}, accumulate=False)
        assert not check.compatible
        assert any("--accumulate" in problem for problem in check.problems)

    def test_resume_added_pst_allowed_with_accumulate(self, state):
        record_run_start(state, "h", {"fp-a"}, "run", "t")
        check = verify_resume(state, "h", {"fp-a", "fp-new"}, accumulate=True)
        assert check.compatible

    def test_resume_missing_pst_rejected(self, state):
        record_run_start(state, "h", {"fp-a", "fp-b"}, "run", "t")
        check = verify_resume(state, "h", {"fp-a"}, accumulate=False)
        assert not check.compatible
