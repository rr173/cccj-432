"""Idempotent cold-room repacking / recall / notification demo.

Tells the full story from the task brief:

1. Receive two supply batches into station ``COLD`` with independent seals.
2. A repacker files a *cross-written* slip (the two output seals' source
   inputs are swapped).
3. Both output parcels are delivered whole with unique receipts.
4. A supplier batch recall lands: the wrong slip points the recall at the
   BETA receipt; the duty officer confirms the recall todo.
5. The repacker submits the corrected complete slip (same seals and totals,
   swapped connectivity); downstream source batches are re-judged:
   - ALPHA now hits the recall -> a new recall todo;
   - BETA no longer hits but its customer was told "recall" -> correction todo.
6. The site confirms both outstanding notices through HTTP.
7. A second batch is recalled, its notice confirmed, then the recall is
   lifted -> a correction todo is generated and confirmed.

Every mutating call carries a fixed ``op_id`` so re-running replays the first
results; todo confirmations are discovered from the live todo list and are
naturally idempotent by todo id.  Safe to re-run against the same database.

Usage::

    python3 -I runner.py --db data/coldroom_demo.sqlite3 --port 8091 &
    python3 -I seed_coldroom_demo.py --base http://127.0.0.1:8091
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

    def post(self, path, payload, expected=(200, 201)):
        code, body = self.call("POST", path, payload)
        if code not in expected:
            raise RuntimeError(f"POST {path}: {code} {json.dumps(body, ensure_ascii=False)}")
        return body

    def get(self, path):
        code, body = self.call("GET", path)
        if code != 200:
            raise RuntimeError(f"GET {path}: {code} {body}")
        return body

    def ensure(self, path, payload):
        """Create unless it already exists (natural uniqueness, no op replay)."""
        code, body = self.call("POST", path, payload)
        if code in (200, 201):
            return body, True
        if code == 409:
            return body, False
        raise RuntimeError(f"POST {path}: {code} {body}")

    def confirm_open(self, receipt, kind, by):
        """Confirm the open todo matching (receipt, kind); no-op if settled."""
        todos = self.get("/coldroom/todos?status=open")["items"]
        match = next((t for t in todos
                       if t["delivery"]["receipt"] == receipt and t["kind"] == kind),
                      None)
        if match is None:
            done = [c for c in self.get("/coldroom/confirmations")["items"]
                    if c["receipt"] == receipt and c["kind"] == kind]
            return {"skipped": True, "already_confirmed": len(done)}
        result = self.post(f"/coldroom/todos/{match['id']}/confirm",
                           {"confirmed_by": by, "note": "demo confirmed sent"})
        return {"skipped": False, "todo_code": match["code"],
                "confirmation_id": result["confirmation"]["id"],
                "kind": result["confirmation"]["kind"]}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default="http://127.0.0.1:8091")
    args = parser.parse_args(argv)
    api = Api(args.base)

    api.ensure("/stations", {"code": "COLD", "name": "Co-op cold room",
                              "cold_room": True})

    # -- inbound: two supply batches, two independently sealed parcels -------
    api.post("/coldroom/inbound", {
        "op_id": "demo-cr-in-a", "site": "COLD",
        "batch": "BATCH-RECALLED-01", "supplier": "Green Valley Supplier",
        "seal": "SEAL-A", "weight": 100})
    api.post("/coldroom/inbound", {
        "op_id": "demo-cr-in-c", "site": "COLD",
        "batch": "BATCH-FRESH-02", "supplier": "Meadow Supplier",
        "seal": "SEAL-C", "weight": 100})
    api.post("/coldroom/inbound", {
        "op_id": "demo-cr-in-d", "site": "COLD",
        "batch": "BATCH-RECALLED-02", "supplier": "Green Valley Supplier",
        "seal": "SEAL-D", "weight": 50})

    # -- the cross-written slip (revision 1 records swapped connectivity) ---
    api.post("/coldroom/repacks", {
        "op_id": "demo-cr-rp1", "code": "SLIP-COLD-1", "site": "COLD",
        "inputs": ["SEAL-A", "SEAL-C"],
        "outputs": [
            {"seal": "PKG-ALPHA",
             "allocations": [{"input": "SEAL-C", "weight": 100}]},
            {"seal": "PKG-BETA",
             "allocations": [{"input": "SEAL-A", "weight": 100}]},
        ]})

    # A second, straightforward repack for the lift demonstration.
    api.post("/coldroom/repacks", {
        "op_id": "demo-cr-rp2", "code": "SLIP-COLD-2", "site": "COLD",
        "inputs": ["SEAL-D"],
        "outputs": [{"seal": "PKG-GAMMA",
                     "allocations": [{"input": "SEAL-D", "weight": 50}]}]})

    # -- deliveries: one whole parcel each, unique receipts -----------------
    api.post("/coldroom/deliveries", {
        "op_id": "demo-cr-del-alpha", "seal": "PKG-ALPHA",
        "customer": "Green Market", "receipt": "RCPT-ALPHA-001"})
    api.post("/coldroom/deliveries", {
        "op_id": "demo-cr-del-beta", "seal": "PKG-BETA",
        "customer": "River Shop", "receipt": "RCPT-BETA-001"})
    api.post("/coldroom/deliveries", {
        "op_id": "demo-cr-del-gamma", "seal": "PKG-GAMMA",
        "customer": "Hill Cafe", "receipt": "RCPT-GAMMA-001"})

    # -- recall 1 lands on the wrong lineage (BETA per the cross-written) --
    api.post("/coldroom/recalls", {
        "op_id": "demo-cr-recall-1", "code": "RCL-COLD-001",
        "batch": "BATCH-RECALLED-01", "issued_by": "duty-officer",
        "reason": "Supplier recall: possible contamination"})
    notice_beta_recall = api.confirm_open(
        "RCPT-BETA-001", "recall", by="duty-lin")

    # -- correct the complete slip: same seals and totals, fixed sources ----
    corrected = api.post("/coldroom/repacks/SLIP-COLD-1/corrections", {
        "op_id": "demo-cr-correct-1",
        "note": "Repacker re-submits the full slip after finding the cross-write",
        "inputs": ["SEAL-A", "SEAL-C"],
        "outputs": [
            {"seal": "PKG-ALPHA",
             "allocations": [{"input": "SEAL-A", "weight": 100}]},
            {"seal": "PKG-BETA",
             "allocations": [{"input": "SEAL-C", "weight": 100}]},
        ]})

    notice_beta_correction = api.confirm_open(
        "RCPT-BETA-001", "correction", by="duty-lin")
    notice_alpha_recall = api.confirm_open(
        "RCPT-ALPHA-001", "recall", by="duty-wang")

    # -- recall 2, notice, then lift -> correction notice --------------------
    api.post("/coldroom/recalls", {
        "op_id": "demo-cr-recall-2", "code": "RCL-COLD-002",
        "batch": "BATCH-RECALLED-02", "issued_by": "duty-officer",
        "reason": "Second supplier batch recall"})
    notice_gamma_recall = api.confirm_open(
        "RCPT-GAMMA-001", "recall", by="duty-lin")
    api.post("/coldroom/recalls/RCL-COLD-002/lift", {
        "op_id": "demo-cr-lift-2", "by": "duty-officer",
        "note": "Supplier withdrew the recall after test results"})
    notice_gamma_correction = api.confirm_open(
        "RCPT-GAMMA-001", "correction", by="duty-wang")

    # -- collect the verifiable final state ---------------------------------
    recall1 = api.get("/coldroom/recalls/RCL-COLD-001")
    recall2 = api.get("/coldroom/recalls/RCL-COLD-002")
    open_todos = api.get("/coldroom/todos?status=open")["items"]
    confirmations = api.get("/coldroom/confirmations")["items"]
    alpha_chain = api.get("/coldroom/parcels/PKG-ALPHA/chain")

    summary = {
        "note": "Re-run is safe: fixed op_ids replay first writes; confirms "
                "are keyed by todo id and skip already-settled pairs.",
        "slip_revision_after_correction": corrected["revision"],
        "recall_1": {
            "status": recall1["status"],
            "in_stock_seals": [p["seal"] for p in recall1["in_stock_seals"]],
            "delivered_receipts": [d["receipt"]
                                   for d in recall1["delivered_receipts"]],
        },
        "recall_2": {
            "status": recall2["status"],
            "in_stock_seals": [p["seal"] for p in recall2["in_stock_seals"]],
            "delivered_receipts": [d["receipt"]
                                   for d in recall2["delivered_receipts"]],
        },
        "notices": {
            "beta_recall_after_wrong_slip": notice_beta_recall,
            "beta_correction_after_fix": notice_beta_correction,
            "alpha_recall_after_fix": notice_alpha_recall,
            "gamma_recall": notice_gamma_recall,
            "gamma_correction_after_lift": notice_gamma_correction,
        },
        "open_todos_remaining": [
            {"code": t["code"], "kind": t["kind"],
             "recall": t["recall"]["code"],
             "receipt": t["delivery"]["receipt"]} for t in open_todos],
        "confirmation_records": [
            {"id": c["id"], "kind": c["kind"], "recall": c["recall"],
             "receipt": c["receipt"], "by": c["confirmed_by"]}
            for c in confirmations],
        "alpha_source_chain_after_fix": {
            "source_batches": alpha_chain["source_batches"],
            "edges": alpha_chain["edges"]},
    }
    print(json.dumps(summary, indent=2, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
