"""Time parsing and half-open interval arithmetic.

All times in the system are integer seconds.  Every interval is ``[start, end)``.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Iterable, List, Sequence, Tuple

Interval = Tuple[int, int]


def parse_time(value) -> int:
    """Parse an ISO-8601 timestamp, epoch seconds or an int into seconds."""
    if isinstance(value, bool):
        raise ValueError("boolean is not a timestamp")
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not value.is_integer():
            raise ValueError("fractional epoch seconds are not supported")
        return int(value)
    if not isinstance(value, str):
        raise ValueError("unsupported timestamp type")
    raw = value.strip()
    if not raw:
        raise ValueError("empty timestamp")
    try:
        return int(raw)
    except ValueError:
        pass
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise ValueError(f"invalid timestamp: {value!r}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp())


def format_time(seconds: int) -> str:
    return datetime.fromtimestamp(seconds, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def normalize(intervals: Iterable[Interval]) -> List[Interval]:
    """Sort and merge overlapping or touching half-open intervals."""
    ordered = sorted((int(a), int(b)) for a, b in intervals if int(b) > int(a))
    merged: List[Interval] = []
    for start, end in ordered:
        if merged and start <= merged[-1][1]:
            if end > merged[-1][1]:
                merged[-1] = (merged[-1][0], end)
        else:
            merged.append((start, end))
    return merged


def union(intervals: Iterable[Interval]) -> List[Interval]:
    return normalize(intervals)


def intersect(a: Sequence[Interval], b: Sequence[Interval]) -> List[Interval]:
    """Intersection of two unions of intervals."""
    left = normalize(a)
    right = normalize(b)
    out: List[Interval] = []
    i = j = 0
    while i < len(left) and j < len(right):
        start = max(left[i][0], right[j][0])
        end = min(left[i][1], right[j][1])
        if start < end:
            out.append((start, end))
        if left[i][1] < right[j][1]:
            i += 1
        else:
            j += 1
    return out


def subtract(a: Sequence[Interval], b: Sequence[Interval]) -> List[Interval]:
    """Return the parts of ``a`` not covered by ``b``."""
    current = normalize(a)
    for bstart, bend in normalize(b):
        nxt: List[Interval] = []
        for start, end in current:
            if bend <= start or bstart >= end:
                nxt.append((start, end))
                continue
            if start < bstart:
                nxt.append((start, min(bstart, end)))
            if end > bend:
                nxt.append((max(bend, start), end))
        current = nxt
        if not current:
            break
    return current


def total_length(intervals: Sequence[Interval]) -> int:
    return sum(end - start for start, end in normalize(intervals))


def covers(target: Sequence[Interval], coverage: Sequence[Interval]) -> bool:
    """True if coverage fully covers the (normalized) target."""
    return not subtract(target, coverage)


def max_run(spans: Iterable[Interval]) -> int:
    """Longest merged span; touching half-open spans are merged."""
    merged = normalize(spans)
    if not merged:
        return 0
    return max(end - start for start, end in merged)
