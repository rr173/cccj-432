"""End-to-end tests for emergency transfer booking, stops, reroutes and ops."""

import json
import os
import sys
import tempfile
import threading
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

PROJECT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT not in sys.path:
    sys.path.insert(0, PROJECT)

from coldchain.server import make_server


class Client:
    def __init__(self, base):
        self.base = base

    def call(self, method, path, payload=None):
        data = None if payload is None else json.dumps(payload).encode()
        request = Request(self.base + path, data=data, method=method,
                          headers={"Content-Type": "application/json"})
        try:
            with urlopen(request, timeout=15) as response:
                return response.status, json.loads(response.read())
        except HTTPError as exc:
            return exc.code, json.loads(exc.read())

    def get(self, path):
        return self.call("GET", path)

    def post(self, path, payload=None):
        return self.call("POST", path, payload or {})


class TransferCase(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.tmpdir, "coldchain.sqlite3")
        self.server = None
        self.start()

    def start(self):
        self.server = make_server(self.db_path, "127.0.0.1", 0)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.client = Client(f"http://127.0.0.1:{self.port}")

    def stop(self):
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
            self.server = None
            self.thread.join(timeout=5)

    def restart(self):
        self.stop()
        self.start()

    def tearDown(self):
        self.stop()
        import shutil
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def expect(self, method, path, payload, status):
        code, body = self.client.call(method, path, payload)
        assert code == status, f"{method} {path}: {code} {body}"
        return body

    # -- fixture helpers -------------------------------------------------

    def order_with_boxes(self, codes, suffix="X"):
        self.expect("POST", "/transport-orders", {"code": "TO-" + suffix}, 201)
        for code in codes:
            self.expect("POST", "/boxes",
                        {"code": code, "transport_order": "TO-" + suffix}, 201)

    def station(self, code, cold_room=False):
        self.expect("POST", "/stations",
                    {"code": code, "cold_room": cold_room}, 201)

    def zone(self, box, low=-2.0, high=8.0):
        self.expect("POST", f"/boxes/{box}/cold-zone",
                    {"temp_min_c": low, "temp_max_c": high}, 200)

    def trip(self, code, origin, dest, depart, arrive, temp, capacity):
        self.expect("POST", "/trips", {
            "code": code, "origin": origin, "destination": dest,
            "depart_slot": depart, "arrive_slot": arrive,
            "temp_c": temp, "capacity": capacity}, 201)

    def route(self, opts):
        """A two-hop corridor S1 -> HUB (cold room) -> DEST."""
        codes = ("S1", "HUB", "DEST")
        self.station("S1", cold_room=opts.get("origin_cold_room", False))
        self.station("HUB", cold_room=True)
        self.station("DEST", cold_room=True)

    def booked(self, code, destination, latest, boxes, op_id=None):
        return self.expect("POST", "/rescue-orders", {
            "op_id": op_id or "create-" + code,
            "code": code, "destination": destination, "latest_slot": latest,
            "boxes": boxes}, 201)

    def load(self, order, box, op_id, status=200):
        return self.expect("POST", f"/rescue-orders/{order}/boxes/{box}/load",
                           {"op_id": op_id}, status)

    def arrive(self, order, box, op_id, status=200):
        return self.expect("POST", f"/rescue-orders/{order}/boxes/{box}/arrive",
                           {"op_id": op_id}, status)

    def view(self, order):
        return self.expect("GET", f"/rescue-orders/{order}", None, 200)


