"""Per-box effective coverage from exemption documents."""

from __future__ import annotations

from typing import Dict, List

from .timeutil import subtract, union


def _reason(code, category, message, details=None):
    out = {"code": code, "category": category, "message": message}
    if details:
        out["details"] = details
    return out


def effective_coverage(documents, box_intervals: Dict[str, tuple]):
    """Per-box covered unions plus coverage reasons.

    A document naming specific boxes applies only to those boxes.  A document
    with ``all_boxes`` applies to every box of the shipment.  In both cases it
    only counts while active and valid over that box's whole effective leg.
    """
    reasons: List[dict] = []
    covered: Dict[str, List[tuple]] = {code: [] for code in box_intervals}

    for code, (start, end) in box_intervals.items():
        pieces = []
        for document in documents:
            if document["status"] != "active":
                continue
            if not document.get("all_boxes") and code not in document["boxes"]:
                continue
            if document["valid_from"] > start or document["valid_to"] < end:
                continue
            pieces.append((max(start, document["valid_from"]),
                           min(end, document["valid_to"])))
        covered[code] = union(pieces)
        gaps = subtract([(start, end)], covered[code])
        if gaps:
            reasons.append(_reason(
                "coverage_gap", "evidence_gap",
                f"box {code} is not covered for its whole journey",
                {"box": code, "journey": [start, end], "uncovered": gaps},
            ))

    uncovered_boxes = sorted(
        code for code, (start, end) in box_intervals.items()
        if subtract([(start, end)], covered[code])
    )
    if box_intervals and uncovered_boxes:
        reasons.append(_reason(
            "coverage_not_all_boxes", "evidence_gap",
            "exemption does not cover every box of the shipment",
            {"uncovered_boxes": uncovered_boxes},
        ))
    all_covered = bool(box_intervals) and not uncovered_boxes
    return {
        "by_box": {code: [list(p) for p in pieces] for code, pieces in covered.items()},
        "all_boxes_covered": all_covered,
        "reasons": reasons,
    }
