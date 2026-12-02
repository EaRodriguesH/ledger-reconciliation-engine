"""Deterministic text similarity scoring for normalized financial descriptions."""

from __future__ import annotations

from difflib import SequenceMatcher


def description_similarity(left: str, right: str) -> float:
    """Compute a bounded [0.0, 1.0] similarity score combining token Jaccard and sequence ratio."""
    left_clean = left.strip()
    right_clean = right.strip()
    if not left_clean or not right_clean:
        return 0.0
    if left_clean == right_clean:
        return 1.0

    left_tokens = set(left_clean.split())
    right_tokens = set(right_clean.split())
    union = left_tokens | right_tokens
    jaccard = len(left_tokens & right_tokens) / len(union) if union else 0.0
    seq_ratio = SequenceMatcher(None, left_clean, right_clean).ratio()
    return round(0.55 * jaccard + 0.45 * seq_ratio, 4)
