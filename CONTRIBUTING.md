# Contributing to PSTforge

Thanks for your interest! PSTforge is alpha software; contributions are welcome.

## Development setup

```bash
git clone https://github.com/pstforge/pstforge
cd pstforge
python -m venv .venv && . .venv/bin/activate   # or .venv\Scripts\activate on Windows
pip install -e .[dev,ocr,office]
pytest -m "not integration"                     # unit tests need no libpff
```

Integration tests require a working `libpff-python` (Docker recommended):

```bash
docker build -t pstforge .
docker run --rm -v "$PWD:/src" -w /src pstforge pytest tests
```

## Ground rules

- **Never** add `pypff` to dependencies — the PyPI package by that name is
  unrelated. The real binding is `libpff-python`, treated as a system dependency.
- Every email/attachment failure must be skipped-and-logged, never fatal.
- Log statements must never contain bodies, subjects, addresses, or keys —
  reference `email_id`/`attachment_id` only. Tests enforce this.
- New attachment handling must route by magic bytes and respect the archive
  safety limits in `security.py`.
- Public JSON output changes require updating `pstforge/schemas/` and the
  schema-validation tests together.

## Checks that must pass

```bash
ruff check .
mypy pstforge
pytest --cov=pstforge -m "not integration"   # coverage floor 80%
```

## Commit / PR conventions

- One logical change per PR; include tests.
- Update `CHANGELOG.md` under `[Unreleased]`.
- PRs run the full CI matrix (Linux/Windows/macOS × Python 3.10–3.12).

## Fixture policy

Committed PSTs under `tests/fixtures/` are small, fully synthetic, and their
provenance is documented in `tests/fixtures/README.md`. Never commit a PST
derived from real mail.
