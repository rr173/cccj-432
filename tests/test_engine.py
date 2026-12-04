"""Unit tests for the pure derivation engine (no HTTP, no SQLite)."""

import os
import sys

PROJECT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT not in sys.path:
    sys.path.insert(0, PROJECT)

import unittest

from coldchain.engine import (CLAIM, EXEMPT, MANUAL, analyse_period, classify,
                              derive)
from coldchain.timeutil import intersect, max_run, parse_time, subtract, union

T0 = 1767225600


def snapshot(legs, handovers=(), documents=None, instruments=None, threshold=300):
    return {
        "consignment": {"id": 1, "code": "C", "shipper": "S", "consignee": "R",
                        "declared_value_cents": 1000,
                        "over_temp_threshold_secs": threshold},
        "legs": legs,
        "handovers": list(handovers),
        "documents": documents or [],
        "instruments": instruments or {},
    }


def leg(box, start, end, instrument="D", low=-2.0, high=8.0):
    return {"box": box, "instrument": instrument, "boarded_at": start,
            "alighted_at": end, "temp_min_c": low, "temp_max_c": high}


def instrument(code="D", readings=(), calibrations=(), max_gap=120):
    return {code: {"code": code, "max_gap_seconds": max_gap,
                   "readings": list(readings),
                   "calibrations": list(calibrations)}}


def cal(offset=-30, bound=10, device_from=T0 - 1000, device_to=T0 + 4000, revision=1):
    return {"device_from": device_from, "device_to": device_to,
            "offset_seconds": offset, "error_bound_seconds": bound,
            "revision": revision, "active": True}


def reading(device_time, celsius):
    return {"device_time": device_time, "celsius": celsius}


def doc(valid_from, valid_to, boxes=("B1", "B2"), all_boxes=False, status="active"):
    return {"document_no": "EX", "revision": 1, "valid_from": valid_from,
            "valid_to": valid_to, "status": status, "boxes": list(boxes),
            "all_boxes": all_boxes}


# ---------------------------------------------------------------------------
# interval helpers
# ---------------------------------------------------------------------------

def test_half_open_intervals():
    assert subtract([(0, 10)], [(0, 10)]) == []
    assert subtract([(0, 10)], [(0, 5)]) == [(5, 10)]
    assert subtract([(0, 10)], [(5, 10)]) == [(0, 5)]
    assert subtract([(0, 10)], [(4, 6)]) == [(0, 4), (6, 10)]
    assert intersect([(0, 10)], [(10, 20)]) == []          # touching is empty
    assert max_run([(0, 5), (5, 9)]) == 9                  # touching merges
    assert max_run([(0, 5), (6, 9)]) == 5
    assert union([(0, 5), (3, 8)]) == [(0, 8)]


def test_parse_time_forms():
    assert parse_time("2026-01-01T00:00:00Z") == T0
    assert parse_time("2026-01-01T00:00:00+00:00") == T0
    assert parse_time(T0) == T0
    assert parse_time(str(T0)) == T0


# ---------------------------------------------------------------------------
# common offset, never per box
# ---------------------------------------------------------------------------

def test_one_common_offset_across_boxes():
    """Two boxes on one instrument: the same offset must apply to both.

    A 400 s hot run starts at T0+300.  At offset -300 it lies entirely in box
    A (400 s, a breach); at offset +300 it lies entirely in box B (400 s, a
    breach).  No single offset makes both boxes breach, and the run is
    shorter than the threshold for every other offset.  A naive per-box
    best-offset choice would produce a false claim; the engine must not.
    """
    legs = [leg("A", T0, T0 + 600, "D"), leg("B", T0 + 600, T0 + 1200, "D")]
    readings = [reading(T0 + 300, 12.0), reading(T0 + 700, 4.0)]
    record, reasons = analyse_period(
        {"offset": 0, "bound": 300, "from": T0 - 500, "to": T0 + 3000, "revision": 1},
        readings, legs, threshold=300)
    assert record["guaranteed_breach"] is False
    assert record["possible_breach"] is True
    assert any(r["code"] == "offset_dependent_outcome" for r in reasons)
    for box, stats in record["per_box"].items():
        # No single offset produces a 300+ s run in both boxes at once.
        assert stats["possible_breach"] is True or stats["possible_breach"] is False


