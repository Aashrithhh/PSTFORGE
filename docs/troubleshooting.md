# Troubleshooting

## Exit codes

| code | meaning | typical fix |
|---|---|---|
| 0 | success | — |
| 1 | completed, but some items errored | check `pipeline_report.json → errors` |
| 2 | configuration error | message names the exact key / missing env var |
| 3 | input validation failure | a PST is unreadable — see below |
| 4 | checkpoint conflict | `--resume`, `--accumulate`, or `--force` as directed |
| 130 | interrupted (Ctrl-C) | rerun with `--resume` |

## Installing libpff-python

PSTforge needs `libpff-python` (the Python binding of
[libpff](https://github.com/libyal/libpff)). It compiles C at install time —
there are **no prebuilt wheels** for Linux or Windows.

### The `pypff` trap

```
PSTBindingError: the installed 'pypff' module does not look like libpff-python
```

You (or a transitive requirement) installed **`pypff` from PyPI — an
unrelated PANOSETI astronomy package** that happens to squat the import name.
`pip uninstall pypff`, then install `libpff-python`. This is also why
PSTforge deliberately does not declare a pip dependency on the binding.

### Docker (recommended; required in practice on Windows)

```bash
docker build -t pstforge .
```

The image pins the libpff-python 20231205 sdist by SHA-256, applies
[`docker/pypff-recipients.patch`](../docker/pypff-recipients.patch), builds,
and asserts the patched `recipients` attribute exists.

### Linux native

```bash
apt-get install build-essential python3-dev   # or dnf groupinstall "Development Tools"
pip install libpff-python==20231205
```

Then apply the recipients patch if you need To/Cc/Bcc (stock pypff cannot
read the MAPI recipient table — see below).

### macOS native

```bash
xcode-select --install
pip install libpff-python==20231205
```

### Windows native

Building libpff on Windows requires MSVC and manual project setup; use
Docker instead. Everything except PST parsing (unit tests, config, schema
validation) works natively.

## "recipients patch" error

```
PSTBindingError: this libpff-python build lacks the recipients patch
```

Your pypff was built without `docker/pypff-recipients.patch`. Without it,
recipient extraction silently degrades — PSTforge refuses to guess and
requires the patch. Rebuild via the Dockerfile, or apply the patch to the
libpff-python source tree (`git apply pypff-recipients.patch` inside the
extracted sdist) and `pip install --no-build-isolation .`.

## Exit 3: PST validation failures

`pstforge validate --input <file.pst>` tells you whether libpff can open the
file and how many messages it sees. Common causes:

- **Truncated transfer** — re-export/re-copy the PST; compare sizes.
- **Password-protected or ANSI-era PST** — not supported in v1.
- **In use by Outlook** — close Outlook; PSTs are locked while mounted.

Note: a PST that *opens* but has corrupt items inside does **not** exit 3.
Per-field corruption tolerance records those as `field_errors` on the
affected emails and the run completes with exit 0 or 1.

## Exit 4: checkpoint conflicts

The state DB is single-run by design. The error text always says which flag
you need:

- Existing state, no flag → rerun with `--resume`.
- Resume with **new PSTs** present → add `--accumulate`.
- Resume with **changed config** → add `--force` (or restore the old
  config). Note: API-key rotation is *not* a config change — secrets are
  excluded from the config hash.
- To start over: delete the state DB (and the output directory).

## OCR issues

- `skipped: ocr_disabled` — `ocr.provider` is `none` (the default).
- `skipped: too_small_for_ocr` — below `min_ocr_image_px`/`min_ocr_image_kb`.
- `skipped: ocr_budget_exhausted` — a `limits.*` guard tripped; raise the
  limit or accept the skip. The report's `ocr` section shows which guard.
- `failed` with HTTP 401/403 — bad `MISTRAL_API_KEY`; fix `.env`. Retryable
  errors (429/5xx/timeouts) are retried with backoff automatically; OCR
  failures never crash the run.
- Cached results (`ocr_cache` in the state DB, keyed by attachment content
  hash) are reused even when the provider is unreachable.

## Corporate proxy / offline Docker builds

TLS-intercepting proxies commonly break `pip` **inside** `docker build` even
when host pip works. Workaround used by this repo's own CI-less development:
download sdists/wheels on the host (`pip download`), `COPY` them into the
image, and install with `pip install --no-index --find-links`.

## Where to look first

1. `pipeline_report.json` — always written, even on crash/interrupt; has
   per-category skip counts, error types, and the exit code.
2. The structured log file (`logging.log_file`) — JSON lines, redacted.
3. `pstforge stats --db pstforge_state.db` — occurrence/canonical/completed
   counts from the state DB.
