"""Pure verdict derivation from an evidence snapshot.

Contract in force
-----------------
* All intervals are half-open ``[start, end)`` in integer seconds.
* The journey is a chain of physical boxes.  A witnessed station handover
  truncates the outgoing box and starts the incoming box at one common
  handover time (the intersection of both intervals).
* An instrument's clock is corrected by a calibration segment:
  ``business = device + offset`` with a bounded error, so admissible offsets
  form one range ``[offset - bound, offset + bound]``.  **Within one
  calibration period a single common offset** applies to every reading and
  every box covered by it; it is never chosen per box or per reading.
  Different periods may have different offsets; every combination is
  considered.
* A reading is constant on ``[reading, next reading)``.
* The exemption document must cover the whole journey of *every* box.
* A continuous over-temperature span of any box reaching the contract
  threshold is a rule violation.
* A verdict is decided automatically only when every admissible offset
  combination gives the same result:
  - every timeline compliant            -> exempt
  - every timeline over the threshold   -> claim pending
  - compliant on some timelines and over the threshold on others, an
    evidence gap, or contradictory records -> manual review, with the cause
    named in the reasons.
"""

from __future__ import annotations

import itertools
from typing import Dict, List, Optional, Tuple

from .coverage import effective_coverage
from .timeline import build_timeline
from .timeutil import max_run

EXEMPT = "exempt"
CLAIM = "claim_pending"
MANUAL = "manual_review"

MAX_OFFSET_COMBINATIONS = 20000


def _reason(code, category, message, details=None):
    out = {"code": code, "category": category, "message": message}
    if details:
        out["details"] = details
    return out


# ---------------------------------------------------------------------------
# instrument checks
# ---------------------------------------------------------------------------

def _find_calibration(calibrations, device_time):
    hits = [c for c in calibrations
            if c["active"] and c["device_from"] <= device_time < c["device_to"]]
    if not hits:
        return None
    return sorted(hits, key=lambda c: (c["revision"], c["device_from"]))[-1]


def _instrument_problems(calibrations, readings, max_gap):
    problems: List[dict] = []
    active = [c for c in calibrations if c["active"]]
    if not active:
        return [_reason("calibration_missing", "evidence_gap",
                        "instrument has no active calibration")]
    outside = [int(r["device_time"]) for r in readings
               if _find_calibration(calibrations, int(r["device_time"])) is None]
    if outside:
        problems.append(_reason(
            "calibration_missing", "evidence_gap",
            "readings lie outside every active calibration period",
            {"first_device_time": outside[0], "count": len(outside)},
        ))
    for previous, current in zip(readings, readings[1:]):
        delta = int(current["device_time"]) - int(previous["device_time"])
        if delta <= 0:
            problems.append(_reason(
                "device_clock_reversal", "contradiction",
                "instrument clock is not strictly monotonic",
                {"previous": int(previous["device_time"]),
                 "current": int(current["device_time"])},
            ))
            break
        if delta > max_gap:
            problems.append(_reason(
                "reading_gap", "evidence_gap",
                "recording gap exceeds the instrument maximum",
                {"from": int(previous["device_time"]),
                 "to": int(current["device_time"]), "gap": delta,
                 "max_gap": max_gap},
            ))
            break
    conflict = None
    for index, cal in enumerate(active):
        for other in active[index + 1:]:
            if max(cal["device_from"], other["device_from"]) >= min(
                    cal["device_to"], other["device_to"]):
                continue
            same = (cal["offset_seconds"] == other["offset_seconds"]
                    and cal["error_bound_seconds"] == other["error_bound_seconds"])
            if not same:
                conflict = _reason(
                    "calibration_conflict", "contradiction",
                    "two active calibrations disagree over the same device period",
                    {"first": {"from": cal["device_from"], "to": cal["device_to"],
                               "offset": cal["offset_seconds"],
                               "bound": cal["error_bound_seconds"]},
                     "second": {"from": other["device_from"], "to": other["device_to"],
                                "offset": other["offset_seconds"],
                                "bound": other["error_bound_seconds"]}},
                )
                break
        if conflict:
            break
    if conflict:
        problems.append(conflict)
    return problems