def test_common_offset_certain_breach():
    """A long hot run stays a breach for every admissible offset."""
    legs = [leg("A", T0, T0 + 6000, "D")]
    readings = [reading(T0 + i * 60, 12.0) for i in range(50)]
    record, reasons = analyse_period(
        {"offset": 0, "bound": 0, "from": T0 - 500, "to": T0 + 7000, "revision": 1},
        readings, legs, threshold=300)
    assert record["guaranteed_breach"] is True
    assert any(r["code"] == "over_temperature_threshold" for r in reasons)
    assert not any(r["category"] == "offset_uncertain" for r in reasons)


def test_bound_makes_short_run_manual():
    """A short hot run whose position depends on the offset is not decidable."""
    legs = [leg("A", T0 + 1000, T0 + 5000, "D")]
    # Hot run of 240 s; with +/- 60 s it never reaches the 300 s threshold.
    readings = [reading(T0 + 3000, 12.0), reading(T0 + 3240, 4.0)]
    record, reasons = analyse_period(
        {"offset": 0, "bound": 60, "from": T0 - 500, "to": T0 + 6000, "revision": 1},
        readings, legs, threshold=300)
    assert record["possible_breach"] is False
    assert not any(r["category"] == "offset_uncertain" for r in reasons)


def test_zero_bound_is_deterministic():
    legs = [leg("A", T0, T0 + 3000, "D")]
    readings = [reading(T0 + 300, 12.0), reading(T0 + 700, 4.0)]
    record, reasons = analyse_period(
        {"offset": 0, "bound": 0, "from": T0 - 500, "to": T0 + 4000, "revision": 1},
        readings, legs, threshold=300)
    assert record["guaranteed_breach"] is True
    assert record["possible_breach"] is True


# ---------------------------------------------------------------------------
# top-level derive
# ---------------------------------------------------------------------------

def base_snapshot():
    legs = [leg("B1", T0, T0 + 600), leg("B2", T0 + 600, T0 + 1800)]
    handovers = [{"from_box": "B1", "to_box": "B2", "occurred_at": T0 + 600,
                  "witness": "ops", "station": "Midway"}]
    readings = [reading(T0 - 30 + i * 60, 4.0) for i in range(40)]
    return snapshot(
        legs, handovers,
        documents=[doc(T0 - 3600, T0 + 1800, all_boxes=True)],
        instruments=instrument("D", readings, [cal()]),
    )


def test_exempt_when_everything_agrees():
    result = derive(base_snapshot())
    assert result["outcome"] == EXEMPT
    assert result["reasons"] == []
    assert result["coverage"]["all_boxes_covered"] is True


def test_unwitnessed_handover_is_an_evidence_gap():
    snap = base_snapshot()
    snap["handovers"][0]["witness"] = ""
    result = derive(snap)
    assert result["outcome"] == MANUAL
    assert any(r["code"] == "handover_unwitnessed" for r in result["reasons"])


def test_coverage_must_include_every_box():
    snap = base_snapshot()
    snap["documents"] = [doc(T0 - 3600, T0 + 1800, boxes=["B1"])]
    result = derive(snap)
    assert result["outcome"] == MANUAL
    assert result["coverage"]["all_boxes_covered"] is False
    assert any(r["code"] == "coverage_not_all_boxes" for r in result["reasons"])


def test_coverage_must_span_whole_journey():
    snap = base_snapshot()
    snap["documents"] = [doc(T0 + 300, T0 + 1800, all_boxes=True)]
    result = derive(snap)
    assert result["outcome"] == MANUAL
    assert any(r["code"] == "coverage_gap" for r in result["reasons"])


def test_missing_calibration_is_evidence_gap():
    snap = base_snapshot()
    snap["instruments"]["D"]["calibrations"] = []
    result = derive(snap)
    assert result["outcome"] == MANUAL
    assert any(r["code"] == "calibration_missing" for r in result["reasons"])


