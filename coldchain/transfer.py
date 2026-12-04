"""Business operations for emergency transfer of physical boxes.

All writes are single SQLite immediate transactions, so concurrent
book / stop / reroute / load / arrival calls are serialised: a reader only ever
observes the state after a complete operation, and a trip's slots are never
over-sold.  Successful writes are additionally recorded under a caller
supplied ``op_id`` (``operations`` table), making retries after a restart
return the first result instead of applying the operation twice.
"""

from __future__ import annotations

import hashlib
import json
from typing import Optional

from . import db as dbm
from . import planner
from .errors import ApiError
from .service import _body, _float, _int, _iso, _text, _time

MAX_ORDER_BOXES = planner.MAX_BOXES
MAX_CANDIDATE_TRIPS = planner.MAX_CANDIDATE_TRIPS
LOADED, RESERVED, ARRIVED, RELEASED = "loaded", "reserved", "arrived", "released"


# ---------------------------------------------------------------------------
# idempotency
# ---------------------------------------------------------------------------

def _canonical(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _request_hash(kind: str, scope, body) -> str:
    return hashlib.sha256(_canonical([kind, scope, body]).encode()).hexdigest()


def _require_op(body: dict) -> str:
    op_id = _text(body, "op_id")
    if len(op_id) > 200:
        raise ApiError("invalid_field", "op_id is too long", 400, {"field": "op_id"})
    return op_id


def _begin(conn, saved: dict, op_id: str, kind: str, scope, body):
    """Open a write transaction; return the stored reply for a replayed op."""
    conn.execute("BEGIN IMMEDIATE")
    saved["active"] = True
    request_hash = _request_hash(kind, scope, body)
    row = conn.execute("SELECT * FROM operations WHERE op_id=?",
                       (op_id,)).fetchone()
    if row is not None:
        conn.execute("ROLLBACK")
        saved["active"] = False
        if row["request_hash"] == request_hash:
            return int(row["status_code"]), json.loads(row["response_json"])
        raise ApiError("op_id_conflict",
                       "operation id was already used with different content", 409,
                       {"op_id": op_id})
    return None


def _finish(conn, saved: dict, op_id: str, kind: str, scope, body, status, payload,
            at: Optional[int]):
    conn.execute(
        "INSERT INTO operations(op_id, kind, request_hash, status_code, "
        "response_json, created_at) VALUES (?,?,?,?,?,?)",
        (op_id, kind, _request_hash(kind, scope, body), status,
         _canonical(payload), at),
    )
    conn.execute("COMMIT")
    saved["active"] = False


def _abort(conn, saved: dict, exc: Exception):
    if saved.get("active"):
        conn.execute("ROLLBACK")
        saved["active"] = False
    raise exc


# ---------------------------------------------------------------------------
# stations, trips, cold zones
# ---------------------------------------------------------------------------

def create_station(conn, body):
    body = _body(body)
    code = _text(body, "code")
    name = _text(body, "name", required=False)
    cold_room = bool(body.get("cold_room", False))
    with dbm.transaction(conn):
        if conn.execute("SELECT 1 FROM stations WHERE code=?", (code,)).fetchone():
            raise ApiError("conflict", f"station {code!r} already exists", 409)
        at = dbm.next_clock(conn)
        conn.execute(
            "INSERT INTO stations(code, name, cold_room, created_at) VALUES (?,?,?,?)",
            (code, name, 1 if cold_room else 0, at),
        )
    return station_view(conn, code)


def create_trip(conn, body):
    body = _body(body)
    code = _text(body, "code")
    origin = dbm.require_station(conn, body.get("origin"))
    dest = dbm.require_station(conn, body.get("destination"))
    depart = _int(body, "depart_slot")
    arrive = _int(body, "arrive_slot")
    temp = _float(body, "temp_c")
    capacity = _int(body, "capacity", minimum=1)
    if arrive <= depart:
        raise ApiError("invalid_interval", "arrive_slot must be after depart_slot", 400)
    if origin["code"] == dest["code"]:
        raise ApiError("invalid_route", "origin and destination stations must differ",
                       400)
    with dbm.transaction(conn):
        if conn.execute("SELECT 1 FROM trips WHERE code=?", (code,)).fetchone():
            raise ApiError("conflict", f"trip {code!r} already exists", 409)
        at = dbm.next_clock(conn)
        conn.execute(
            "INSERT INTO trips(code, origin_station_id, dest_station_id, depart_slot, "
            "arrive_slot, temp_c, capacity, accepting, created_at) "
            "VALUES (?,?,?,?,?,?,?,1,?)",
            (code, origin["id"], dest["id"], depart, arrive, temp, capacity, at),
        )
    return trip_view(conn, code)


def set_cold_zone(conn, box_code, body):
    """Register (or correct) the box's closed cold zone."""
    box = dbm.require_box(conn, box_code)
    body = _body(body)
    temp_min = _float(body, "temp_min_c")
    temp_max = _float(body, "temp_max_c")
    if temp_min > temp_max:
        raise ApiError("invalid_range", "temp_min_c must not exceed temp_max_c", 400)
    with dbm.transaction(conn):
        at = dbm.next_clock(conn)
        conn.execute(
            "INSERT INTO box_cold_zones(box_id, temp_min_c, temp_max_c, recorded_at) "
            "VALUES (?,?,?,?) ON CONFLICT(box_id) DO UPDATE SET "
            "temp_min_c=excluded.temp_min_c, temp_max_c=excluded.temp_max_c, "
            "recorded_at=excluded.recorded_at",
            (box["id"], temp_min, temp_max, at),
        )
    return box_cold_zone_view(conn, box["id"])


# ---------------------------------------------------------------------------
# booking a rescue order
# ---------------------------------------------------------------------------

def _transferable_stations(conn):
    return {row["code"] for row in conn.execute(
        "SELECT code FROM stations WHERE cold_room=1").fetchall()}


def _candidate_trips(conn):
    rows = conn.execute(
        "SELECT t.*, o.code AS origin_code, d.code AS dest_code, "
        "(SELECT COUNT(*) FROM transfer_legs l WHERE l.trip_id=t.id "
        " AND l.status <> 'released') AS used "
        "FROM trips t JOIN stations o ON o.id=t.origin_station_id "
        "JOIN stations d ON d.id=t.dest_station_id "
        "WHERE t.accepting=1 ORDER BY t.depart_slot, t.code",
    ).fetchall()
    return [{
        "id": row["id"], "code": row["code"], "origin": row["origin_code"],
        "dest": row["dest_code"], "depart": row["depart_slot"],
        "arrive": row["arrive_slot"], "temp_c": row["temp_c"],
        "capacity": row["capacity"], "used": row["used"], "accepting": True,
    } for row in rows]


def _order_has_leg_on_trip(conn, trip_id, excluding_status):
    return conn.execute(
        "SELECT 1 FROM transfer_legs l JOIN rescue_order_boxes r "
        "ON r.id=l.rescue_order_box_id JOIN rescue_orders o ON o.id=r.rescue_order_id "
        "WHERE l.trip_id=? AND l.status=? AND o.status <> 'completed' LIMIT 1",
        (trip_id, excluding_status),
    ).fetchone() is not None


def _order_delivered(conn, order_id):
    rows = conn.execute(
        "SELECT r.id, EXISTS(SELECT 1 FROM transfer_legs l JOIN trips t ON t.id=l.trip_id "
        "WHERE l.rescue_order_box_id=r.id AND l.status='arrived' "
        "AND t.dest_station_id=o.destination_station_id) AS done "
        "FROM rescue_order_boxes r JOIN rescue_orders o ON o.id=r.rescue_order_id "
        "WHERE r.rescue_order_id=?", (order_id,)
    ).fetchall()
    return all(row["done"] for row in rows) if rows else False


def _refresh_order_status(conn, order_id):
    if _order_delivered(conn, order_id):
        conn.execute("UPDATE rescue_orders SET status='completed', updated_at=? "
                     "WHERE id=? AND status <> 'completed'",
                     (dbm.current_clock(conn), order_id))
        return "completed"
    return conn.execute("SELECT status FROM rescue_orders WHERE id=?",
                        (order_id,)).fetchone()["status"]


def _box_conflict_elsewhere(conn, box_id, order_id=None):
    row = conn.execute(
        "SELECT o.code FROM rescue_order_boxes r JOIN rescue_orders o "
        "ON o.id=r.rescue_order_id WHERE r.box_id=? AND o.status <> 'completed' "
        "AND (? IS NULL OR o.id <> ?) LIMIT 1",
        (box_id, order_id, order_id),
    ).fetchone()
    return row["code"] if row else None


def _station_id_to_code(conn, station_id):
    return conn.execute("SELECT code FROM stations WHERE id=?",
                        (station_id,)).fetchone()["code"]


def create_rescue_order(conn, body):
    body = _body(body)
    op_id = _require_op(body)
    saved = {}
    reply = _begin(conn, saved, op_id, "rescue_order.create", "rescue_orders", body)
    if reply is not None:
        return reply
    try:
        code = _text(body, "code")
        destination = dbm.require_station(conn, body.get("destination"))
        latest = _int(body, "latest_slot")
        raw_boxes = body.get("boxes")
        if not isinstance(raw_boxes, list) or not raw_boxes:
            raise ApiError("invalid_body", "boxes must be a non-empty list", 400)
        if len(raw_boxes) > MAX_ORDER_BOXES:
            raise ApiError("too_many_boxes",
                           f"at most {MAX_ORDER_BOXES} boxes per rescue order", 400,
                           {"max_boxes": MAX_ORDER_BOXES})
        if conn.execute("SELECT 1 FROM rescue_orders WHERE code=?",
                        (code,)).fetchone():
            raise ApiError("conflict", f"rescue order {code!r} already exists", 409)

        entries = []
        seen = set()
        for item in raw_boxes:
            item = _body(item)
            box = dbm.require_box(conn, item.get("box"))
            if box["code"] in seen:
                raise ApiError("duplicate_box",
                               f"box {box['code']!r} appears twice in the order", 400)
            seen.add(box["code"])
            origin = dbm.require_station(conn, item.get("origin"))
            earliest = _int(item, "earliest_slot")
            if origin["code"] == destination["code"]:
                raise ApiError("invalid_route",
                               "a box's origin station must differ from the "
                               "destination", 400, {"box": box["code"]})
            zone = conn.execute("SELECT * FROM box_cold_zones WHERE box_id=?",
                                (box["id"],)).fetchone()
            if zone is None:
                raise ApiError("missing_cold_zone",
                               f"box {box['code']!r} has no registered cold zone", 409,
                               {"box": box["code"]})
            other = _box_conflict_elsewhere(conn, box["id"])
            if other is not None:
                raise ApiError("box_in_use",
                               f"box {box['code']!r} is still open on rescue order "
                               f"{other!r}", 409, {"box": box["code"], "order": other})
            entries.append({"box": box, "origin": origin, "earliest": earliest,
                            "zone": zone})

        trips = _candidate_trips(conn)
        transferable = _transferable_stations(conn)
        plan_boxes = [{
            "key": entry["box"]["code"], "origin": entry["origin"]["code"],
            "ready": entry["earliest"], "anchor": None,
            "temp_min": entry["zone"]["temp_min_c"],
            "temp_max": entry["zone"]["temp_max_c"],
        } for entry in entries]
        solved = planner.solve(plan_boxes, trips, destination["code"], latest,
                               path_enumerator=_paths(transferable))
        if isinstance(solved, dict) and solved.get("error"):
            raise _scale_error(solved["error"])
        if solved is None:
            raise ApiError("no_feasible_route",
                           "no simultaneous route assignment exists for this order",
                           409, {"boxes": [b["key"] for b in plan_boxes]})

        at = dbm.next_clock(conn)
        cur = conn.execute(
            "INSERT INTO rescue_orders(code, destination_station_id, latest_slot, "
            "status, created_at, updated_at) VALUES (?,?,?,'booked',?,?)",
            (code, destination["id"], latest, at, at),
        )
        order_id = cur.lastrowid
        for entry in entries:
            cur = conn.execute(
                "INSERT INTO rescue_order_boxes(rescue_order_id, box_id, "
                "origin_station_id, earliest_slot) VALUES (?,?,?,?)",
                (order_id, entry["box"]["id"], entry["origin"]["id"],
                 entry["earliest"]),
            )
            rob_id = cur.lastrowid
            for seq, trip in enumerate(solved[entry["box"]["code"]], start=1):
                conn.execute(
                    "INSERT INTO transfer_legs(rescue_order_box_id, trip_id, seq, "
                    "status, created_at) VALUES (?,?,?, 'reserved', ?)",
                    (rob_id, trip["id"], seq, at),
                )
        _refresh_order_status(conn, order_id)
        payload = rescue_order_view(conn, order_id)
        _finish(conn, saved, op_id, "rescue_order.create", "rescue_orders", body,
                201, payload, at)
        return 201, payload
    except Exception as exc:  # noqa: BLE001 - rolled back and re-raised
        _abort(conn, saved, exc)


def _scale_error(code: str) -> ApiError:
    if code == "too_many_boxes":
        return ApiError(code, f"at most {MAX_ORDER_BOXES} boxes per arrangement", 400,
                        {"max_boxes": MAX_ORDER_BOXES})
    return ApiError(code, f"at most {MAX_CANDIDATE_TRIPS} candidate trips per "
                   "arrangement", 400, {"max_candidate_trips": MAX_CANDIDATE_TRIPS})


def _paths(transferable):
    def enumerate_paths(origin, ready, anchor, destination, latest,
                        temp_min, temp_max, trips):
        return planner.enumerate_paths(origin, ready, anchor, destination, latest,
                                       temp_min, temp_max, trips, transferable)
    return enumerate_paths


# ---------------------------------------------------------------------------
# stop accepting
# ---------------------------------------------------------------------------

def stop_accepting(conn, trip_code, body):
    body = _body(body)
    op_id = _require_op(body)
    saved = {}
    reply = _begin(conn, saved, op_id, "trip.stop_accepting", trip_code, body)
    if reply is not None:
        return reply
    try:
        trip = dbm.require_trip(conn, trip_code)
        if not trip["accepting"]:
            raise ApiError("conflict", "trip is already not accepting", 409,
                           {"trip": trip["code"]})
        at = dbm.next_clock(conn)
        conn.execute("UPDATE trips SET accepting=0 WHERE id=?", (trip["id"],))
        affected = [row["code"] for row in conn.execute(
            "SELECT DISTINCT o.code FROM rescue_orders o JOIN rescue_order_boxes r "
            "ON r.rescue_order_id=o.id JOIN transfer_legs l "
            "ON l.rescue_order_box_id=r.id WHERE l.trip_id=? AND l.status='reserved' "
            "AND o.status <> 'completed' ORDER BY o.code", (trip["id"],)).fetchall()]
        released = []
        if affected:
            # The whole remainder of an affected order is cancelled: every
            # unloaded reservation is released, loaded/arrived legs are kept.
            released = [row["id"] for row in conn.execute(
                "SELECT l.id FROM transfer_legs l JOIN rescue_order_boxes r "
                "ON r.id=l.rescue_order_box_id JOIN rescue_orders o "
                "ON o.id=r.rescue_order_id WHERE l.status='reserved' "
                "AND o.code IN (%s) ORDER BY l.id"
                % ",".join("?" for _ in affected), affected).fetchall()]
            conn.execute(
                "UPDATE transfer_legs SET status='released', released_at=? WHERE "
                "id IN (%s)" % ",".join("?" for _ in released),
                (at, *released),
            )
            conn.execute(
                "UPDATE rescue_orders SET status='pending_reroute', updated_at=? "
                "WHERE code IN (%s)" % ",".join("?" for _ in affected),
                (at, *affected),
            )
        conn.execute(
            "INSERT INTO events(at, kind, consignment_id, detail_json) "
            "VALUES (?, 'trip_stop_accepting', NULL, ?)",
            (at, json.dumps({"trip": trip["code"], "affected_orders": affected},
                            sort_keys=True)),
        )
        payload = {"trip": trip_view(conn, trip["id"]),
                   "reassigned_orders": affected, "released_legs": released}
        _finish(conn, saved, op_id, "trip.stop_accepting", trip_code, body, 200,
                payload, at)
        return 200, payload
    except Exception as exc:  # noqa: BLE001
        _abort(conn, saved, exc)


# ---------------------------------------------------------------------------
# loading and arrival
# ---------------------------------------------------------------------------

def _order_box_row(conn, order, box_code):
    box = dbm.require_box(conn, box_code)
    row = conn.execute(
        "SELECT r.* FROM rescue_order_boxes r JOIN rescue_orders o "
        "ON o.id=r.rescue_order_id WHERE r.rescue_order_id=? AND r.box_id=?",
        (order["id"], box["id"]),
    ).fetchone()
    if row is None:
        raise ApiError("not_found",
                       f"box {box['code']!r} is not in rescue order "
                       f"{order['code']!r}", 404)
    return box, row


def _legs(conn, rob_id):
    return conn.execute(
        "SELECT l.*, t.code AS trip_code, t.depart_slot, t.arrive_slot, "
        "o.code AS from_station, d.code AS to_station, t.accepting "
        "FROM transfer_legs l JOIN trips t ON t.id=l.trip_id "
        "JOIN stations o ON o.id=t.origin_station_id "
        "JOIN stations d ON d.id=t.dest_station_id "
        "WHERE l.rescue_order_box_id=? ORDER BY l.seq", (rob_id,)
    ).fetchall()


def _box_position(conn, order, rob):
    """Where a box is now, and the anchor for transfer-wait accounting."""
    origin = _station_id_to_code(conn, rob["origin_station_id"])
    legs = _legs(conn, rob["id"])
    arrived = [leg for leg in legs if leg["status"] == ARRIVED]
    loaded = [leg for leg in legs if leg["status"] == LOADED]
    if loaded:
        leg = loaded[0]
        return {"station": leg["to_station"], "kind": "in_transit",
                "anchor": leg["arrive_slot"], "leg": leg}
    if arrived:
        leg = arrived[-1]
        if leg["to_station"] == _station_id_to_code(conn, order["destination_station_id"]):
            return {"station": leg["to_station"], "kind": "delivered",
                    "anchor": leg["arrive_slot"], "leg": leg}
        return {"station": leg["to_station"], "kind": "transferred",
                "anchor": leg["arrive_slot"], "leg": leg}
    return {"station": origin, "kind": "origin", "anchor": None, "leg": None}


def _next_reserved(conn, rob_id):
    return conn.execute(
        "SELECT l.* FROM transfer_legs l WHERE l.rescue_order_box_id=? "
        "AND l.status='reserved' ORDER BY l.seq LIMIT 1", (rob_id,)
    ).fetchone()


def load_box(conn, order_code, box_code, body):
    body = _body(body)
    op_id = _require_op(body)
    scope = f"{order_code}/{box_code}"
    saved = {}
    reply = _begin(conn, saved, op_id, "box.load", scope, body)
    if reply is not None:
        return reply
    try:
        order = dbm.require_rescue_order(conn, order_code)
        box, rob = _order_box_row(conn, order, box_code)
        if order["status"] == "pending_reroute":
            raise ApiError("order_pending_reroute",
                           "the order is pending reassignment; submit a reroute "
                           "before loading boxes", 409, {"order": order["code"]})
        position = _box_position(conn, order, rob)
        if position["kind"] == "delivered":
            raise ApiError("already_delivered",
                           f"box {box['code']!r} has already reached the destination",
                           409)
        if position["kind"] == "in_transit":
            raise ApiError("awaiting_arrival",
                           "the in-transit leg must report arrival before the next "
                           "leg can be loaded", 409, {"box": box["code"]})
        leg = _next_reserved(conn, rob["id"])
        if leg is None:
            raise ApiError("no_next_leg",
                           f"box {box['code']!r} has no active onward reservation",
                           409, {"box": box["code"],
                                 "status": _order_status(conn, order["id"])})
        trip = dbm.require_trip(conn, leg["trip_id"])
        requested = _text(body, "trip", required=False)
        if requested is not None and requested != trip["code"]:
            raise ApiError("wrong_leg",
                           "loading may only fulfil the box's current next leg", 409,
                           {"expected_trip": trip["code"], "requested": requested})
        if not trip["accepting"]:
            raise ApiError("trip_not_accepting",
                           f"trip {trip['code']!r} has stopped accepting; the "
                           "reservation can no longer be loaded", 409,
                           {"trip": trip["code"]})
        expected_station = position["station"]
        actual_origin = _station_id_to_code(conn, trip["origin_station_id"])
        if actual_origin != expected_station:
            raise ApiError("wrong_station",
                           f"box {box['code']!r} is at {expected_station!r} but the "
                           f"leg departs from {actual_origin!r}", 409,
                           {"box": box["code"], "station": expected_station})
        at = dbm.next_clock(conn)
        conn.execute("UPDATE transfer_legs SET status='loaded', loaded_at=? WHERE id=?",
                     (at, leg["id"]))
        conn.execute(
            "INSERT INTO events(at, kind, consignment_id, detail_json) "
            "VALUES (?, 'box_loaded', NULL, ?)",
            (at, json.dumps({"order": order["code"], "box": box["code"],
                             "trip": trip["code"]}, sort_keys=True)),
        )
        payload = box_transfer_view(conn, box["id"])
        _finish(conn, saved, op_id, "box.load", scope, body, 200, payload, at)
        return 200, payload
    except Exception as exc:  # noqa: BLE001
        _abort(conn, saved, exc)


def report_arrival(conn, order_code, box_code, body):
    body = _body(body)
    op_id = _require_op(body)
    scope = f"{order_code}/{box_code}"
    saved = {}
    reply = _begin(conn, saved, op_id, "box.arrive", scope, body)
    if reply is not None:
        return reply
    try:
        order = dbm.require_rescue_order(conn, order_code)
        box, rob = _order_box_row(conn, order, box_code)
        loaded = [leg for leg in _legs(conn, rob["id"]) if leg["status"] == LOADED]
        if not loaded:
            raise ApiError("no_leg_in_transit",
                           f"box {box['code']!r} has no loaded leg awaiting arrival",
                           409)
        leg = loaded[0]
        at = dbm.next_clock(conn)
        conn.execute("UPDATE transfer_legs SET status='arrived', arrived_at=? "
                     "WHERE id=?", (at, leg["id"]))
        conn.execute(
            "INSERT INTO events(at, kind, consignment_id, detail_json) "
            "VALUES (?, 'box_arrived', NULL, ?)",
            (at, json.dumps({"order": order["code"], "box": box["code"],
                             "trip": leg["trip_code"], "station": leg["to_station"],
                             "scheduled_arrive_slot": leg["arrive_slot"]},
                            sort_keys=True)),
        )
        _refresh_order_status(conn, order["id"])
        payload = box_transfer_view(conn, box["id"])
        _finish(conn, saved, op_id, "box.arrive", scope, body, 200, payload, at)
        return 200, payload
    except Exception as exc:  # noqa: BLE001
        _abort(conn, saved, exc)


# ---------------------------------------------------------------------------
# reroute
# ---------------------------------------------------------------------------

def reroute_order(conn, order_code, body):
    body = _body(body)
    op_id = _require_op(body)
    saved = {}
    reply = _begin(conn, saved, op_id, "rescue_order.reroute", order_code, body)
    if reply is not None:
        return reply
    try:
        order = dbm.require_rescue_order(conn, order_code)
        earliest = _int(body, "earliest_slot")
        if order["status"] == "completed":
            raise ApiError("conflict", "rescue order is already complete", 409)
        if order["status"] != "pending_reroute":
            raise ApiError("invalid_order_status",
                           "reroute only applies to orders pending reassignment", 409,
                           {"status": order["status"]})
        if earliest > order["latest_slot"]:
            raise ApiError("no_feasible_route",
                           "the earliest reroute slot is past the delivery deadline",
                           409)

        trips = _candidate_trips(conn)
        transferable = _transferable_stations(conn)
        destination = _station_id_to_code(conn, order["destination_station_id"])
        plan_boxes = []
        pending = []
        for rob in conn.execute(
            "SELECT r.*, b.code AS box_code, "
            "(SELECT l.status FROM transfer_legs l WHERE l.rescue_order_box_id=r.id "
            " AND l.status='loaded' ORDER BY l.seq LIMIT 1) AS loaded_status "
            "FROM rescue_order_boxes r "
            "JOIN boxes b ON b.id=r.box_id WHERE r.rescue_order_id=? ORDER BY b.code",
            (order["id"],),
        ).fetchall():
            position = _box_position(conn, order, rob)
            if position["kind"] == "delivered":
                continue
            pending.append(rob)
            if position["kind"] == "origin":
                # Still at the registered origin: the original earliest slot
                # keeps applying; the reroute floor may only delay it further.
                ready = max(rob["earliest_slot"], earliest)
                anchor = None
            else:
                # In transit or already confirmed at a transfer station: the
                # transfer-wait window counts from that trip's scheduled
                # arrival slot, not from a load/arrival receipt.
                ready = max(position["anchor"], earliest)
                anchor = position["anchor"]
            zone = conn.execute("SELECT * FROM box_cold_zones WHERE box_id=?",
                                (rob["box_id"],)).fetchone()
            if zone is None:
                raise ApiError("missing_cold_zone",
                               f"box {rob['box_code']!r} has no registered cold zone",
                               409, {"box": rob["box_code"]})
            plan_boxes.append({
                "key": rob["box_code"], "origin": position["station"],
                "ready": ready, "anchor": anchor,
                "temp_min": zone["temp_min_c"], "temp_max": zone["temp_max_c"],
            })
        if not plan_boxes:
            _refresh_order_status(conn, order["id"])
            at = dbm.next_clock(conn)
            payload = rescue_order_view(conn, order["id"])
            _finish(conn, saved, op_id, "rescue_order.reroute", order_code, body,
                    200, payload, at)
            return 200, payload

        solved = planner.solve(plan_boxes, trips, destination, order["latest_slot"],
                               path_enumerator=_paths(transferable))
        if isinstance(solved, dict) and solved.get("error"):
            raise _scale_error(solved["error"])
        if solved is None:
            raise ApiError("no_feasible_route",
                           "no simultaneous route assignment exists for the "
                           "remaining boxes; the order stays pending reassignment",
                           409, {"boxes": [b["key"] for b in plan_boxes]})

        at = dbm.next_clock(conn)
        for rob in pending:
            next_seq = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) + 1 AS n FROM transfer_legs "
                "WHERE rescue_order_box_id=?", (rob["id"],)
            ).fetchone()["n"]
            for offset, trip in enumerate(solved[rob["box_code"]]):
                conn.execute(
                    "INSERT INTO transfer_legs(rescue_order_box_id, trip_id, seq, "
                    "status, created_at) VALUES (?,?,?, 'reserved', ?)",
                    (rob["id"], trip["id"], next_seq + offset, at),
                )
        conn.execute("UPDATE rescue_orders SET status='booked', updated_at=? "
                     "WHERE id=?", (at, order["id"]))
        _refresh_order_status(conn, order["id"])
        conn.execute(
            "INSERT INTO events(at, kind, consignment_id, detail_json) "
            "VALUES (?, 'rescue_order_rerouted', NULL, ?)",
            (at, json.dumps({"order": order["code"],
                             "boxes": [b["key"] for b in plan_boxes]}, sort_keys=True)),
        )
        payload = rescue_order_view(conn, order["id"])
        _finish(conn, saved, op_id, "rescue_order.reroute", order_code, body,
                200, payload, at)
        return 200, payload
    except Exception as exc:  # noqa: BLE001
        _abort(conn, saved, exc)


