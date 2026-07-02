"""Canonical deduplication resolution — runs BETWEEN Pass 1 and Pass 2.

A streaming "lowest occurrence wins" rule cannot hold under parallel writes
(decision A1), so canonical selection is a deterministic reduction over the
complete Pass-1 occurrence index: for each content_id the canonical occurrence
is the minimum by ``(source_pst_fingerprint, folder_traversal_index,
item_ordinal, email_id)``. The trailing email_id makes the order total even
for same-slot ties (e.g. identical twins nested in one parent).
"""
from __future__ import annotations

import structlog

from pstforge.dedup import StateDB

logger = structlog.get_logger(__name__)


def resolve_canonicals(state: StateDB) -> dict[str, str]:
    """Compute and persist the canonical map; returns {content_id: email_id}."""
    best: dict[str, tuple[tuple[str, int, int, str], str]] = {}
    total = 0
    for occurrence in state.iter_occurrences():
        total += 1
        order_key = (
            occurrence.pst_fingerprint,
            occurrence.folder_traversal_index,
            occurrence.item_ordinal,
            occurrence.email_id,
        )
        current = best.get(occurrence.content_id)
        if current is None or order_key < current[0]:
            best[occurrence.content_id] = (order_key, occurrence.email_id)

    mapping = {content_id: email_id for content_id, (_, email_id) in best.items()}
    state.set_canonical_bulk(mapping)
    logger.info(
        "canonical_resolution_done",
        occurrences=total,
        unique_contents=len(mapping),
        duplicates=total - len(mapping),
    )
    return mapping
