# PSTforge §0 Feasibility Spike — Capability Report

**Date:** 2026-07-02
**Binding:** `libpff-python` 20231205 (pypff), built from sdist in Docker (`python:3.12`, Linux)
**Test data:** two synthetic demo PSTs (`techcorp_investigation_2024.pst`, 11 msgs; `techcorp_investigation_2024_batch2.pst`, 100 msgs) from `Documents\AGENTIC RAG\data\demo_pst\`. Both appear tool-generated, not Outlook-generated (see caveats).

## Verdict per §0 required field

| Field | Status | Evidence |
|---|---|---|
| Stable intrinsic per-message identifier (A2) | **AVAILABLE, STABLE** | `message.identifier` present on all 111 msgs; full id list SHA-256 identical across two separate runs on both PSTs |
| Internet Message-ID / In-Reply-To / References / full headers | **UNVERIFIED (data absent)** | API exists (`get_transport_headers`); properties 0x007D/0x1035/0x1042/0x1039 present in **0 of 111** messages — both fixtures lack them entirely (synthetic-generation artifact) |
| Sender display name + SMTP | **AVAILABLE** | `sender_name` + PR_SENDER_EMAIL_ADDRESS (0x0C1F) on 100/100; sample `greg.lawson@aoncyber.com` |
| Recipients (to/cc/bcc) name + SMTP | **MISSING IN BINDING** ⛔ | pypff exposes **no recipients table**: no recipient attrs on message, `number_of_sub_items == 0` on every message, no multi-record-set rows (0 of 100), no 0x3001/0x39FE/0x3003/0x0C15 anywhere. Only PR_DISPLAY_TO (100/100) / PR_DISPLAY_CC (96/100) display strings; PR_DISPLAY_BCC 0/100 |
| Sent/received timestamps | **AVAILABLE (always tz-naive)** | `client_submit_time`/`delivery_time` on all msgs; pypff returns naive datetimes — PST stores FILETIME which is UTC **by spec**, so values are UTC |
| Folder path per message | **AVAILABLE** | via traversal, e.g. `/Top of Outlook data file/Inbox` |
| Attachment bytes + record identifier | **AVAILABLE** | batch2: attachment read intact (7582/7582 bytes, sha256 verified), `attachment.identifier = 32837` |
| Flags (read) | **AVAILABLE** | PR_MESSAGE_FLAGS (0x0E07) via record entries |
| Flagged / categories | **LIKELY AVAILABLE** | named props 0x8010–0x801B present; `file.get_name_to_id_map` exists for Keywords resolution (not fully exercised) |
| Nested .msg as extractable blob | **API PRESENT, UNVERIFIED** | `attachment.sub_items` / `get_sub_item` exist (libpff's attached-message mechanism); fixtures contained no nested .msg to prove it |

## Additional findings

1. **Corrupt-descriptor tolerance is mandatory.** In PST1, **all 11 messages** raise `OSError` from `number_of_attachments` (invalid local descriptors node) while other fields read fine. Per-field try/except, not per-message, is required.
2. **These fixtures are unsuitable as committed test fixtures** (no transport headers, corrupt descriptors). A3 fixtures should be generated with real Outlook.
3. **No Windows wheels** for libpff-python (macOS + sdist only). Corporate TLS-intercepting proxy breaks pip inside Docker; workaround: download sdist + setuptools wheel on host, `COPY` into image, `pip install --no-index --no-build-isolation`. Python 3.14 host cannot build it natively without MSVC.
4. pypff also exposes orphan items (`get_number_of_orphan_items`) and `message_store` — useful later.

## STOP trigger (per §0) — RESOLVED 2026-07-02

Recipients-with-SMTP is unavailable through stock pypff. **Decision (user):** patch pypff minimally to expose `libpff_message_get_recipients` (upstream-submittable), pin the tested release, build in Docker. Resolution order: MAPI recipient table → transport headers → PR_DISPLAY_TO/CC/BCC → unavailable, recorded per-message as `recipients_source`. Never fabricate SMTP addresses. Bcc only guaranteed from the MAPI table.

### Patch verification (patched image `pstforge-pypff`)

`docker/pypff-recipients.patch` (~130 lines: one method, one getter, one header decl) against `libpff-python-20231205.tar.gz` (sha256 `06c218be...f329250`). Result on real PSTs:

| PST | messages | with recipients table | recipient rows | rows w/ name | rows w/ type (to/cc/bcc) | rows w/ SMTP prop |
|---|---|---|---|---|---|---|
| batch2 | 100 | 100 | 282 | 282 | 282 | 0* |
| pst1 | 11 | 11 | 30 | 30 | 30 | 0* |

\* 0x39FE/0x3003 never populated by these fixtures' synthetic generator (addresses were stuffed into PR_DISPLAY_NAME). The extraction path is proven; SMTP-prop coverage must be re-measured on a genuine Outlook/Purview PST. Per policy, display strings are NOT promoted to SMTP.

**Verdict: §0 gate PASSED. Implementation may proceed.**