# ---------------------------------------------------------------------------
# views
# ---------------------------------------------------------------------------

def _order_status(conn, order_id):
    return conn.execute("SELECT status FROM rescue_orders WHERE id=?",
                        (order_id,)).fetchone()["status"]


def station_view(conn, code_or_id):
    station = dbm.require_station(conn, code_or_id)
    return {"code": station["code"], "name": station["name"],
            "cold_room": bool(station["cold_room"])}


def box_cold_zone_view(conn, box_id):
    zone = conn.execute("SELECT * FROM box_cold_zones WHERE box_id=?",
                        (box_id,)).fetchone()
    if zone is None:
        return None
    return {"box": conn.execute("SELECT code FROM boxes WHERE id=?",
                                (box_id,)).fetchone()["code"],
            "temp_min_c": zone["temp_min_c"], "temp_max_c": zone["temp_max_c"],
            "recorded_at": zone["recorded_at"]}


def trip_view(conn, code_or_id):
    trip = dbm.require_trip(conn, code_or_id)
    origin = _station_id_to_code(conn, trip["origin_station_id"])
    dest = _station_id_to_code(conn, trip["dest_station_id"])
    used = conn.execute("SELECT COUNT(*) AS n FROM transfer_legs WHERE trip_id=? "
                        "AND status <> 'released'", (trip["id"],)).fetchone()["n"]
    held = conn.execute("SELECT COUNT(*) AS n FROM transfer_legs WHERE trip_id=? "
                        "AND status IN ('loaded','arrived')",
                        (trip["id"],)).fetchone()["n"]
    return {
        "code": trip["code"], "origin": origin, "destination": dest,
        "depart_slot": trip["depart_slot"], "arrive_slot": trip["arrive_slot"],
        "temp_c": trip["temp_c"], "capacity": trip["capacity"],
        "used_slots": used, "available_slots": max(trip["capacity"] - used, 0),
        "loaded_or_arrived_slots": held,
        "accepting": bool(trip["accepting"]),
    }


