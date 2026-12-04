"""Idempotent emergency-transfer demo.

Seed stations, trips, cold zones and one rescue order; stop a trip and reroute
the remaining boxes.  Re-running replays the same operation ids, so nothing is
applied twice.

Usage::

    python3 runner.py --db data/transfer.sqlite3 --port 8090 &
    python3 -I seed_transfer_demo.py --base http://127.0.0.1:8090
"""

import argparse
import json
import sys
from urllib.error import HTTPError
from urllib.request import Request, urlopen


class Api:
    def __init__(self, base):
        self.base = base.rstrip("/")

    def call(self, method, path, payload=None):
        data = None if payload is None else json.dumps(payload).encode()
        request = Request(self.base + path, data=data, method=method,
                          headers={"Content-Type": "application/json"})
        try:
            with urlopen(request, timeout=15) as response:
                return response.status, json.loads(response.read())
        except HTTPError as exc:
            return exc.code, json.loads(exc.read())

    def post(self, path, payload, status):
        code, body = self.call("POST", path, payload)
        if code != status:
            raise RuntimeError(f"{path}: {code} {body}")
        return body

    def get(self, path):
        return self.call("GET", path)[1]

    def ensure(self, path, payload, status=201):
        code, body = self.call("POST", path, payload)
        if code not in (status, 409):
            raise RuntimeError(f"{path}: {code} {body}")
        return body if code != 409 else None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default="http://127.0.0.1:8090")
    args = parser.parse_args(argv)
    api = Api(args.base)

    api.ensure("/transport-orders", {"code": "TO-EMERGENCY"})
    boxes = [f"BOX-{n}" for n in range(1, 5)]
    for box in boxes:
        api.ensure("/boxes", {"code": box, "transport_order": "TO-EMERGENCY"})
        api.post(f"/boxes/{box}/cold-zone",
                 {"temp_min_c": 0.0, "temp_max_c": 8.0}, 200)

    api.ensure("/stations", {"code": "FARM", "name": "Farm cold room",
                             "cold_room": True})
    api.ensure("/stations", {"code": "HUB", "name": "Transfer hub",
                             "cold_room": True})
    api.ensure("/stations", {"code": "MARKET", "name": "Market depot",
                             "cold_room": True})

    api.ensure("/trips", {"code": "T-101", "origin": "FARM", "destination": "HUB",
                          "depart_slot": 100, "arrive_slot": 140, "temp_c": 3.0,
                          "capacity": 4})
    api.ensure("/trips", {"code": "T-102", "origin": "HUB",
                          "destination": "MARKET", "depart_slot": 140,
                          "arrive_slot": 190, "temp_c": 2.0, "capacity": 4})
    api.ensure("/trips", {"code": "T-103", "origin": "HUB",
                          "destination": "MARKET", "depart_slot": 141,
                          "arrive_slot": 191, "temp_c": 2.0, "capacity": 4})
    api.ensure("/trips", {"code": "T-201", "origin": "FARM",
                          "destination": "MARKET", "depart_slot": 105,
                          "arrive_slot": 200, "temp_c": 3.0, "capacity": 4})
    api.ensure("/trips", {"code": "T-202", "origin": "FARM",
                          "destination": "MARKET", "depart_slot": 142,
                          "arrive_slot": 205, "temp_c": 3.0, "capacity": 2})

    order = api.ensure("/rescue-orders", {
        "op_id": "demo-create",
        "code": "RESCUE-1",
        "destination": "MARKET",
        "latest_slot": 220,
        "boxes": [{"box": box, "origin": "FARM", "earliest_slot": 0}
                  for box in boxes],
    }) or api.get("/rescue-orders/RESCUE-1")

    api.post("/rescue-orders/RESCUE-1/boxes/BOX-1/load",
             {"op_id": "demo-load-1"}, 200)
    api.post("/rescue-orders/RESCUE-1/boxes/BOX-2/load",
             {"op_id": "demo-load-2"}, 200)
    api.post("/rescue-orders/RESCUE-1/boxes/BOX-1/arrive",
             {"op_id": "demo-arrive-1"}, 200)
    api.post("/rescue-orders/RESCUE-1/boxes/BOX-2/arrive",
             {"op_id": "demo-arrive-2"}, 200)

    stopped = api.post("/trips/T-101/stop-accepting",
                       {"op_id": "demo-stop-101"}, 200)
    pending = api.get("/rescue-orders/RESCUE-1")
    rerouted = api.post("/rescue-orders/RESCUE-1/reroute",
                        {"op_id": "demo-reroute", "earliest_slot": 140}, 200)

    print(json.dumps({
        "note": "re-runs replay op ids and return the first results",
        "booked_status": order["status"],
        "trip_101": {"accepting": stopped["trip"]["accepting"],
                     "still_held_by_loaded_boxes":
                         stopped["trip"]["loaded_or_arrived_slots"]},
        "orders_pending_after_stop": stopped["reassigned_orders"],
        "status_before_reroute": pending["status"]
        if stopped["reassigned_orders"] else "already rerouted (replay)",
        "status_after_reroute": rerouted["status"],
        "next_legs": {box["box"]: (box["next_leg"] or {}).get("trip")
                      for box in rerouted["boxes"]},
    }, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