def _periods(calibrations, readings):
    """Split readings into active calibration periods.

    Each period is one device-time window with one offset unknown.  Reading
    runs keep their own period's offset even when the next reading falls in a
    later period.
    """
    active = [c for c in calibrations if c["active"]]
    periods = []
    for cal in active:
        selected = [r for r in readings
                    if cal["device_from"] <= int(r["device_time"]) < cal["device_to"]]
        if not selected:
            continue
        periods.append({
            "from": int(cal["device_from"]),
            "to": int(cal["device_to"]),
            "offset": int(cal["offset_seconds"]),
            "bound": int(cal["error_bound_seconds"]),
            "revision": cal["revision"],
            "readings": selected,
        })
    periods.sort(key=lambda p: (p["from"], p["to"], p["revision"]))
    return periods


def _runs(readings, period_index):
    """Constant runs in device time with their own period tags.

    The reading's value holds until the next reading.  Each reading's
    timestamp is corrected by the offset of the period that contains it, so
    run boundaries use each endpoint's own period offset.
    """
    runs = []
    for reading, following in zip(readings, readings[1:] + [None]):
        start = int(reading["device_time"])
        if following is None:
            end = start + 1
        else:
            end = int(following["device_time"])
        if end <= start:
            continue
        runs.append((period_index[id(reading)],
                     period_index[id(following)] if following is not None
                     else period_index[id(reading)],
                     start, end, float(reading["celsius"])))
    return runs


# ---------------------------------------------------------------------------
# record coverage
# ---------------------------------------------------------------------------

def _record_coverage(leg, periods):
    """``covered``, ``partial`` or ``missing`` for the whole box record."""
    guaranteed = []
    best = []
    for period in periods:
        first = int(period["readings"][0]["device_time"])
        last = int(period["readings"][-1]["device_time"]) + 1
        lo = period["offset"] - period["bound"]
        hi = period["offset"] + period["bound"]
        if first + hi < last + lo:
            guaranteed.append((first + hi, last + lo))
        best.append((first + lo, last + hi))
    if not best:
        return "missing"

    def union_covers(intervals):
        covered = sorted(intervals)
        merged = []
        for start, end in covered:
            if merged and start <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], end))
            else:
                merged.append((start, end))
        cursor = leg["start"]
        for start, end in merged:
            if start > cursor:
                return False
            cursor = max(cursor, end)
            if cursor >= leg["end"]:
                return True
        return cursor >= leg["end"]

    if not union_covers(best):
        return "missing"
    if guaranteed and union_covers(guaranteed) and len(periods) == 1:
        return "covered"
    if len(periods) == 1:
        return "partial"
    # Several periods can slide relative to each other; only claim coverage
    # when the guaranteed intervals tile the box.
    return "covered" if union_covers(guaranteed) else "partial"


# ---------------------------------------------------------------------------
# exposure analysis under one common offset per period
# ---------------------------------------------------------------------------

def _normalise_leg(leg):
    return {
        "box": leg["box"],
        "instrument": leg.get("instrument"),
        "start": int(leg.get("start", leg.get("boarded_at"))),
        "end": int(leg.get("end", leg.get("alighted_at"))),
        "low": float(leg.get("low", leg.get("temp_min_c"))),
        "high": float(leg.get("high", leg.get("temp_max_c"))),
    }


def _direction(value, leg):
    if value > leg["high"]:
        return "above"
    if value < leg["low"]:
        return "below"
    return None


def _box_runs(runs, leg, offsets):
    spans = []
    for start_index, end_index, run_start, run_end, value in runs:
        if _direction(value, leg) is None:
            continue
        # half-open: start inclusive, end exclusive
        start = max(run_start + offsets[start_index], leg["start"])
        end = min(run_end + offsets[end_index], leg["end"])
        if start < end:
            spans.append((start, end))
    return max_run(spans)


def _domains(periods):
    domains = []
    for period in periods:
        lo = period["offset"] - period["bound"]
        hi = period["offset"] + period["bound"]
        if hi < lo:
            raise ValueError("empty domain")
        domains.append(list(range(lo, hi + 1)))
    return domains


