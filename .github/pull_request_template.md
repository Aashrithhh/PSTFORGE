## What

<!-- What does this PR change and why? -->

## Checklist

- [ ] Tests added/updated (unit tests must not require libpff)
- [ ] `ruff check .`, `mypy pstforge`, `pytest -m "not integration"` pass locally
- [ ] No log statement can emit bodies, subjects, addresses, or API keys
- [ ] JSON output changes are mirrored in `pstforge/schemas/` + schema tests
- [ ] `CHANGELOG.md` updated under `[Unreleased]`