class TestBooking(TransferCase):
    def setUp(self):
        super().setUp()
        self.station("S1")
        self.station("HUB", cold_room=True)
        self.station("DEST", cold_room=True)
        self.trip("T1", "S1", "HUB", 10, 20, 4.0, 2)
        self.trip("T2", "HUB", "DEST", 20, 30, 4.0, 2)

    def test_whole_order_booked_witha_transfer(self):
        self.order_with_boxes(("B1", "B2"))
        self.zone("B1")
        self.zone("B2")
        order = self.booked("R1", "DEST", 60,
                            [{"box": "B1", "origin": "S1", "earliest_slot": 0},
                             {"box": "B2", "origin": "S1", "earliest_slot": 9}])
        assert order["status"] == "booked"
        for box in order["boxes"]:
            assert [leg["trip"] for leg in box["legs"]] == ["T1", "T2"]
            assert box["next_leg"]["trip"] == "T1"

    def test_rejected_whole_order_leaves_nothing(self):
        self.order_with_boxes(("B1", "B2"))
        self.zone("B1")
        # B2's zone does not admit the 4 C compartment.
        self.zone("B2", low=10.0, high=20.0)
        status, body = self.client.post("/rescue-orders", {
            "op_id": "o1", "code": "R1", "destination": "DEST", "latest_slot": 60,
            "boxes": [{"box": "B1", "origin": "S1", "earliest_slot": 0},
                      {"box": "B2", "origin": "S1", "earliest_slot": 0}]})
        assert status == 409 and body["error"]["code"] == "no_feasible_route"
        assert self.client.get("/rescue-orders/R1")[0] == 404
        trip = self.client.get("/trips/T1")[1]
        assert trip["used_slots"] == 0

    def test_capacity_is_not_stolen_and_not_oversold(self):
        self.order_with_boxes(("B1", "B2", "B3"))
        for box in ("B1", "B2", "B3"):
            self.zone(box)
        self.booked("R1", "DEST", 60,
                    [{"box": "B1", "origin": "S1", "earliest_slot": 0},
                     {"box": "B2", "origin": "S1", "earliest_slot": 0}])
        status, body = self.client.post("/rescue-orders", {
            "op_id": "o2", "code": "R2", "destination": "DEST", "latest_slot": 60,
            "boxes": [{"box": "B3", "origin": "S1", "earliest_slot": 0}]})
        assert status == 409 and body["error"]["code"] == "no_feasible_route"
        assert self.client.get("/trips/T1")[1]["used_slots"] == 2

    def test_box_cannot_be_on_two_open_orders(self):
        self.order_with_boxes(("B1",))
        self.zone("B1")
        self.booked("R1", "DEST", 60,
                    [{"box": "B1", "origin": "S1", "earliest_slot": 0}])
        status, body = self.client.post("/rescue-orders", {
            "op_id": "o2", "code": "R2", "destination": "DEST", "latest_slot": 60,
            "boxes": [{"box": "B1", "origin": "S1", "earliest_slot": 0}]})
        assert status == 409 and body["error"]["code"] == "box_in_use"

    def test_same_station_origin_and_destination_rejected(self):
        self.order_with_boxes(("B1",))
        self.zone("B1")
        status, body = self.client.post("/rescue-orders", {
            "op_id": "o1", "code": "R1", "destination": "S1", "latest_slot": 60,
            "boxes": [{"box": "B1", "origin": "S1", "earliest_slot": 0}]})
        assert status == 400 and body["error"]["code"] == "invalid_route"

    def test_at_most_eight_boxes(self):
        codes = [f"B{i}" for i in range(9)]
        self.order_with_boxes(tuple(codes), "big", )
        for code in codes:
            self.zone(code)
        status, body = self.client.post("/rescue-orders", {
            "op_id": "o1", "code": "R1", "destination": "DEST", "latest_slot": 60,
            "boxes": [{"box": c, "origin": "S1", "earliest_slot": 0}
                      for c in codes]})
        assert status == 400 and body["error"]["code"] == "too_many_boxes"

    def test_missing_cold_zone_rejected(self):
        self.order_with_boxes(("B1",))
        status, body = self.client.post("/rescue-orders", {
            "op_id": "o1", "code": "R1", "destination": "DEST", "latest_slot": 60,
            "boxes": [{"box": "B1", "origin": "S1", "earliest_slot": 0}]})
        assert status == 409 and body["error"]["code"] == "missing_cold_zone"


