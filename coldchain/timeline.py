"""Timeline construction: legs, witnessed handovers and continuity checks."""

from __future__ import annotations

from typing import Dict, List, Tuple


def _reason(code, category, message, details=None):
    out = {"code": code, "category": category, "message": message}
    if details:
        out["details"] = details
    return out


def union_spans(spans):
    ordered = sorted(spans)
    merged = []
    for start, end in ordered:
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def build_timeline(legs, handovers) -> Tuple[List[dict], List[dict]]:
    """Effective box segments plus blocking timeline reasons.

    Each leg is one physical box ``[boarded_at, alighted_at)``.  A witnessed
    handover truncates the outgoing box and starts the incoming box at the one
    common handover time (the intersection of both intervals).  The resulting
    segments must tile the journey without gaps or overlaps.
    """
    reasons: List[dict] = []
    if not legs:
        return [], [_reason("timeline_gap", "contradiction",
                            "consignment has no boarded boxes")]

    by_box: Dict[str, dict] = {}
    for leg in legs:
        code = leg["box"]
        if code in by_box:
            reasons.append(_reason(
                "timeline_overlap", "contradiction",
                f"box {code} is assigned to this consignment more than once",
                {"box": code},
            ))
            continue
        by_box[code] = {
            "box": code,
            "instrument": leg.get("instrument"),
            "start": int(leg["boarded_at"]),
            "end": int(leg["alighted_at"]),
            "low": float(leg["temp_min_c"]),
            "high": float(leg["temp_max_c"]),
        }

    for seg in by_box.values():
        if seg["end"] <= seg["start"]:
            reasons.append(_reason(
                "timeline_overlap", "contradiction",
                f"box {seg['box']} alights before it boards",
                {"box": seg["box"], "boarded_at": seg["start"],
                 "alighted_at": seg["end"]},
            ))
        if seg["low"] > seg["high"]:
            reasons.append(_reason(
                "temperature_range_conflict", "contradiction",
                f"box {seg['box']} has minimum temperature above maximum",
                {"box": seg["box"], "min": seg["low"], "max": seg["high"]},
            ))
        if not seg["instrument"]:
            reasons.append(_reason(
                "instrument_missing", "evidence_gap",
                f"box {seg['box']} has no temperature instrument",
                {"box": seg["box"]},
            ))

    handover_times: Dict[Tuple[str, str], List[int]] = {}
    for handover in handovers:
        from_box = handover.get("from_box")
        to_box = handover.get("to_box")
        at = int(handover["occurred_at"])
        detail = {"from_box": from_box, "to_box": to_box, "occurred_at": at}
        if not handover.get("witness"):
            reasons.append(_reason(
                "handover_unwitnessed", "evidence_gap",
                "handover has no station witness", detail,
            ))
        if from_box not in by_box or to_box not in by_box:
            reasons.append(_reason(
                "handover_conflict", "contradiction",
                "handover references a box that is not part of this consignment",
                detail,
            ))
            continue
        outgoing = by_box[from_box]
        incoming = by_box[to_box]
        if not (outgoing["start"] <= at <= outgoing["end"]):
            reasons.append(_reason(
                "handover_conflict", "contradiction",
                f"handover time {at} lies outside box {from_box}", detail,
            ))
            continue
        if not (incoming["start"] <= at <= incoming["end"]):
            reasons.append(_reason(
                "handover_conflict", "contradiction",
                f"handover time {at} lies outside box {to_box}", detail,
            ))
            continue
        handover_times.setdefault((from_box, to_box), []).append(at)
        outgoing["end"] = min(outgoing["end"], at)
        incoming["start"] = max(incoming["start"], at)

    for (from_box, to_box), times in handover_times.items():
        if len(set(times)) > 1:
            reasons.append(_reason(
                "handover_conflict", "contradiction",
                f"multiple handovers from {from_box} to {to_box} disagree on time",
                {"from_box": from_box, "to_box": to_box,
                 "times": sorted(set(times))},
            ))

    segments = sorted(by_box.values(), key=lambda s: (s["start"], s["end"]))
    for previous, current in zip(segments, segments[1:]):
        if current["start"] > previous["end"]:
            reasons.append(_reason(
                "timeline_gap", "evidence_gap",
                f"no box covers the interval [{previous['end']}, {current['start']})",
                {"after_box": previous["box"], "before_box": current["box"],
                 "gap": [previous["end"], current["start"]]},
            ))
        elif current["start"] < previous["end"]:
            reasons.append(_reason(
                "timeline_overlap", "contradiction",
                f"boxes {previous['box']} and {current['box']} overlap",
                {"boxes": [previous["box"], current["box"]],
                 "overlap": [current["start"], previous["end"]]},
            ))
    return segments, reasons
