"""Command-line interface.

Exit codes: 0 success · 1 partial · 2 config error · 3 invalid/corrupt/locked
PST · 4 checkpoint present without --resume (or incompatible resume) ·
130 interrupted (report still written).
"""
from __future__ import annotations

import logging
import sys
from pathlib import Path

import click
import structlog

import pstforge
from pstforge.config import ConfigError, PSTForgeConfig, load_config
from pstforge.security import find_leftover_temp_roots, install_redaction_filter

EXIT_SUCCESS = 0
EXIT_PARTIAL = 1
EXIT_CONFIG = 2
EXIT_BAD_PST = 3
EXIT_CHECKPOINT = 4
EXIT_INTERRUPTED = 130


def _setup_logging(config: PSTForgeConfig) -> None:
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    if config.logging.log_file is not None:
        handlers.append(logging.FileHandler(config.logging.log_file, encoding="utf-8"))
    logging.basicConfig(
        level=getattr(logging, config.logging.level),
        format="%(message)s",
        handlers=handlers,
        force=True,
    )
    install_redaction_filter([config.ocr.api_key] if config.ocr.api_key else [])
    structlog.configure(
        processors=[
            structlog.processors.TimeStamper(fmt="iso"),
            structlog.processors.add_log_level,
            structlog.processors.JSONRenderer()
            if config.logging.structured
            else structlog.dev.ConsoleRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(
            getattr(logging, config.logging.level)
        ),
        logger_factory=structlog.stdlib.LoggerFactory(),
        cache_logger_on_first_use=True,
    )


@click.group()
@click.version_option(version=pstforge.__version__, prog_name="pstforge")
def main() -> None:
    """PSTforge — parse .pst archives to structured JSON."""


@main.command()
@click.option("--config", "config_path", type=click.Path(path_type=Path), required=True,
              help="Path to config.yaml")
@click.option("--resume", is_flag=True, help="Resume from an existing checkpoint")
@click.option("--force", is_flag=True,
              help="With --resume: proceed even if the config changed")
@click.option("--dry-run", is_flag=True,
              help="Pass 1 + cost estimate only; no OCR, no output writes")
@click.option("--accumulate", is_flag=True,
              help="Allow cross-run state (re-opens canonical selection for "
                   "content seen in earlier runs — see docs)")
@click.option("--clean-temp", is_flag=True, help="Purge leftover temp roots first")
@click.option("--input", "input_override", type=click.Path(path_type=Path),
              default=None, help="Override input.path from the config")
@click.option("--workers", type=int, default=None,
              help="Override pipeline.parser_workers")
def run(
    config_path: Path,
    resume: bool,
    force: bool,
    dry_run: bool,
    accumulate: bool,
    clean_temp: bool,
    input_override: Path | None,
    workers: int | None,
) -> None:
    """Run the two-pass pipeline (CLI flags > config.yaml > defaults)."""
    from pstforge.parser import PSTBindingError, PSTValidationError
    from pstforge.pipeline import CheckpointRequired, run_pipeline

    overrides: dict = {}
    if input_override is not None:
        overrides.setdefault("input", {})["path"] = str(input_override)
    if workers is not None:
        overrides.setdefault("pipeline", {})["parser_workers"] = workers

    try:
        config = load_config(config_path, overrides)
    except ConfigError as exc:
        click.echo(f"error: {exc}", err=True)
        sys.exit(EXIT_CONFIG)

    _setup_logging(config)

    if clean_temp:
        from pstforge.security import clean_leftover_temp_roots

        removed = clean_leftover_temp_roots()
        click.echo(f"removed {removed} leftover temp root(s)")
    else:
        leftovers = find_leftover_temp_roots()
        if leftovers:
            click.echo(
                f"warning: {len(leftovers)} leftover temp root(s) from previous "
                "runs exist; use --clean-temp to purge",
                err=True,
            )

    try:
        result = run_pipeline(
            config, resume=resume, force=force, accumulate=accumulate, dry_run=dry_run
        )
    except CheckpointRequired as exc:
        click.echo(str(exc), err=True)
        sys.exit(EXIT_CHECKPOINT)
    except PSTBindingError as exc:
        click.echo(f"error: {exc}", err=True)
        sys.exit(EXIT_CONFIG)
    except PSTValidationError as exc:
        click.echo(f"error: {exc}", err=True)
        sys.exit(EXIT_BAD_PST)

    click.echo(
        f"{result.status}: {result.emails_processed} email(s) written, "
        f"{result.duplicates_skipped} duplicate(s); report: {result.report_path}"
    )
    sys.exit(result.exit_code)


@main.command()
@click.option("--input", "input_path", type=click.Path(path_type=Path), required=True,
              help="A .pst file to validate")
def validate(input_path: Path) -> None:
    """Validate a PST and smoke-test the libpff binding (exit 3 on failure)."""
    from pstforge.parser import PSTBindingError, PSTValidationError, validate_pst

    try:
        info = validate_pst(input_path)
    except PSTBindingError as exc:
        click.echo(f"error: {exc}", err=True)
        sys.exit(EXIT_CONFIG)
    except PSTValidationError as exc:
        click.echo(f"error: {exc}", err=True)
        sys.exit(EXIT_BAD_PST)
    for key, value in info.items():
        click.echo(f"{key}: {value}")
    sys.exit(EXIT_SUCCESS)


@main.command()
@click.option("--db", "db_path", type=click.Path(path_type=Path), required=True,
              help="Path to the state database")
def stats(db_path: Path) -> None:
    """Print checkpoint/state statistics."""
    from pstforge.checkpoint import checkpoint_summary
    from pstforge.dedup import StateDB

    summary = checkpoint_summary(db_path)
    if not summary.exists:
        click.echo(f"no state database at {db_path}")
        sys.exit(EXIT_SUCCESS)
    click.echo(summary.describe())
    with StateDB(db_path) as state:
        click.echo(f"ocr cache entries: {state.ocr_cache_size()}")
        click.echo(f"config hash: {summary.config_hash}")
    sys.exit(EXIT_SUCCESS)


if __name__ == "__main__":
    main()
