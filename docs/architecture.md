# Architecture

## Overview

PSTforge is a two-pass pipeline:

```
Pass 1 (index)      one process per PST — parse metadata, compute IDs, hash
                    attachments; coordinator writes occurrence rows to SQLite
        │
Canonical resolution   pure SQL/Python — pick one canonical occurrence per
                       content_id, deterministically
        │
Pass 2 (materialize)   sequential over PSTs (ascending fingerprint); producer
                       thread + bounded queue + async consumer — attachment
                       processing, OCR, JSON output
```

The report (`pipeline_report.json`) is written in a `finally` block — it exists
even after a crash or Ctrl-C.

## Identity model (dual IDs)

Every message occurrence gets **two** identifiers:

- **`email_id`** — *occurrence* identity: `uuid5(namespace,
  pst_fingerprint + intrinsic_item_id + parent_email_id)`. Two copies of the
  same message in two PSTs (or two folders) have different `email_id`s. The
  intrinsic item identifier comes from libpff (`message.identifier`), which is
  stable across re-opens of the same file — this was proven in the §0 spike
  before anything else was built (see `spike/CAPABILITY_REPORT.md`).
- **`content_id`** — *content* identity used only for deduplication:
  `uuid5(namespace, message_id + sender + sorted(recipients) + normalized
  subject + sent_timestamp + normalized_body_hash)`. Recipient key material
  uses the SMTP address when known, else the display name — **hash input
  only**; a display name is never emitted as an email address.
- `source_pst_fingerprint` = `sha256(first 1 MiB) + ":" + file_size` —
  cheap, stable, and collision-safe enough at PST granularity.

`compute_occurrence_ids()` in [`pstforge/index.py`](../pstforge/index.py) is
the **single code path** for identity in both passes. Pass 2 must reproduce
Pass-1 IDs bit-for-bit or resume and dedup fall apart; do not fork this logic.

## Deterministic canonical resolution

For each `content_id`, the canonical occurrence is the row minimizing
`(source_pst_fingerprint, folder_traversal_index, item_ordinal, email_id)` —
a total order independent of processing order, worker scheduling, or which
PSTs happened to finish first. Re-running the pipeline over the same inputs
always elects the same canonicals.

Pass 2 processes PSTs **sequentially in ascending fingerprint order**, and
messages within a PST in traversal order — so a canonical occurrence is
always materialized before its duplicates. Duplicates copy attachment/OCR
results *by reference to the canonical's on-disk JSON*, which also makes the
copy resume-safe. The rare intra-PST tie (duplicate encountered before its
canonical within the same slot) goes to a deferred buffer flushed at the end
of the PST.

### Nested-email caveat (v1)

Emails discovered only during Pass 2 (`.eml`/`.msg` attachments, archive
members) register **late**: the first occurrence materialized wins canonical
status for that content. For nested twins that live in *different* PSTs this
means canonical choice follows fingerprint processing order rather than the
full Pass-1 total order. Top-level messages — the overwhelming majority — are
unaffected. A future version could add a nested pre-scan to Pass 1.

## Concurrency model

- **Pass 1: multiprocessing, one PST per worker.** Windows uses the `spawn`
  start method, so the worker entry point is a module-level function taking
  primitives, and each worker opens its own libpff handle — handles never
  cross a process boundary. The coordinator is the **only** SQLite writer.
- **Pass 2: threads, not processes** (deliberate deviation from a
  process-pool reading of §4). Reasons: (a) libpff releases the GIL during
  I/O-heavy reads, (b) live pypff handles are not picklable, so a process
  pool would force re-opening the PST per item, (c) the dominant Pass-2 cost
  is OCR network latency, which the async consumer already parallelizes. The
  §4 backpressure design is kept intact: a producer thread streams
  attachments to disk and feeds a bounded `queue.Queue(maxsize)`; an asyncio
  consumer drains it with an OCR-concurrency semaphore.

## State database (SQLite, WAL)

Single writer (the coordinator); tables:

| table | purpose |
|---|---|
| `run_meta` | config hash, run id, schema version, pass markers |
| `pst_progress` | per-(fingerprint, pass) status — enables PST-granular resume |
| `occurrences` | Pass-1 rows: email_id, content_id, ordering tuple |
| `content_seen` | content_id → canonical email_id |
| `completed_emails` | Pass-2 completion marker (written **last**) |
| `ocr_cache` | attachment content hash → OCR result |

Completion ordering per email: attachments → email JSON (atomic
tmp+fsync+rename) → manifest line → `completed_emails` row. A crash between
any two steps re-does at most one email on resume; it never produces a
completed row for a missing JSON.

The state DB is **single-run** by default (decision A4): reusing a DB
requires `--resume`; adding new PSTs to an existing state requires
`--accumulate`; changing non-secret config requires `--force`. The config
hash excludes secrets, so **API key rotation never invalidates a
checkpoint**.

## Recipient fidelity order

Stock pypff exposes no recipients; the Docker image applies
[`docker/pypff-recipients.patch`](../docker/pypff-recipients.patch) — a
minimal, upstream-ready C patch exposing `libpff_message_get_recipients`.
Resolution order, recorded per email as `recipients_source`:

1. `mapi_table` — the MAPI recipient table (only source that guarantees Bcc)
2. `transport_headers` — parsed To/Cc from transport headers
3. `display_fields` — `PR_DISPLAY_TO/CC/BCC` (names only, **no** SMTP)
4. `unavailable`

SMTP addresses come only from `PR_SMTP_ADDRESS` (0x39FE) or a
`PR_EMAIL_ADDRESS` whose address type is `SMTP` — **never fabricated** from
display strings. A missing or corrupt recipient table degrades gracefully to
the next source.

## Timestamps

pypff returns tz-naive datetimes, but PST FILETIME values are UTC **by
specification** — so timestamps serialize with a `Z` suffix and every email
carries `timestamp_tz_assumed: true` to make the assumption auditable.

## Corruption tolerance

Real PSTs contain corrupt local descriptor nodes where one property accessor
raises while the rest of the message is fine (observed in the development
fixtures — see `spike/CAPABILITY_REPORT.md`). The parser is therefore
defensive **per field**, not per message: each accessor failure is recorded
in `field_errors` and parsing continues.

## Licensing note

PSTforge is MIT-licensed. It depends at runtime on
[libpff](https://github.com/libyal/libpff) and `libpff-python`, which are
**LGPL-3.0-or-later**. The Docker image compiles libpff from a pinned release
plus the recipients patch; the patch is intended for upstream submission.
