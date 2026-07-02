# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- Initial alpha implementation: two-pass PST parsing pipeline (index → resolve → materialize),
  deterministic occurrence/content dual identity, SQLite checkpointing with `--resume`,
  Mistral OCR adapter with content-hash caching and cost guards, magic-byte attachment
  routing, archive-safety limits, and sharded atomic JSON output with manifest + report.
- `docker/pypff-recipients.patch`: minimal upstream-ready patch exposing
  `libpff_message_get_recipients` in pypff (required for To/Cc/Bcc extraction).