def analyse_instrument(periods, legs, threshold):
    """Evaluate an instrument's periods against all legs using it.

    A period has one common offset; every combination of period offsets is
    an admissible timeline.  Returns ``(record, reasons)``.
    """
    legs = [_normalise_leg(leg) for leg in legs]
    instrument = legs[0].get("instrument")
    period_views = [{"from": p["from"], "to": p["to"], "offset": p["offset"],
                     "bound": p["bound"], "revision": p["revision"]}
                    for p in periods]
    domains = _domains(periods)

    total = 1
    for domain in domains:
        total *= len(domain)
        if total > MAX_OFFSET_COMBINATIONS:
            return None, [_reason(
                "calibration_bound_too_wide", "offset_uncertain",
                "too many admissible clock-offset combinations to decide "
                "automatically",
                {"instrument": instrument, "periods": period_views,
                 "combinations_at_least": total},
            )]

    period_index = {}
    all_readings = []
    for index, period in enumerate(periods):
        for reading in period["readings"]:
            period_index[id(reading)] = index
            all_readings.append(reading)
    all_readings.sort(key=lambda r: (int(r["device_time"]), id(r)))
    runs = _runs(all_readings, period_index)
    per_box = {leg["box"]: {"min": None, "max": None, "min_combo": None,
                            "max_combo": None} for leg in legs}
    overall_min = None
    overall_max = None
    overall_min_combo = None
    overall_max_combo = None
    for combo in itertools.product(*domains):
        overall = 0
        for leg in legs:
            length = _box_runs(runs, leg, combo)
            entry = per_box[leg["box"]]
            if entry["min"] is None or length < entry["min"]:
                entry["min"] = length
                entry["min_combo"] = combo
            if entry["max"] is None or length > entry["max"]:
                entry["max"] = length
                entry["max_combo"] = combo
            overall = max(overall, length)
        if overall_min is None or overall < overall_min:
            overall_min = overall
            overall_min_combo = combo
        if overall_max is None or overall > overall_max:
            overall_max = overall
            overall_max_combo = combo

    guaranteed_breach = overall_min is not None and overall_min >= threshold
    possible_breach = overall_max is not None and overall_max >= threshold

    box_stats = {}
    for leg in legs:
        entry = per_box[leg["box"]]
        box_stats[leg["box"]] = {
            "guaranteed_run_seconds": entry["min"],
            "possible_run_seconds": entry["max"],
            "guaranteed_breach": entry["min"] >= threshold,
            "possible_breach": entry["max"] >= threshold,
            "offset_dependent": entry["max"] >= threshold > entry["min"],
            "temperature_min_c": leg["low"],
            "temperature_max_c": leg["high"],
        }

    record = {
        "instrument": instrument,
        "boxes": sorted(leg["box"] for leg in legs),
        "periods": period_views,
        "threshold_seconds": threshold,
        "per_box": box_stats,
        "guaranteed_run_seconds": overall_min if overall_min is not None else 0,
        "possible_run_seconds": overall_max if overall_max is not None else 0,
        "guaranteed_breach": guaranteed_breach,
        "possible_breach": possible_breach,
        "offset_dependent_outcome": possible_breach and not guaranteed_breach,
        "guaranteed_offsets": list(overall_min_combo) if overall_min_combo else None,
        "possible_offsets": list(overall_max_combo) if overall_max_combo else None,
    }

    reasons: List[dict] = []
    if possible_breach and not guaranteed_breach:
        reasons.append(_reason(
            "offset_dependent_outcome", "offset_uncertain",
            "some admissible clock offsets produce a threshold breach and "
            "others do not; no single result holds, so it cannot be decided "
            "automatically",
            {"instrument": instrument, "boxes": record["boxes"],
             "periods": period_views,
             "guaranteed_run_seconds": overall_min,
             "possible_run_seconds": overall_max,
             "guaranteed_offsets": record["guaranteed_offsets"],
             "possible_offsets": record["possible_offsets"],
             "threshold_seconds": threshold},
        ))
    if guaranteed_breach:
        reasons.append(_reason(
            "over_temperature_threshold", "rule_violation",
            "a box's continuous over-temperature span reaches the contract "
            "threshold for every admissible clock offset",
            {"instrument": instrument, "boxes": record["boxes"],
             "guaranteed_run_seconds": overall_min,
             "threshold_seconds": threshold, "periods": period_views},
        ))
    return record, reasons


def analyse_period(period, readings, legs, threshold):
    """Single-period convenience wrapper used by unit tests."""
    periods = [{"from": period["from"], "to": period["to"],
                "offset": period["offset"], "bound": period["bound"],
                "revision": period.get("revision", 1), "readings": list(readings)}]
    return analyse_instrument(periods, legs, threshold)


# ---------------------------------------------------------------------------
# top-level derivation
# ---------------------------------------------------------------------------