class TestTransferLimits(TransferCase):
    def test_wait_more_than_two_slots_is_rejected(self):
        self.station("S1")
        self.station("HUB", cold_room=True)
        self.station("DEST", cold_room=True)
        self.order_with_boxes(("B1",))
        self.zone("B1")
        self.trip("T1", "S1", "HUB", 10, 20, 4.0, 1)
        # 23 - 20 = 3 slots of wait: too long.
        self.trip("T2", "HUB", "DEST", 23, 30, 4.0, 1)
        status, body = self.client.post("/rescue-orders", {
            "op_id": "o1", "code": "R1", "destination": "DEST", "latest_slot": 60,
            "boxes": [{"box": "B1", "origin": "S1", "earliest_slot": 0}]})
        assert status == 409 and body["error"]["code"] == "no_feasible_route"

    def test_wait_two_slots_and_same_slot_change_are_allowed(self):
        self.station("S1")
        self.station("HUB", cold_room=True)
        self.station("DEST", cold_room=True)
        self.order_with_boxes(("B1", "B2"))
        self.zone("B1")
        self.zone("B2")
        self.trip("T1", "S1", "HUB", 10, 20, 4.0, 2)
        self.trip("T2", "HUB", "DEST", 20, 30, 4.0, 1)   # same-slot change
        self.trip("T3", "HUB", "DEST", 22, 32, 4.0, 1)   # two-slot wait
        order = self.booked("R1", "DEST", 60,
                            [{"box": "B1", "origin": "S1", "earliest_slot": 0},
                             {"box": "B2", "origin": "S1", "earliest_slot": 0}])
        chosen = sorted(box["legs"][1]["trip"] for box in order["boxes"])
        assert chosen == ["T2", "T3"]

    def test_transfer_station_needs_cold_room(self):
        self.station("S1")
        self.station("HUB", cold_room=False)
        self.station("DEST", cold_room=True)
        self.order_with_boxes(("B1",))
        self.zone("B1")
        self.trip("T1", "S1", "HUB", 10, 20, 4.0, 1)
        self.trip("T2", "HUB", "DEST", 20, 30, 4.0, 1)
        status, body = self.client.post("/rescue-orders", {
            "op_id": "o1", "code": "R1", "destination": "DEST", "latest_slot": 60,
            "boxes": [{"box": "B1", "origin": "S1", "earliest_slot": 0}]})
        assert status == 409 and body["error"]["code"] == "no_feasible_route"

    def test_late_departure_and_deadline(self):
        self.station("S1")
        self.station("DEST", cold_room=True)
        self.order_with_boxes(("B1", "B2"))
        self.zone("B1")
        self.zone("B2")
        self.trip("T1", "S1", "DEST", 10, 20, 4.0, 1)
        self.trip("T2", "S1", "DEST", 11, 20, 4.0, 1)
        order = self.booked("R1", "DEST", 20,
                            [{"box": "B1", "origin": "S1", "earliest_slot": 0},
                             {"box": "B2", "origin": "S1", "earliest_slot": 11}])
        trips = sorted(box["legs"][0]["trip"] for box in order["boxes"])
        assert trips == ["T1", "T2"]

    def test_compartment_temperature_must_fit_zone(self):
        self.station("S1")
        self.station("DEST", cold_room=True)
        self.order_with_boxes(("B1", "B2"))
        self.zone("B1", low=-2.0, high=8.0)
        self.zone("B2", low=-30.0, high=-18.0)
        self.trip("T1", "S1", "DEST", 10, 20, 4.0, 1)
        self.trip("T2", "S1", "DEST", 10, 20, -20.0, 1)
        order = self.booked("R1", "DEST", 60,
                            [{"box": "B1", "origin": "S1", "earliest_slot": 0},
                             {"box": "B2", "origin": "S1", "earliest_slot": 0}])
        mapping = {box["box"]: box["legs"][0]["trip"] for box in order["boxes"]}
        assert mapping == {"B1": "T1", "B2": "T2"}


