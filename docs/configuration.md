# Configuration

Configuration is a single YAML file (see
[`config.example.yaml`](../config.example.yaml)), validated strictly by
pydantic — unknown keys and wrong types fail fast with a precise error path.

```bash
cp config.example.yaml config.yaml
pstforge run --config config.yaml
```

## Environment expansion and secrets

`${VAR}` placeholders anywhere in the YAML expand from the process
environment; a `.env` file in the working directory is loaded first
(python-dotenv). If a referenced variable is unset, loading fails and the
error names every missing variable.

```yaml
ocr:
  api_key: ${MISTRAL_API_KEY}
```

**Never put the API key literally in the YAML.** It would end up in shell
history, backups, and diffs. Keep it in `.env` (gitignored) or the
environment.

## The config hash and checkpoint compatibility

A canonical hash of the loaded config is stored in the state DB at run start.
On `--resume`, the current config must hash to the same value, otherwise the
run stops with exit 4 and tells you to pass `--force` (accepting that
already-completed emails were produced under the old config).

Secret fields (`ocr.api_key`) are nulled **before** hashing — rotating an
API key never invalidates a checkpoint and the key never appears in state or
reports.

## Section reference

### `ocr`
| key | default | notes |
|---|---|---|
| `provider` | `none` | `none` = fully offline. `mistral` = **cloud** OCR — read [privacy.md](privacy.md) first |
| `model` | `mistral-ocr-4-0` | or `mistral-ocr-latest` |
| `api_key` | `${MISTRAL_API_KEY}` | required only when `provider: mistral` |
| `max_retries` / `retry_base_delay` | 3 / 2 | exponential backoff with jitter; `Retry-After` honored |
| `concurrent_requests` | 5 | async semaphore in Pass 2 |
| `timeout_seconds` | 60 | per request |
| `min_ocr_image_px` / `min_ocr_image_kb` | 200 / 10 | below either → `skipped: too_small_for_ocr` |

### `input`
`path` is one `.pst` file or a directory (non-recursive glob of `*.pst`).
`validate_before_processing: true` header-checks every PST up front; any
unreadable file aborts the run with exit 3 before anything is written.

### `pipeline`
- `max_attachment_size_mb` — larger attachments are recorded but content
  processing is skipped (`attachment_too_large`).
- `recursion_depth` — nested email depth limit (`.msg` in `.msg` in …).
- `parser_workers` — Pass-1 processes; parallelism is per-PST, so more
  workers than PSTs does nothing.
- `queue_maxsize` — Pass-2 bounded queue (backpressure between the producer
  thread and the async consumer).
- `supported_formats` — anything else is `skipped: unsupported_format`.
  Legacy `.doc`/`.xls`/`.ppt` are intentionally not processed in v1.

### `archive_safety`
Zip extraction stops at whichever trips first: member count
(`max_archive_file_count`), per-member compression ratio
(`max_compression_ratio`), or total expanded bytes
(`max_archive_expanded_mb`) counted from **actual** written bytes, not
declared sizes. Password-protected archives are skipped when
`skip_on_password_protected: true`.

### `limits` (OCR cost guards)
`max_ocr_requests_per_run`, `max_ocr_pages_per_run` (0 = unlimited) and
`max_estimated_cost_usd` (on by default). When a limit trips, remaining OCR
work is skipped (`ocr_budget_exhausted`) — the run continues and the report
says exactly what was skipped and why. `price_per_1000_pages_usd` feeds both
the running cost estimate and `--dry-run` projections.

### `deduplication`
`db_path` locates the SQLite state DB. `enabled: false` still writes every
occurrence but skips canonical/duplicate marking.

### `output`
Sharded layout `output/ab/{email_id}.json` (first two hex chars) keeps
directories small at 100k+ scale. `manifest.jsonl` gets one line per
occurrence, fsynced periodically. The report is **always** written.

### `logging`
Structured JSON logs (structlog) to `log_file`, human console output.
A redaction filter runs on every record — see [privacy.md](privacy.md).
`progress_interval_seconds` controls the periodic `processed/total + ETA`
line in Pass 2.

## CLI flags

```
pstforge run --config config.yaml [--dry-run] [--resume] [--accumulate] [--force]
pstforge validate --input <file.pst>
pstforge stats --db <state.db>
```

| flag | meaning |
|---|---|
| `--dry-run` | Pass 1 + projection only (emails, attachments, OCR pages, estimated cost). No email JSON, no OCR calls. |
| `--resume` | continue an interrupted run against an existing state DB |
| `--accumulate` | allow **new** PSTs to join an existing state DB |
| `--force` | accept a config change on resume |

Exit codes: `0` success · `1` completed with per-item errors · `2` config
error · `3` input validation failure · `4` checkpoint conflict ·
`130` interrupted (Ctrl-C; state is resumable).
