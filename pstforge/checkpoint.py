"""Checkpoint/resume gating.

Rules (§4 of the design):
- A checkpoint is never auto-resumed: if state exists and ``--resume`` was not
  given, the CLI prints the summary and exits with code 4.
- ``--resume`` verifies the PST fingerprints and the secret-free config hash;
  a changed config additionally requires ``--force``.
- By default state is single-run; ``--accumulate`` opts into cross-run state
  with the documented caveat that late-arriving PSTs re-open canonical
  selection for affected content_ids.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from pstforge.dedup import StateDB

META_CONFIG_HASH = "config_hash"
META_INPUT_FINGERPRINTS = "input_fingerprints"
META_RUN_STARTED = "run_started_at"
META_MODE = "mode"

PASS_INDEX = "pass1"
PASS_MATERIALIZE = "pass2"


@dataclass
class CheckpointSummary:
    exists: bool
    config_hash: str | None = None
    occurrences: int = 0
    completed: int = 0
    pass1_progress: dict = field(default_factory=dict)
    pass2_progress: dict = field(default_factory=dict)

    def describe(self) -> str:
        lines = [
            f"checkpoint database: {self.occurrences} occurrence(s) indexed, "
            f"{self.completed} email(s) completed",
        ]
        for pass_tag, progress in (
            (PASS_INDEX, self.pass1_progress),
            (PASS_MATERIALIZE, self.pass2_progress),
        ):
            for info in progress.values():
                line = f"  [{pass_tag}] {info['filename']}: {info['status']}"
                if pass_tag == PASS_INDEX:
                    line += f" ({info['messages_indexed']} messages)"
                lines.append(line)
        return "\n".join(lines)


@dataclass
class ResumeCheck:
    compatible: bool
    config_changed: bool
    problems: list[str] = field(default_factory=list)


def checkpoint_summary(db_path: Path) -> CheckpointSummary:
    """Inspect existing state without mutating it."""
    if not db_path.exists():
        return CheckpointSummary(exists=False)
    with StateDB(db_path) as state:
        return CheckpointSummary(
            exists=True,
            config_hash=state.get_meta(META_CONFIG_HASH),
            occurrences=state.occurrence_count(),
            completed=state.completed_count(),
            pass1_progress=state.pst_progress(PASS_INDEX),
            pass2_progress=state.pst_progress(PASS_MATERIALIZE),
        )


def verify_resume(
    state: StateDB,
    config_hash: str,
    input_fingerprints: set[str],
    *,
    accumulate: bool,
) -> ResumeCheck:
    """Check a resume attempt against recorded state."""
    problems: list[str] = []
    stored_hash = state.get_meta(META_CONFIG_HASH)
    config_changed = stored_hash is not None and stored_hash != config_hash
    if config_changed:
        problems.append(
            "configuration changed since the checkpoint was written "
            "(secret rotation does NOT trigger this); use --resume --force "
            "to proceed with the new configuration"
        )

    stored_raw = state.get_meta(META_INPUT_FINGERPRINTS) or ""
    stored_fingerprints = set(filter(None, stored_raw.split(",")))
    if stored_fingerprints and not accumulate:
        missing = stored_fingerprints - input_fingerprints
        added = input_fingerprints - stored_fingerprints
        if missing:
            problems.append(
                f"{len(missing)} PST(s) from the checkpointed run are no longer "
                "in the input set"
            )
        if added:
            problems.append(
                f"{len(added)} new PST(s) appeared in the input set; canonical "
                "selection would change — rerun fresh or pass --accumulate"
            )
    return ResumeCheck(
        compatible=not problems,
        config_changed=config_changed,
        problems=problems,
    )


def record_run_start(
    state: StateDB,
    config_hash: str,
    input_fingerprints: set[str],
    mode: str,
    started_at_iso: str,
) -> None:
    state.set_meta(META_CONFIG_HASH, config_hash)
    state.set_meta(META_INPUT_FINGERPRINTS, ",".join(sorted(input_fingerprints)))
    state.set_meta(META_MODE, mode)
    state.set_meta(META_RUN_STARTED, started_at_iso)