class TestStopAccepting(TransferCase):
    def setUp(self):
        super().setUp()
        self.station("S1")
        self.station("HUB", cold_room=True)
        self.station("DEST", cold_room=True)
        self.order_with_boxes(("B1", "B2", "B3", "B4"), "S")
        for box in ("B1", "B2", "B3", "B4"):
            self.zone(box)
        self.trip("T1", "S1", "HUB", 10, 20, 4.0, 4)
        self.trip("T2", "HUB", "DEST", 20, 30, 4.0, 4)

    def test_loaded_box_still_arrives_but_new_orders_are_refused(self):
        self.booked("R1", "DEST", 60,
                    [{"box": "B1", "origin": "S1", "earliest_slot": 0},
                     {"box": "B2", "origin": "S1", "earliest_slot": 0}])
        self.load("R1", "B1", "l1")
        stopped = self.expect("POST", "/trips/T1/stop-accepting",
                              {"op_id": "s1"}, 200)
        # The loaded box keeps its seat; B2's onward reservation is released.
        assert stopped["reassigned_orders"] == ["R1"]
        assert stopped["trip"]["used_slots"] == 1
        # A loaded box is untouched and can report arrival.
        brief = self.view("R1")
        for box in brief["boxes"]:
            if box["box"] == "B1":
                assert box["in_transit"]["trip"] == "T1"
                assert box["next_leg"] is None
        self.arrive("R1", "B1", "a1")
        # The unloaded box's reservation is gone and the order is pending.
        assert self.view("R1")["status"] == "pending_reroute"
        self.load("R1", "B2", "l2", status=409)
        # A fresh order cannot use the stopped trip.
        status, body = self.client.post("/rescue-orders", {
            "op_id": "o2", "code": "R2", "destination": "DEST", "latest_slot": 60,
            "boxes": [{"box": "B3", "origin": "S1", "earliest_slot": 0}]})
        assert status == 409 and body["error"]["code"] == "no_feasible_route"

    def test_stop_is_idempotent_and_conflicts_on_change(self):
        self.booked("R1", "DEST", 60,
                    [{"box": "B1", "origin": "S1", "earliest_slot": 0}])
        first = self.expect("POST", "/trips/T1/stop-accepting", {"op_id": "s1"}, 200)
        again = self.expect("POST", "/trips/T1/stop-accepting", {"op_id": "s1"}, 200)
        assert again["trip"]["accepting"] is False
        assert again["reassigned_orders"] == first["reassigned_orders"]
        status, body = self.client.post("/trips/T1/stop-accepting",
                                        {"op_id": "s1", "note": "x"})
        assert status == 409 and body["error"]["code"] == "op_id_conflict"

    def test_reroute_resumes_from_confirmed_station(self):
        self.booked("R1", "DEST", 60,
                    [{"box": "B1", "origin": "S1", "earliest_slot": 0},
                     {"box": "B2", "origin": "S1", "earliest_slot": 0}])
        self.load("R1", "B1", "l1")
        self.load("R1", "B2", "l2")
        self.arrive("R1", "B1", "a1")
        self.arrive("R1", "B2", "a2")
        # B1 is at HUB confirmed; B2 has an booked leg on T2 which we stop.
        self.expect("POST", "/trips/T2/stop-accepting", {"op_id": "s2"}, 200)
        pending = self.view("R1")
        assert pending["status"] == "pending_reroute"
        # New trip from HUB later: the wait limit counts from T1's arrival.
        self.trip("T5", "HUB", "DEST", 22, 32, 4.0, 2)
        rerouted = self.expect("POST", "/rescue-orders/R1/reroute",
                               {"op_id": "r1", "earliest_slot": 20}, 200)
        assert rerouted["status"] == "booked"
        for box in rerouted["boxes"]:
            assert box["delivered"] is False
            assert box["next_leg"]["trip"] == "T5"
            assert box["current_location"] == "HUB"
        # Loaded history is preserved.
        assert any(leg["status"] == "arrived" for leg in rerouted["boxes"][0]["legs"])

    def test_reroute_waits_are_measured_from_scheduled_arrival(self):
        self.booked("R1", "DEST", 60,
                    [{"box": "B1", "origin": "S1", "earliest_slot": 0}])
        self.load("R1", "B1", "l1")
        self.arrive("R1", "B1", "a1")
        self.expect("POST", "/trips/T2/stop-accepting", {"op_id": "s2"}, 200)
        # T1 arrives at slot 20; depart 23 is three slots later -> too long.
        self.trip("T6", "HUB", "DEST", 23, 33, 4.0, 1)
        status, body = self.client.post("/rescue-orders/R1/reroute",
                                        {"op_id": "r1", "earliest_slot": 20})
        assert status == 409 and body["error"]["code"] == "no_feasible_route"
        assert self.view("R1")["status"] == "pending_reroute"

    def test_reroute_requires_pending_status(self):
        self.booked("R1", "DEST", 60,
                    [{"box": "B1", "origin": "S1", "earliest_slot": 0}])
        status, body = self.client.post("/rescue-orders/R1/reroute",
                                        {"op_id": "r1", "earliest_slot": 0})
        assert status == 409 and body["error"]["code"] == "invalid_order_status"

    def test_reroute_respects_original_earliest_for_unloaded_box(self):
        # Booking needs both boxes moved: B1 takes the early trip, B2 the later.
        self.trip("TA", "S1", "DEST", 10, 20, 4.0, 1)
        self.trip("TB", "S1", "DEST", 20, 30, 4.0, 1)
        self.booked("R1", "DEST", 60,
                    [{"box": "B1", "origin": "S1", "earliest_slot": 0},
                     {"box": "B2", "origin": "S1", "earliest_slot": 20}])
        self.expect("POST", "/trips/TA/stop-accepting", {"op_id": "s1"}, 200)
        self.expect("POST", "/trips/TB/stop-accepting", {"op_id": "s2"}, 200)
        # Only a slot-18 service exists: inside the reroute floor, but too early
        # for B2 whose own earliest slot 20 still applies.
        self.trip("T7", "S1", "DEST", 18, 28, 4.0, 1)
        status, body = self.client.post("/rescue-orders/R1/reroute",
                                        {"op_id": "r1", "earliest_slot": 10})
        assert status == 409 and body["error"]["code"] == "no_feasible_route"
        assert self.view("R1")["status"] == "pending_reroute"
        assert self.client.get("/trips/T7")[1]["used_slots"] == 0
        self.trip("T8", "S1", "DEST", 20, 30, 4.0, 2)
        ok = self.expect("POST", "/rescue-orders/R1/reroute",
                         {"op_id": "r2", "earliest_slot": 10}, 200)
        assert ok["status"] == "booked"
        by_box = {box["box"]: box["next_leg"]["trip"] for box in ok["boxes"]}
        assert by_box["B2"] == "T8"      # B2 cannot ride the slot-18 trip

    def test_loader_cannot_load_released_or_stopped_trip(self):
        self.booked("R1", "DEST", 60,
                    [{"box": "B1", "origin": "S1", "earliest_slot": 0}])
        self.expect("POST", "/trips/T1/stop-accepting", {"op_id": "s1"}, 200)
        status, body = self.client.post("/rescue-orders/R1/boxes/B1/load",
                                        {"op_id": "l1"})
        assert status == 409 and body["error"]["code"] == "order_pending_reroute"