def _leg_view(conn, row):
    return {
        "id": row["id"], "seq": row["seq"], "trip": row["trip_code"],
        "from": row["from_station"], "to": row["to_station"],
        "depart_slot": row["depart_slot"], "arrive_slot": row["arrive_slot"],
        "status": row["status"],
        "loaded_at": row["loaded_at"], "loaded_at_iso": _iso(row["loaded_at"]),
        "arrived_at": row["arrived_at"], "arrived_at_iso": _iso(row["arrived_at"]),
        "released_at": row["released_at"],
    }


def rescue_order_view(conn, code_or_id):
    order = dbm.require_rescue_order(conn, code_or_id)
    destination = _station_id_to_code(conn, order["destination_station_id"])
    boxes = []
    for rob in conn.execute(
        "SELECT r.*, b.code AS box_code FROM rescue_order_boxes r "
        "JOIN boxes b ON b.id=r.box_id WHERE r.rescue_order_id=? ORDER BY b.code",
        (order["id"],),
    ).fetchall():
        position = _box_position(conn, order, rob)
        legs = _legs(conn, rob["id"])
        next_leg = next((leg for leg in legs if leg["status"] == RESERVED), None)
        in_transit = next((leg for leg in legs if leg["status"] == LOADED), None)
        delivered = position["kind"] == "delivered"
        boxes.append({
            "box": rob["box_code"],
            "origin": _station_id_to_code(conn, rob["origin_station_id"]),
            "earliest_slot": rob["earliest_slot"],
            "delivered": delivered,
            "current_location": position["station"],
            "location_kind": position["kind"],
            "confirmed_arrival_slot": position["anchor"],
            "in_transit": ({"trip": in_transit["trip_code"],
                            "from": in_transit["from_station"],
                            "to": in_transit["to_station"],
                            "scheduled_arrive_slot": in_transit["arrive_slot"]}
                           if in_transit is not None else None),
            "next_leg": ({"trip": next_leg["trip_code"],
                          "from": next_leg["from_station"],
                          "to": next_leg["to_station"],
                          "depart_slot": next_leg["depart_slot"],
                          "arrive_slot": next_leg["arrive_slot"]}
                         if next_leg is not None else None),
            "legs": [_leg_view(conn, leg) for leg in legs],
        })
    return {
        "code": order["code"], "destination": destination,
        "latest_slot": order["latest_slot"], "status": order["status"],
        "boxes": boxes,
        "delivered_boxes": [b["box"] for b in boxes if b["delivered"]],
        "undelivered_boxes": [b["box"] for b in boxes if not b["delivered"]],
    }


