"""Pure emergency-transfer planner (no IO).

A rescue order gives, for every physical box, a station where it currently is,
the earliest slot at which it may be dispatched, and the closed cold zone its
registered temperatures must satisfy.  Trips are fixed-slot services with an
origin, a destination, a fixed compartment temperature and a number of box
slots.

Rules implemented here:

* legs only connect at the *same* station; an onward trip may leave at the
  same slot it arrives (``depart >= arrive``);
* every leg's compartment temperature must lie inside the box's closed zone;
* a box may wait at a transfer station for at most two slots, measured from
  the slot at which it reached that station (the scheduled arrival slot of the
  trip it rode); boxes still at their order origin are only bound by their
  earliest dispatch slot;
* the destination must be reached no later than the order's ``latest_slot``;
* one box occupies one slot, and capacity already committed on a trip (by any
  order, and by earlier legs of this plan) cannot be exceeded.

``solve`` returns one complete assignment for all boxes, or ``None`` when no
simultaneous assignment exists.  The search is deterministic: candidate paths
are tried in (arrival slot, leg count, trip code) order.
"""

from __future__ import annotations

MAX_BOXES = 8
MAX_CANDIDATE_TRIPS = 24
MAX_LEGS = 16
PATH_CAP = 400
SEARCH_BUDGET = 400000
MAX_WAIT_SLOTS = 2


def _path_key(path):
    return (path[-1]["arrive"], len(path), tuple(t["code"] for t in path))


def enumerate_paths(start_station, ready_slot, wait_anchor, destination,
                    latest_slot, temp_min, temp_max, trips, transferable):
    """All simple station-paths from ``start_station`` to ``destination``.

    ``wait_anchor`` is ``None`` at an order origin (no transfer-wait limit) or
    the slot at which the box reached ``start_station``.  ``transferable`` is
    the set of station codes that have an emergency cold room; only those may
    be used as transfer points (and a box already waiting at one must be at
    such a station).
    """
    if wait_anchor is not None and start_station not in transferable:
        return []
    outgoing = {}
    for trip in trips:
        if trip["accepting"]:
            outgoing.setdefault(trip["origin"], []).append(trip)
    for station in outgoing:
        outgoing[station].sort(key=lambda t: (t["depart"], t["code"]))

    results = []
    stack = [(start_station, ready_slot, wait_anchor, [], frozenset())]
    while stack and len(results) < PATH_CAP:
        station, ready, anchor, path, seen = stack.pop()
        if len(path) >= MAX_LEGS:
            continue
        for trip in outgoing.get(station, ()):
            earliest = ready
            if anchor is not None:
                earliest = max(earliest, anchor)
                if trip["depart"] - anchor > MAX_WAIT_SLOTS:
                    continue
            if trip["depart"] < earliest:
                continue
            if trip["arrive"] > latest_slot:
                continue
            if not (temp_min <= trip["temp_c"] <= temp_max):
                continue
            if trip["dest"] in seen:
                continue
            extended = path + [trip]
            if trip["dest"] == destination:
                results.append(extended)
                continue
            if trip["dest"] not in transferable:
                continue
            stack.append((trip["dest"], 0, trip["arrive"], extended,
                          seen | {trip["dest"]}))
    results.sort(key=_path_key)
    return results


class _Assignment:
    def __init__(self, trips):
        self.remaining = {trip["id"]: int(trip["capacity"]) - int(trip["used"])
                          for trip in trips}
        self.budget = SEARCH_BUDGET

    def total_capacity(self, path):
        """Capacity still needed per trip for a whole path."""
        needed = {}
        for trip in path:
            needed[trip["id"]] = needed.get(trip["id"], 0) + 1
        return needed


def _search(plans, box_order, index, assignment, chosen):
    if index == len(box_order):
        return dict(chosen)
    if assignment.budget <= 0:
        return None
    box = box_order[index]
    for path in plans[box]:
        assignment.budget -= 1
        needed = assignment.total_capacity(path)
        if any(assignment.remaining[trip_id] < count
               for trip_id, count in needed.items()):
            continue
        for trip_id, count in needed.items():
            assignment.remaining[trip_id] -= count
        chosen[box] = path
        found = _search(plans, box_order, index + 1, assignment, chosen)
        if found is not None:
            return found
        chosen.pop(box, None)
        for trip_id, count in needed.items():
            assignment.remaining[trip_id] += count
        if assignment.budget <= 0:
            return None
    return None


def solve(boxes, trips, destination, latest_slot,
          path_enumerator=enumerate_paths):
    """Return ``{box_key: [trip, ...]}`` covering every box, or ``None``.

    ``boxes`` entries must carry ``key``, ``origin``, ``ready``, ``anchor``,
    ``temp_min`` and ``temp_max``.  ``trips`` entries must carry ``id``,
    ``code``, ``origin``, ``dest``, ``depart``, ``arrive``, ``temp_c``,
    ``capacity``, ``used`` and ``accepting``.
    """
    if len(boxes) > MAX_BOXES:
        return {"error": "too_many_boxes"}
    if len(trips) > MAX_CANDIDATE_TRIPS:
        return {"error": "too_many_candidate_trips"}
    plans = {}
    for box in boxes:
        paths = path_enumerator(
            box["origin"], box["ready"], box["anchor"], destination,
            latest_slot, box["temp_min"], box["temp_max"], trips,
        )
        if not paths:
            return None
        plans[box["key"]] = paths
        if len(plans[box["key"]]) > PATH_CAP:
            plans[box["key"]] = plans[box["key"]][:PATH_CAP]

    # Boxes with the fewest options are placed first; ties are broken by key
    # so the outcome does not depend on dictionary iteration order.
    order = sorted((box["key"] for box in boxes),
                   key=lambda key: (len(plans[key]), key))
    assignment = _Assignment(trips)
    found = _search(plans, order, 0, assignment, {})
    if found is None:
        return None
    return found