class TestLoadAndArrive(TransferCase):
    def setUp(self):
        super().setUp()
        self.station("S1")
        self.station("HUB", cold_room=True)
        self.station("DEST", cold_room=True)
        self.order_with_boxes(("B1",), "L")
        self.zone("B1")
        self.trip("T1", "S1", "HUB", 10, 20, 4.0, 1)
        self.trip("T2", "HUB", "DEST", 20, 30, 4.0, 1)
        self.booked("R1", "DEST", 60,
                    [{"box": "B1", "origin": "S1", "earliest_slot": 0}])

    def test_next_leg_must_be_fulfilled_and_reported(self):
        # Cannot jump straight to the second leg.
        self.load("R1", "B1", "l1")
        status, body = self.client.post(
            "/rescue-orders/R1/boxes/B1/load", {"op_id": "l2", "trip": "T2"})
        assert status == 409 and body["error"]["code"] == "awaiting_arrival"
        self.arrive("R1", "B1", "a1")
        loaded = self.load("R1", "B1", "l3")
        assert loaded["box"] == "B1"
        self.arrive("R1", "B1", "a2")
        assert self.view("R1")["status"] == "completed"
        status, body = self.client.post(
            "/rescue-orders/R1/boxes/B1/load", {"op_id": "l5"})
        assert status == 409 and body["error"]["code"] in (
            "already_delivered", "no_next_leg")

    def test_load_wrong_trip_named_is_rejected(self):
        status, body = self.client.post(
            "/rescue-orders/R1/boxes/B1/load",
            {"op_id": "l1", "trip": "T2"})
        assert status == 409 and body["error"]["code"] == "wrong_leg"

    def test_box_on_another_station_cannot_load(self):
        self.order_with_boxes(("B2",), "M")
        self.zone("B2")
        # Same trip cannot serve S1 without origin match.
        status, body = self.client.post("/rescue-orders/R1/boxes/B2/load",
                                        {"op_id": "l1"})
        assert status == 404

    def test_load_and_arrive_are_idempotent_with_op_id(self):
        self.load("R1", "B1", "l1")
        self.load("R1", "B1", "l1")  # replay, no error
        again = self.load("R1", "B1", "l1")
        assert again["box"] == "B1"
        self.arrive("R1", "B1", "a1")
        self.arrive("R1", "B1", "a1")

    def test_bytes_on_trip_cannot_be_resold(self):
        self.load("R1", "B1", "l1")
        self.expect("POST", "/trips/T1/stop-accepting", {"op_id": "s1"}, 200)
        # A loaded slot stays held forever, even after the trip stops selling.
        assert self.client.get("/trips/T1")[1]["used_slots"] == 1