def box_transfer_view(conn, box_code):
    box = dbm.require_box(conn, box_code)
    orders = []
    for row in conn.execute(
        "SELECT o.id FROM rescue_orders o JOIN rescue_order_boxes r "
        "ON r.rescue_order_id=o.id WHERE r.box_id=? ORDER BY o.id", (box["id"],)
    ).fetchall():
        orders.append(rescue_order_view(conn, row["id"]))
    legs = []
    for row in conn.execute(
        "SELECT l.*, t.code AS trip_code, t.depart_slot, t.arrive_slot, "
        "o.code AS from_station, d.code AS to_station "
        "FROM transfer_legs l JOIN rescue_order_boxes r "
        "ON r.id=l.rescue_order_box_id JOIN trips t ON t.id=l.trip_id "
        "JOIN stations o ON o.id=t.origin_station_id "
        "JOIN stations d ON d.id=t.dest_station_id "
        "WHERE r.box_id=? ORDER BY l.rescue_order_box_id, l.seq", (box["id"],)
    ).fetchall():
        legs.append(_leg_view(conn, row))
    return {"box": box["code"], "cold_zone": box_cold_zone_view(conn, box["id"]),
            "orders": orders, "legs": legs}


def list_stations(conn):
    return [station_view(conn, row["id"]) for row in conn.execute(
        "SELECT id FROM stations ORDER BY code").fetchall()]


def list_trips(conn):
    return [trip_view(conn, row["id"]) for row in conn.execute(
        "SELECT id FROM trips ORDER BY depart_slot, code").fetchall()]


def list_rescue_orders(conn):
    return [rescue_order_view(conn, row["id"]) for row in conn.execute(
        "SELECT id FROM rescue_orders ORDER BY id").fetchall()]
