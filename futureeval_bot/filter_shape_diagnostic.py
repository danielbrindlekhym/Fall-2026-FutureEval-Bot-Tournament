"""Offline, count-only classifier for sanitized continuation-filter drift.

This is a diagnostic candidate only. It never authorizes or constructs a next
request and never persists the input URL, decoded keys, values, or their hashes.
"""
from __future__ import annotations

from collections import Counter
from itertools import islice
from typing import Iterable
from urllib.parse import parse_qsl, urlsplit


SCHEMA_VERSION = 3
MAX_URL_BYTES = 8192
MAX_FIELDS = 64
MAX_EXPECTED_PAIRS = 64
# Schema v3 caps individual mismatch counters at five.
MAX_KNOWN_KEY_COUNT = 5
EXPECTED_FILTER_KEYS = frozenset({
    "include_coherence", "include_cp_history", "include_cp_scores", "include_movements",
    "tournaments", "include_descriptions", "with_cp", "limit", "order_by",
})


def _count(value: int, cap: int) -> int:
    return min(max(0, value), cap)


def _unavailable(reason: str, expected_pair_count: int | None,
                 *, actual_pair_count: int | None = None,
                 pair_count_capped: bool = False) -> dict:
    return {
        "schema_version": SCHEMA_VERSION,
        "status": "unavailable",
        "reason": reason,
        "expected_pair_count": expected_pair_count,
        "actual_pair_count": actual_pair_count,
        "pair_count_capped": pair_count_capped,
        "missing_expected_key_count": None,
        "repeated_expected_key_excess_count": None,
        "shared_key_value_mismatch_count": None,
        "unknown_key_pair_count": None,
        "mismatch_detected": None,
        "continuation_allowed": False,
    }


def classify_filter_drift(expected_pairs: Iterable[tuple[str, str]],
                          continuation_url: str) -> dict:
    """Return only fixed-schema counts for four nonexclusive mismatch classes.

    Query parsing is limited to 8 KiB and 64 fields. `offset` is excluded from
    both filter pair sets, matching PR19's filter comparison boundary. The
    existing caller must continue to reject the continuation on any mismatch;
    this result is never a continuation acceptance decision.
    """
    try:
        expected = list(islice(iter(expected_pairs), MAX_EXPECTED_PAIRS + 1))
    except Exception:
        return _unavailable("expected_pairs_invalid", None)
    if len(expected) > MAX_EXPECTED_PAIRS:
        return _unavailable("expected_field_limit_exceeded", MAX_EXPECTED_PAIRS,
                            actual_pair_count=None, pair_count_capped=True)
    if any(not isinstance(pair, (tuple, list)) or len(pair) != 2
           or not isinstance(pair[0], str) or not isinstance(pair[1], str)
           or len(pair[0]) > 256 or len(pair[1]) > 1024
           for pair in expected):
        return _unavailable("expected_pairs_invalid", len(expected))

    expected_filters = [(key, value) for key, value in expected if key != "offset"]
    expected_pair_count = _count(len(expected_filters), MAX_FIELDS)
    expected_keys_bounded = {key for key, _ in expected_filters}
    if expected_keys_bounded != EXPECTED_FILTER_KEYS:
        return _unavailable("expected_key_allowlist_mismatch", expected_pair_count)
    if not isinstance(continuation_url, str):
        return _unavailable("continuation_input_invalid", expected_pair_count)
    try:
        raw_url_bytes = continuation_url.encode("utf-8", errors="strict")
    except UnicodeError:
        return _unavailable("continuation_input_invalid", expected_pair_count)
    if len(raw_url_bytes) > MAX_URL_BYTES:
        return _unavailable("continuation_url_limit_exceeded", expected_pair_count)
    try:
        split = urlsplit(continuation_url)
    except (TypeError, ValueError):
        return _unavailable("continuation_url_invalid", expected_pair_count)
    if split.fragment:
        return _unavailable("continuation_fragment_present", expected_pair_count)
    if not split.query:
        return _unavailable("continuation_query_missing", expected_pair_count)
    try:
        actual_pairs = parse_qsl(
            split.query, keep_blank_values=True, strict_parsing=True,
            max_num_fields=MAX_FIELDS, encoding="utf-8", errors="replace",
        )
    except ValueError as exc:
        # parse_qsl's syntax error may embed the offending query field. Compare
        # against its fixed overflow message, but never return exception text.
        if str(exc) == "Max number of fields exceeded":
            return _unavailable("query_field_limit_exceeded", expected_pair_count,
                                actual_pair_count=MAX_FIELDS, pair_count_capped=True)
        return _unavailable("query_syntax_invalid", expected_pair_count)
    except (TypeError, UnicodeError):
        return _unavailable("continuation_query_invalid", expected_pair_count)

    actual_filters = [(key, value) for key, value in actual_pairs if key != "offset"]
    expected_keys = {key for key, _ in expected_filters}
    actual_keys = {key for key, _ in actual_filters}
    expected_counts = Counter(key for key, _ in expected_filters)
    actual_counts = Counter(key for key, _ in actual_filters)
    expected_values = {key: Counter(value for pair_key, value in expected_filters if pair_key == key)
                       for key in expected_keys}
    actual_values = {key: Counter(value for pair_key, value in actual_filters if pair_key == key)
                     for key in actual_keys}

    missing = len(expected_keys - actual_keys)
    repeated_excess = sum(max(0, actual_counts[key] - expected_counts[key])
                          for key in expected_keys)
    value_mismatch = sum(
        1 for key in (expected_keys & actual_keys)
        if expected_values[key] != actual_values[key]
    )
    unknown_pairs = sum(1 for key, _ in actual_filters if key not in expected_keys)
    mismatch = (set(expected_filters) != set(actual_filters)
                or sorted(expected_filters) != sorted(actual_filters))

    return {
        "schema_version": SCHEMA_VERSION,
        "status": "available",
        "reason": None,
        "expected_pair_count": _count(len(expected_filters), MAX_FIELDS),
        "actual_pair_count": _count(len(actual_filters), MAX_FIELDS),
        "pair_count_capped": (len(expected_filters) > MAX_FIELDS
                               or len(actual_filters) > MAX_FIELDS),
        "missing_expected_key_count": _count(missing, MAX_KNOWN_KEY_COUNT),
        "repeated_expected_key_excess_count": _count(repeated_excess, MAX_KNOWN_KEY_COUNT),
        "shared_key_value_mismatch_count": _count(value_mismatch, MAX_KNOWN_KEY_COUNT),
        "unknown_key_pair_count": _count(unknown_pairs, MAX_FIELDS),
        "mismatch_detected": bool(mismatch),
        "continuation_allowed": False,
    }
