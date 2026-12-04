"""Shared scenario builders used by the demo and the tests."""

import json
import os
from urllib.request import Request, urlopen


class Client:
    """Tiny JSON HTTP client for an in-process test server."""

    def __init__(self, base):
        self.base = base.rstrip("/")

    def call(self, method, path, payload=None, expect=None):
        data = None if payload is None else json.dumps(payload).encode()
        request = Request(self.base + path, data=data, method=method,
                          headers={"Content-Type": "application/json"})
        try:
            with urlopen(request, timeout=10) as response:
                status = response.status
                body = json.loads(response.read())
        except Exception as exc:  # HTTPError carries a JSON body
            raise
        if expect is not None and status != expect:
            raise AssertionError(f"{method} {path}: expected {expect}, got {status}: {body}")
        return body

    def get(self, path, expect=None):
        return self.call("GET", path, None, expect)

    def post(self, path, payload=None, expect=None):
        return self.call("POST", path, payload or {}, expect)


# A base timestamp: 2026-01-01T00:00:00Z
T0 = 1767225600


def seed_basics(client, suffix=""):
    """Create one order, three boxes, two instruments and a consignment.

    Journey: box B1 [T0, T0+600) -> witnessed handover at T0+600 ->
    box B2 [T0+600, T0+1800).  Instrument D1 records box B1, D2 records B2.
    Both instrument clocks run 30 seconds behind business time, with a
    bounded +/-10 s correction uncertainty.
    """
    order = client.post("/transport-orders", {"code": "TO-" + suffix, "vehicle": "VAN-1"}, 201)
    consignment = client.post("/consignments", {
        "code": "C-" + suffix,
        "transport_order": order["code"],
        "shipper": "Farm Co-op",
        "consignee": "Market Depot",
        "declared_value_cents": 250000,
        "over_temp_threshold_secs": 300,
    }, 201)
    for code in ("B1-" + suffix, "B2-" + suffix, "B3-" + suffix):
        client.post("/boxes", {"code": code, "transport_order": order["code"]}, 201)
    client.post("/instruments", {"code": "D1-" + suffix, "max_gap_seconds": 120}, 201)
    client.post("/instruments", {"code": "D2-" + suffix, "max_gap_seconds": 120}, 201)
    return {"order": order, "consignment": consignment,
            "b1": "B1-" + suffix, "b2": "B2-" + suffix, "b3": "B3-" + suffix,
            "d1": "D1-" + suffix, "d2": "D2-" + suffix}


def assign_journey(client, ctx, temp_min=-2.0, temp_max=8.0, start=T0):
    client.post(f"/consignments/{ctx['consignment']['code']}/boxes", {"boxes": [
        {"box": ctx["b1"], "instrument": ctx["d1"], "boarded_at": start,
         "alighted_at": start + 600, "temp_min_c": temp_min, "temp_max_c": temp_max},
        {"box": ctx["b2"], "instrument": ctx["d2"], "boarded_at": start + 600,
         "alighted_at": start + 1800, "temp_min_c": temp_min, "temp_max_c": temp_max},
    ]}, 200)


def add_handover(client, ctx, occurred_at=T0 + 600, witness="Station Ops",
                 reported_at=None, from_key="b1", to_key="b2"):
    payload = {
        "from_box": ctx[from_key],
        "to_box": ctx[to_key],
        "occurred_at": occurred_at,
        "station": "Midway",
        "witness": witness,
        "reported_at": occurred_at + 30 if reported_at is None else reported_at,
    }
    return client.post(f"/consignments/{ctx['consignment']['code']}/handovers", payload, 201)


def calibrate(client, ctx, instrument_key="d1", offset=-30, bound=10,
              device_from=T0 - 300, device_to=T0 + 3000):
    return client.post(f"/instruments/{ctx[instrument_key]}/calibrations", {
        "device_from": device_from, "device_to": device_to,
        "offset_seconds": offset, "error_bound_seconds": bound,
        "note": "clock runs behind business time",
    }, 201)


def readings(client, ctx, instrument_key, start_device, values, step=60):
    payload = {"readings": [
        {"device_time": start_device + i * step, "celsius": value}
        for i, value in enumerate(values)
    ]}
    return client.post(f"/instruments/{ctx[instrument_key]}/readings", payload, 201)


def covered_document(client, ctx, valid_to=T0 + 1800, boxes=None):
    payload = {
        "document_no": "EX-1",
        "issuer": "Underwriters",
        "valid_from": T0 - 3600,
        "valid_to": valid_to,
    }
    if boxes is None:
        payload["all_boxes"] = True
    else:
        payload["boxes"] = boxes
    return client.post(f"/consignments/{ctx['consignment']['code']}/coverage-documents",
                       payload, 201)


def full_happy_path(client, suffix="happy"):
    ctx = seed_basics(client, suffix)
    assign_journey(client, ctx)
    add_handover(client, ctx)
    calibrate(client, ctx, "d1")
    calibrate(client, ctx, "d2")
    # In-range temperatures, 30 s ahead of the -30 offset correction.
    readings(client, ctx, "d1", T0 - 30 - 60, [4.0, 4.0, 4.0, 4.0, 4.0, 4.0, 4.0, 4.0, 4.0, 4.0, 4.0])
    readings(client, ctx, "d2", T0 + 600 - 30 - 60, [4.0] * 21)
    covered_document(client, ctx)
    return ctx
