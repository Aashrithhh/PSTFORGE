# Privacy & data handling

PST archives are among the most sensitive artifacts an organization owns.
This page states exactly what PSTforge does with their contents.

## What leaves your machine

**Nothing — unless you enable cloud OCR.**

- `ocr.provider: none` (the default): fully offline. No network calls of any
  kind. OCR-eligible attachments are marked `status: skipped, reason:
  ocr_disabled` in the output.
- `ocr.provider: mistral`: **attachment bytes (images and scanned PDFs) are
  uploaded to Mistral's cloud API.** The `pstforge run` console output
  repeats this notice at startup whenever a cloud provider is active. Before
  enabling, confirm this is compatible with your data-handling obligations
  (contracts, DPAs, legal hold, export control) and Mistral's data retention
  terms.

Email bodies, headers, and metadata are **never** sent anywhere under any
configuration — only attachment content goes to OCR, and only when routed as
an image or a PDF without a text layer.

## Log redaction (enforced in code)

A redaction filter is attached to every log handler
([`pstforge/security.py`](../pstforge/security.py)). It:

- replaces the configured API key with `***REDACTED***` wherever it appears;
- masks email addresses (`j***@e***.com` style) in every log message;
- truncates any log message beyond 512 characters — long strings are the
  usual path for content to leak into logs.

By policy, PSTforge never logs message bodies, subjects, attachment content,
or API keys. Log fields identify items by ID (`email_id`, hashes, filenames)
rather than content. If you find a violation, report it as a security bug
(see `SECURITY.md`).

## What is stored locally

- **Output JSON** contains full message content (bodies, headers, recipients,
  attachment text) — that is its purpose. Treat the output directory with the
  same sensitivity as the source PSTs.
- **State DB** (`pstforge_state.db`) contains identifiers, hashes, ordering
  tuples, filenames, and cached OCR *results* (extracted text). It does not
  contain raw attachment bytes or the API key (the config hash is computed
  with secrets nulled).
- **Report** (`pipeline_report.json`) contains counts, skip reasons, error
  types and stack traces — not message content. Error messages are truncated
  and pass through the same redaction rules as logs.
- **Temp files**: attachment bytes are staged under a per-run
  `pstforge-tmp-*` directory created with mode `0o700`, deleted per email
  after processing and at exit (including on SIGINT/SIGTERM). Leftover roots
  from a hard kill are detected and removed at the next run's start.

## Recipient data

SMTP addresses are extracted only from MAPI properties that actually contain
them; PSTforge never fabricates an address from a display name. Each email
records `recipients_source` (`mapi_table | transport_headers |
display_fields | unavailable`) so downstream consumers know the provenance —
and that **Bcc is only trustworthy when the source is `mapi_table`**.

## Recommendations

- Keep `provider: none` unless OCR is genuinely required.
- Put `MISTRAL_API_KEY` in `.env` or the environment — never in the YAML.
- Encrypt the output directory and state DB at rest; they are as sensitive
  as the input.
- Use `--dry-run` first: it reports how many attachments *would* be uploaded
  and the projected cost before a single byte leaves the machine.
