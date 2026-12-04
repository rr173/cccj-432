"""Supplementary tests: multi-period common offsets and odd timelines."""

import os
import sys

PROJECT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT not in sys.path:
    sys.path.insert(0, PROJECT)

from coldchain.engine import (CLAIM, EXEMPT, MANUAL, analyse_instrument,
                              classify, derive)
from coldchain.engine import _record_coverage

T0 = 1767225600


def leg(box, start, end, instrument="D", low=-2.0, high=8.0):
    return {"box": box, "instrument": instrument, "start": start, "end": end,
            "low": low, "high": high}


def reading(t, c):
    return {"device_time": t, "celsius": c}


def period(start, end, offset=0, bound=0, readings=(), revision=1):
    return {"from": start, "to": end, "offset": offset, "bound": bound,
            "revision": revision, "readings": list(readings)}


def test_two_periods_each_own_common_offset():
    """Periods must not be forced to share one offset; but within each
    period the offset is common to all boxes."""
    legs = [leg("A", T0, T0 + 1000), leg("B", T0 + 1000, T0 + 2000)]
    # Period 1 covers box A only with a hot run of 400 s.
    p1 = period(T0, T0 + 1000, offset=0, bound=0,
                readings=[reading(T0 + 100, 12.0), reading(T0 + 500, 4.0)])
    # Period 2 covers box B with a hot run of 400 s.
    p2 = period(T0 + 1000, T0 + 2000, offset=0, bound=0,
                readings=[reading(T0 + 1100, 12.0), reading(T0 + 1500, 4.0)])
    record, reasons = analyse_instrument([p1, p2], legs, threshold=300)
    assert record["guaranteed_breach"] is True
    assert any(r["code"] == "over_temperature_threshold" for r in reasons)


def test_period_offset_does_not_leak_into_next_period():
    """A reading at the tail of a period must use that period's offset."""
    legs = [leg("A", T0, T0 + 2000)]
    p1 = period(T0, T0 + 1000, offset=0, bound=0,
                readings=[reading(T0 + 700, 12.0)])
    p2 = period(T0 + 1000, T0 + 2000, offset=100, bound=0,
                readings=[reading(T0 + 1000, 4.0), reading(T0 + 1400, 4.0)])
    # The hot reading at 700 belongs to p1 (offset 0) and ends at the next
    # reading at device 1000, which is corrected by p2's offset 100, so the
    # exposure is [700, 1100) = 400 s.
    record, reasons = analyse_instrument([p1, p2], legs, threshold=300)
    assert record["per_box"]["A"]["guaranteed_run_seconds"] == 400


def test_multiple_offsets_combinations_are_all_considered():
    legs = [leg("A", T0, T0 + 1000)]
    p1 = period(T0, T0 + 1000, offset=0, bound=10,
                readings=[reading(T0 + 100, 12.0), reading(T0 + 400, 4.0)])
    record, reasons = analyse_instrument([p1], legs, threshold=300)
    # [100, 400) inside a 1000 s box is 300 s for every offset, so this is a
    # guaranteed breach; the offset does move it but not the length.
    assert record["possible_breach"] is True
    assert record["guaranteed_breach"] is True
    assert record["offset_dependent_outcome"] is False


def test_record_coverage():
    legs = [leg("A", T0, T0 + 1000)]
    covered = [period(T0 - 100, T0 + 2000, offset=0, bound=0,
                      readings=[reading(T0 - 90, 4.0), reading(T0 + 1000, 4.0)])]
    assert _record_coverage(legs[0], covered) in ("covered", "partial")
    missing = [period(T0 + 100, T0 + 900, offset=0, bound=0,
                      readings=[reading(T0 + 100, 4.0), reading(T0 + 800, 4.0)])]
    assert _record_coverage(legs[0], missing) == "missing"


def test_constant_values_are_per_reading_interval():
    """The value of a reading applies to [reading, next reading)."""
    legs = [leg("A", T0, T0 + 1000)]
    p = period(T0, T0 + 1000, offset=0, bound=0,
               readings=[reading(T0, 4.0), reading(T0 + 200, 12.0),
                         reading(T0 + 500, 12.0), reading(T0 + 800, 4.0)])
    record, _ = analyse_instrument([p], legs, threshold=300)
    # 200..500 is hot (300 s) and 500..800 is hot (300 s): touching runs
    # merge into 200..800 = 600 s.
    assert record["per_box"]["A"]["guaranteed_run_seconds"] == 600


def test_guaranteed_offsets_reported():
    legs = [leg("A", T0, T0 + 1000)]
    p = period(T0, T0 + 1000, offset=-30, bound=5,
               readings=[reading(T0 - 30 + 100, 12.0),
                         reading(T0 - 30 + 500, 4.0)])
    record, _ = analyse_instrument([p], legs, threshold=300)
    assert record["guaranteed_offsets"] == [-35]
    assert record["possible_offsets"] == [-35]