class TestConcurrencyAndPersistence(TransferCase):
    def test_restart_keeps_bookings_operations_and_legs(self):
        self.station("S1")
        self.station("HUB", cold_room=True)
        self.station("DEST", cold_room=True)
        self.order_with_boxes(("B1",), "P")
        self.zone("B1")
        self.trip("T1", "S1", "HUB", 10, 20, 4.0, 1)
        self.trip("T2", "HUB", "DEST", 20, 30, 4.0, 1)
        self.booked("R1", "DEST", 60,
                    [{"box": "B1", "origin": "S1", "earliest_slot": 0}],
                    op_id="persist-create")
        self.load("R1", "B1", "persist-load")
        self.restart()
        # Replayed create returns the original reply, not a conflict.
        order = self.booked("R1", "DEST", 60,
                            [{"box": "B1", "origin": "S1", "earliest_slot": 0}],
                            op_id="persist-create")
        assert order["code"] == "R1"
        self.load("R1", "B1", "persist-load")  # replay after restart
        on_restart = self.view("R1")
        assert on_restart["boxes"][0]["in_transit"]["trip"] == "T1"
        self.arrive("R1", "B1", "persist-arrive")
        self.load("R1", "B1", "persist-load-2")
        self.arrive("R1", "B1", "persist-arrive-2")
        assert self.view("R1")["status"] == "completed"

    def test_concurrent_bookings_never_oversell(self):
        self.station("S1")
        self.station("DEST", cold_room=True)
        codes = [f"B{i}" for i in range(8)]
        self.order_with_boxes(tuple(codes), "C")
        for code in codes:
            self.zone(code)
        self.trip("T1", "S1", "DEST", 10, 20, 4.0, 3)
        results = []

        def book(index):
            box = codes[index]
            status, body = self.client.post("/rescue-orders", {
                "op_id": f"c{index}", "code": f"R{index}",
                "destination": "DEST", "latest_slot": 20,
                "boxes": [{"box": box, "origin": "S1", "earliest_slot": 0}]})
            results.append((status, body))

        threads = [threading.Thread(target=book, args=(i,)) for i in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        winners = [body for status, body in results if status == 201]
        assert len(winners) == 3
        assert self.client.get("/trips/T1")[1]["used_slots"] == 3