def derive(snapshot: dict) -> dict:
    consignment = snapshot["consignment"]
    threshold = int(consignment["over_temp_threshold_secs"])

    segments, timeline_reasons = build_timeline(snapshot["legs"],
                                                snapshot["handovers"])
    reasons: List[dict] = list(timeline_reasons)
    notes: List[dict] = []

    box_intervals = {seg["box"]: (seg["start"], seg["end"]) for seg in segments}
    coverage = effective_coverage(snapshot["documents"], box_intervals)
    reasons.extend(coverage["reasons"])

    legs_by_instrument: Dict[str, List[dict]] = {}
    for seg in segments:
        if seg["instrument"]:
            legs_by_instrument.setdefault(seg["instrument"], []).append(seg)

    exposures: List[dict] = []
    for instrument_code, legs in sorted(legs_by_instrument.items()):
        instrument = snapshot["instruments"].get(instrument_code)
        if instrument is None:
            reasons.append(_reason(
                "instrument_missing", "evidence_gap",
                f"instrument {instrument_code} has no record",
                {"instrument": instrument_code},
            ))
            continue
        problems = _instrument_problems(instrument["calibrations"],
                                         instrument["readings"],
                                         int(instrument["max_gap_seconds"]))
        if problems:
            reasons.extend(problems)
            continue
        if not instrument["readings"]:
            reasons.append(_reason(
                "no_readings", "evidence_gap",
                f"instrument {instrument_code} recorded no readings",
                {"instrument": instrument_code},
            ))
            continue

        periods = _periods(instrument["calibrations"], instrument["readings"])
        relevant = [p for p in periods
                    if any(max(leg["start"], p["from"]) < min(leg["end"], p["to"])
                           for leg in legs)]
        if not relevant:
            reasons.append(_reason(
                "record_does_not_cover_box", "evidence_gap",
                "no instrument period covers this consignment's boxes",
                {"instrument": instrument_code,
                 "boxes": sorted(leg["box"] for leg in legs)},
            ))
            continue

        for leg in legs:
            status = _record_coverage(leg, relevant)
            if status == "missing":
                reasons.append(_reason(
                    "record_does_not_cover_box", "evidence_gap",
                    "instrument record does not cover the box's whole journey",
                    {"instrument": instrument_code, "box": leg["box"],
                     "box_window": [leg["start"], leg["end"]]},
                ))
            elif status == "partial":
                reasons.append(_reason(
                    "record_coverage_offset_dependent", "offset_uncertain",
                    "whether the record covers the box depends on the "
                    "admissible clock offset",
                    {"instrument": instrument_code, "box": leg["box"],
                     "box_window": [leg["start"], leg["end"]]},
                ))

        record, extra = analyse_instrument(relevant, legs, threshold)
        if record is not None:
            exposures.append(record)
        reasons.extend(extra)

    reasons = _dedupe(reasons)
    outcome = classify(reasons)

    if not exposures and not any(
            r["category"] in ("contradiction", "evidence_gap") for r in reasons):
        notes.append({"code": "no_temperature_evidence",
                      "message": "no instrument period produced exposure data"})

    return {
        "outcome": outcome,
        "reasons": reasons,
        "segments": [{"box": seg["box"], "instrument": seg["instrument"],
                      "start": seg["start"], "end": seg["end"],
                      "temp_min_c": seg["low"], "temp_max_c": seg["high"]}
                     for seg in segments],
        "coverage": coverage,
        "exposure": exposures,
        "notes": notes,
    }


def _dedupe(reasons):
    seen = set()
    out = []
    for reason in reasons:
        key = (reason["code"], repr(reason.get("details")))
        if key in seen:
            continue
        seen.add(key)
        out.append(reason)
    return out


def classify(reasons: List[dict]) -> str:
    """Rule order: contradictions, evidence gaps, uncertain outcomes, then a
    guaranteed breach, otherwise exempt."""
    if not reasons:
        return EXEMPT
    categories = {r["category"] for r in reasons}
    if "contradiction" in categories:
        return MANUAL
    if "evidence_gap" in categories:
        return MANUAL
    if "offset_uncertain" in categories:
        return MANUAL
    if "rule_violation" in categories:
        return CLAIM
    return MANUAL


def summarize(reasons: List[dict]) -> Dict[str, List[str]]:
    summary: Dict[str, List[str]] = {}
    for reason in reasons:
        summary.setdefault(reason["category"], []).append(reason["code"])
    return {key: sorted(set(values)) for key, values in summary.items()}
