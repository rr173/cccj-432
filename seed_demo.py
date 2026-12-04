"""Idempotent demo: seed a small dataset through the HTTP API and judge.

Usage::

    python3 runner.py --db data/demo.sqlite3 --port 8080 &
    python3 -I seed_demo.py --base http://127.0.0.1:8080

Re-running does nothing to data that already exists; it only re-derives
verdicts from current evidence.
"""

import argparse
import json
import os
import sys
from urllib.error import HTTPError
from urllib.request import Request, urlopen

T0 = 1767225600  # 2026-01-01T00:00:00Z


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

    def exists(self, path) -> bool:
        code, _ = self.call("GET", path)
        return code == 200


def seed_scenario(api, suffix, *, hot_from=None, witnessed=True, doc_boxes=None,
                  doc_valid_from=T0 - 3600):
    if not api.exists(f"/consignments/C-{suffix}"):
        api.post("/transport-orders", {"code": f"TO-{suffix}", "vehicle": "VAN-1"}, 201)
        api.post("/consignments", {
            "code": f"C-{suffix}", "transport_order": f"TO-{suffix}",
            "shipper": "Farm Co-op", "consignee": "Market Depot",
            "declared_value_cents": 250000, "over_temp_threshold_secs": 300,
        }, 201)
        for box in (1, 2, 3):
            api.post("/boxes", {"code": f"B{box}-{suffix}",
                               "transport_order": f"TO-{suffix}"}, 201)
        for instrument in ("D1", "D2"):
            api.post("/instruments", {"code": f"{instrument}-{suffix}",
                                     "max_gap_seconds": 120}, 201)
        api.post(f"/consignments/C-{suffix}/boxes", {"boxes": [
            {"box": f"B1-{suffix}", "instrument": f"D1-{suffix}",
             "boarded_at": T0, "alighted_at": T0 + 600,
             "temp_min_c": -2.0, "temp_max_c": 8.0},
            {"box": f"B2-{suffix}", "instrument": f"D2-{suffix}",
             "boarded_at": T0 + 600, "alighted_at": T0 + 1800,
             "temp_min_c": -2.0, "temp_max_c": 8.0},
        ]}, 200)
        api.post(f"/consignments/C-{suffix}/handovers", {
            "from_box": f"B1-{suffix}", "to_box": f"B2-{suffix}",
            "occurred_at": T0 + 600, "station": "Midway",
            "witness": "Station Ops" if witnessed else "",
            "reported_at": T0 + 930,
        }, 201)
        for instrument in ("D1", "D2"):
            api.post(f"/instruments/{instrument}-{suffix}/calibrations", {
                "device_from": T0 - 500, "device_to": T0 + 4000,
                "offset_seconds": -30, "error_bound_seconds": 10,
                "note": "logger clock 30 s behind business time, +/-10 s bound",
            }, 201)
        values = [4.0] * 40
        if hot_from is not None:
            for index in range(hot_from, min(hot_from + 6, 40)):
                values[index] = 12.0
        api.post(f"/instruments/D1-{suffix}/readings", {"readings": [
            {"device_time": T0 - 90 + i * 60, "celsius": value}
            for i, value in enumerate(values)]}, 201)
        api.post(f"/instruments/D2-{suffix}/readings", {"readings": [
            {"device_time": T0 + 570 + i * 60, "celsius": 4.0}
            for i in range(23)]}, 201)
        document = {"document_no": f"EX-{suffix}", "issuer": "Underwriters",
                    "valid_from": doc_valid_from, "valid_to": T0 + 1800}
        if doc_boxes:
            document["boxes"] = [f"B{number}-{suffix}" for number in doc_boxes]
        else:
            document["all_boxes"] = True
        api.post(f"/consignments/C-{suffix}/coverage-documents", document, 201)
    _, verdict = api.call("POST", f"/consignments/C-{suffix}/verdicts", {})
    return verdict


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default="http://127.0.0.1:8080")
    parser.add_argument("--scenarios", default=os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "data", "scenarios.json"))
    args = parser.parse_args(argv)
    api = Api(args.base)

    with open(args.scenarios, encoding="utf-8") as handle:
        scenarios = json.load(handle)
    summary = {}
    for label, spec in scenarios.items():
        suffix = spec["suffix"]
        verdict = seed_scenario(api, suffix, **spec["input"])
        summary[label] = {
            "consignment": f"C-{suffix}",
            "verdict_id": verdict["id"],
            "outcome": verdict["outcome"],
            "reason_summary": verdict["reason_summary"],
        }
        print(f"{label:14s} -> {verdict['outcome']:14s} {verdict['reason_summary']}")
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