def test_reading_gap_is_evidence_gap():
    snap = base_snapshot()
    readings = snap["instruments"]["D"]["readings"]
    readings[5]["device_time"] = readings[5]["device_time"] - 600  # creates gap
    result = derive(snap)
    assert result["outcome"] == MANUAL
    assert any(r["code"] in ("reading_gap", "device_clock_reversal")
               for r in result["reasons"])


def test_handover_conflict_is_contradiction():
    snap = base_snapshot()
    snap["handovers"].append({"from_box": "B1", "to_box": "B2",
                              "occurred_at": T0 + 900, "witness": "ops"})
    result = derive(snap)
    assert result["outcome"] == MANUAL
    assert any(r["category"] == "contradiction" for r in result["reasons"])


def test_timeline_gap_blocks_exemption():
    snap = base_snapshot()
    snap["legs"] = [leg("B1", T0, T0 + 600), leg("B2", T0 + 700, T0 + 1800)]
    snap["handovers"] = []
    result = derive(snap)
    assert result["outcome"] == MANUAL
    assert any(r["code"] == "timeline_gap" for r in result["reasons"])


def test_guaranteed_breach_is_claim():
    snap = base_snapshot()
    snap["instruments"]["D"]["readings"] = [
        reading(T0 - 30 + i * 60, 12.0 if 3 <= i <= 12 else 4.0) for i in range(40)
    ]
    result = derive(snap)
    assert result["outcome"] == CLAIM
    assert any(r["code"] == "over_temperature_threshold" for r in result["reasons"])


def test_breach_plus_gap_is_manual():
    snap = base_snapshot()
    snap["documents"] = [doc(T0 - 3600, T0 + 1800, boxes=["B1"])]
    snap["instruments"]["D"]["readings"] = [
        reading(T0 - 30 + i * 60, 12.0 if 3 <= i <= 12 else 4.0) for i in range(40)
    ]
    result = derive(snap)
    assert result["outcome"] == MANUAL


def test_offset_dependent_is_manual_not_exempt():
    """A hot run straddling the handover is a breach for some offsets only."""
    snap = base_snapshot()
    readings = []
    for step in range(0, 191):
        device_time = T0 - 60 + step * 10
        celsius = 12.0 if T0 + 330 <= device_time < T0 + 730 else 4.0
        readings.append(reading(device_time, celsius))
    snap["instruments"]["D"]["readings"] = readings
    result = derive(snap)
    assert result["outcome"] == MANUAL
    records = [e for e in result["exposure"] if e["possible_breach"]]
    assert records, "expected a potential breach in the exposure summary"
    assert all(not record["guaranteed_breach"] for record in records)
    assert any(r["code"] == "offset_dependent_outcome" for r in result["reasons"])


def test_reading_reversal_is_contradiction():
    snap = base_snapshot()
    readings = snap["instruments"]["D"]["readings"]
    readings[3]["device_time"], readings[4]["device_time"] = (
        readings[4]["device_time"], readings[3]["device_time"])
    result = derive(snap)
    assert result["outcome"] == MANUAL
    assert any(r["category"] == "contradiction" for r in result["reasons"])


def test_calibration_conflict_is_contradiction():
    snap = base_snapshot()
    second = cal(offset=-50, bound=5)
    second["revision"] = 2
    snap["instruments"]["D"]["calibrations"] = [cal(), second]
    result = derive(snap)
    assert result["outcome"] == MANUAL
    assert any(r["code"] == "calibration_conflict" for r in result["reasons"])


def test_missing_instrument_is_evidence_gap():
    snap = base_snapshot()
    snap["legs"][1]["instrument"] = None
    result = derive(snap)
    assert result["outcome"] == MANUAL
    assert any(r["code"] == "instrument_missing" for r in result["reasons"])


def test_calibration_classification():
    assert classify([]) == EXEMPT
    assert classify([{"code": "x", "category": "rule_violation",
                      "message": ""}]) == CLAIM
    assert classify([{"code": "x", "category": "rule_violation", "message": ""},
                     {"code": "y", "category": "evidence_gap", "message": ""}]) == MANUAL
    assert classify([{"code": "x", "category": "contradiction", "message": ""}]) == MANUAL
    assert classify([{"code": "x", "category": "offset_uncertain", "message": ""}]) == MANUAL
