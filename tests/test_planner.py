"""Pure planner tests: no HTTP, no database."""

import os
import sys

PROJECT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT not in sys.path:
    sys.path.insert(0, PROJECT)

from coldchain import planner


def trip(code, origin, dest, depart, arrive, temp=4.0, capacity=1, used=0,
         accepting=True, trip_id=None):
    return {"id": trip_id or abs(hash(code)) % 10000, "code": code,
            "origin": origin, "dest": dest, "depart": depart, "arrive": arrive,
            "temp_c": temp, "capacity": capacity, "used": used,
            "accepting": accepting}


def box(key, origin="S1", ready=0, anchor=None, low=-2.0, high=8.0):
    return {"key": key, "origin": origin, "ready": ready, "anchor": anchor,
            "temp_min": low, "temp_max": high}


HUB = {"HUB", "DEST"}


def paths(origin, ready, anchor, destination, latest, low, high, trips):
    return planner.enumerate_paths(origin, ready, anchor, destination, latest,
                                   low, high, trips, HUB)


def test_single_hub_corridor():
    trips = [trip("T1", "S1", "HUB", 10, 20), trip("T2", "HUB", "DEST", 20, 30)]
    found = planner.solve([box("B1")], trips, "DEST", 60, path_enumerator=paths)
    assert [t["code"] for t in found["B1"]] == ["T1", "T2"]


def test_wait_limit_is_two_slots_from_arrival():
    trips = [trip("T1", "S1", "HUB", 10, 20), trip("T2", "HUB", "DEST", 23, 30)]
    assert planner.solve([box("B1")], trips, "DEST", 60, path_enumerator=paths) is None
    trips[1] = trip("T2", "HUB", "DEST", 22, 30)
    assert planner.solve([box("B1")], trips, "DEST", 60, path_enumerator=paths)


def test_same_slot_change_is_allowed():
    trips = [trip("T1", "S1", "HUB", 10, 20), trip("T2", "HUB", "DEST", 20, 30)]
    assert planner.solve([box("B1")], trips, "DEST", 60, path_enumerator=paths)


def test_deadline_and_earliest_slot():
    trips = [trip("T1", "S1", "DEST", 10, 20)]
    assert planner.solve([box("B1", ready=11)], trips, "DEST", 60,
                         path_enumerator=paths) is None
    assert planner.solve([box("B1", ready=0)], trips, "DEST", 19,
                         path_enumerator=paths) is None
    assert planner.solve([box("B1")], trips, "DEST", 20,
                         path_enumerator=paths)


def test_cold_zone_and_capacity_together():
    trips = [trip("WARM", "S1", "DEST", 10, 20, temp=4.0, capacity=1),
             trip("COLD", "S1", "DEST", 10, 20, temp=-20.0, capacity=1)]
    boxes = [box("AMB", low=0.0, high=10.0), box("FRZ", low=-30.0, high=-18.0)]
    found = planner.solve(boxes, trips, "DEST", 60, path_enumerator=paths)
    assert found["AMB"][0]["code"] == "WARM"
    assert found["FRZ"][0]["code"] == "COLD"


def test_existing_usage_blocks_commitment():
    trips = [trip("T1", "S1", "DEST", 10, 20, capacity=2, used=1)]
    boxes = [box("B1"), box("B2")]
    assert planner.solve(boxes, trips, "DEST", 60, path_enumerator=paths) is None
    trips[0]["used"] = 0
    assert planner.solve(boxes, trips, "DEST", 60, path_enumerator=paths)


def test_transfer_station_requires_cold_room():
    trips = [trip("T1", "S1", "COLDISH", 10, 20), trip("T2", "COLDISH", "DEST", 20, 30)]

    def limited(origin, ready, anchor, destination, latest, low, high, trips):
        return planner.enumerate_paths(origin, ready, anchor, destination, latest,
                                       low, high, trips, {"DEST"})

    assert planner.solve([box("B1")], trips, "DEST", 60,
                         path_enumerator=limited) is None


def test_negative_wait_anchor_blocks_non_cold_start():
    assert planner.enumerate_paths("S1", 0, 15, "DEST", 60, -2, 8, [], HUB) == []


def test_more_than_eight_boxes_is_an_error():
    trips = [trip("T1", "S1", "DEST", 10, 20, capacity=9)]
    boxes = [box(f"B{i}") for i in range(9)]
    assert planner.solve(boxes, trips, "DEST", 60,
                         path_enumerator=paths) == {"error": "too_many_boxes"}


def test_candidate_trip_cap_is_enforced():
    trips = [trip(f"T{i}", "S1", "DEST", 10, 20, capacity=2, trip_id=i)
             for i in range(25)]
    boxes = [box("B1")]
    assert planner.solve(boxes, trips, "DEST", 60,
                         path_enumerator=paths) == {
        "error": "too_many_candidate_trips"}
