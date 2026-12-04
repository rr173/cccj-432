"""End-to-end tests for the cold-room repacking / recall / notice domain.

Run with the project runner::

    python3 -I run_tests.py coldroom

Every test spins up the real HTTP server on an ephemeral port and a fresh
SQLite file, so the whole API (routing, transactions, restart persistence and
concurrency) is exercised.
"""

import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

PROJECT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT not in sys.path:
    sys.path.insert(0, PROJECT)

from coldchain.server import make_server  # noqa: E402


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


class ColdRoomCase(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.tmpdir, "coldroom.sqlite3")
        self.server = None
        self.thread = None
        self.start()

    def start(self):
        self.server = make_server(self.db_path, "127.0.0.1", 0)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       daemon=True)
        self.thread.start()
        self.client = Client(f"http://127.0.0.1:{self.port}")

    def stop(self):
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
            self.server = None
            if self.thread is not None:
                self.thread.join(timeout=5)
            self.thread = None

    def restart(self):
        self.stop()
        self.start()

    def tearDown(self):
        self.stop()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    # -- assertion helpers -------------------------------------------------

    def expect(self, method, path, payload, status):
        code, body = self.client.call(method, path, payload)
        assert code == status, f"{method} {path}: expected {status}, got {code}: {body}"
        return body

    def post(self, path, payload, status=200):
        return self.expect("POST", path, payload, status)

    def get(self, path, status=200):
        code, body = self.client.get(path)
        assert code == status, f"GET {path}: expected {status}, got {code}: {body}"
        return body

    def error(self, method, path, payload, status, code):
        got, body = self.client.call(method, path, payload)
        assert got == status, f"{method} {path}: expected {status}, got {got}: {body}"
        assert body["error"]["code"] == code, (
            f"expected error code {code!r}, got {body['error']['code']!r}: {body}")
        return body["error"]

    # -- business fixtures -------------------------------------------------

    def station(self, code="COLD", cold_room=True):
        self.post("/stations", {"code": code, "name": f"Station {code}",
                                 "cold_room": cold_room}, 201)

    def inbound(self, seal, batch="B1", weight=100, site="COLD", op_id=None,
                status=201, **extra):
        payload = {"op_id": op_id or f"in-{seal}", "site": site,
                   "batch": batch, "seal": seal, "weight": weight}
        payload.update(extra)
        return self.post("/coldroom/inbound", payload, status)

    def repack(self, code, inputs, outputs, site="COLD", op_id=None, status=201,
               path_prefix="/coldroom"):
        payload = {"op_id": op_id or f"rp-{code}", "code": code, "site": site,
                   "inputs": inputs, "outputs": outputs}
        return self.post(f"{path_prefix}/repacks", payload, status)

    def correction(self, slip, inputs, outputs, op_id, status=200,
                   path_prefix="/coldroom", extra=None):
        payload = {"op_id": op_id, "inputs": inputs, "outputs": outputs}
        if extra:
            payload.update(extra)
        return self.post(f"{path_prefix}/repacks/{slip}/corrections", payload,
                         status)

    def deliver(self, seal, customer="CUST", receipt=None, op_id=None,
                status=201, **extra):
        receipt = receipt or f"RCPT-{seal}"
        payload = {"op_id": op_id or f"del-{receipt}", "seal": seal,
                   "customer": customer, "receipt": receipt}
        payload.update(extra)
        return self.post("/coldroom/deliveries", payload, status)

    def recall(self, code="RCL-1", batch="B1", op_id="recall-1", status=201,
               reason="supplier batch recall"):
        return self.post("/coldroom/recalls",
                         {"op_id": op_id, "code": code, "batch": batch,
                          "reason": reason}, status)

    def lift(self, code="RCL-1", op_id="lift-1", status=200):
        return self.post(f"/coldroom/recalls/{code}/lift",
                         {"op_id": op_id, "by": "duty-officer"}, status)

    def open_todos(self, **query):
        qs = "&".join(f"{k}={v}" for k, v in query.items())
        path = "/coldroom/todos?status=open" + (f"&{qs}" if qs else "")
        return self.get(path)["items"]

    def confirm(self, todo_id, by="LIN", status=200):
        return self.post(f"/coldroom/todos/{todo_id}/confirm",
                         {"confirmed_by": by}, status)

    def find_open(self, receipt=None, kind=None, recall=None):
        todos = self.open_todos()
        for todo in todos:
            if receipt is not None and todo["delivery"]["receipt"] != receipt:
                continue
            if kind is not None and todo["kind"] != kind:
                continue
            if recall is not None and todo["recall"]["code"] != recall:
                continue
        return None

    def find_open_todo(self, receipt=None, kind=None, recall=None):
        todos = self.open_todos()
        for todo in todos:
            if receipt is not None and todo["delivery"]["receipt"] != receipt:
                continue
            if kind is not None and todo["kind"] != kind:
                continue
            if recall is not None and todo["recall"]["code"] != recall:
                continue
            return todo
        raise AssertionError(
            f"no open todo matching receipt={receipt} kind={kind} recall={recall}; "
            f"open={[(t['code'], t['kind'], t['delivery']['receipt']) for t in todos]}")


class TestInboundRegistration(ColdRoomCase):
    def test_inbound_registers_batch_seal_and_weight_at_existing_station(self):
        self.station()
        parcel = self.inbound("SEAL-1", batch="BATCH-A", weight=42)
        assert parcel["seal"] == "SEAL-1"
        assert parcel["site"] == "COLD"
        assert parcel["kind"] == "received"
        assert parcel["weight"] == 42
        assert parcel["status"] == "in_stock"
        assert parcel["source_batches"] == ["BATCH-A"]
        assert parcel["sealed"] is False
        batches = self.get("/coldroom/batches")["items"]
        assert any(b["code"] == "BATCH-A" and b["inbound_parcels"] == 1
                   for b in batches)
        listed = self.get("/coldroom/parcels?site=COLD")["items"]
        assert [p["seal"] for p in listed] == ["SEAL-1"]

    def test_weight_must_be_positive_integer(self):
        self.station()
        for bad in (0, -3, 1.5, "10", True):
            self.error("POST", "/coldroom/inbound",
                       {"op_id": f"bad-{bad}", "site": "COLD", "batch": "B",
                        "seal": f"S-{bad}", "weight": bad},
                       400, "invalid_field")

    def test_missing_fields_and_unknown_station(self):
        self.station()
        self.error("POST", "/coldroom/inbound",
                   {"op_id": "x", "batch": "B", "seal": "S"}, 400,
                   "missing_field")
        self.error("POST", "/coldroom/inbound",
                   {"op_id": "x", "site": "GHOST", "batch": "B", "seal": "S",
                    "weight": 1}, 404, "not_found")

    def test_duplicate_seal_rejected_and_op_id_replays(self):
        self.station()
        self.inbound("S1", weight=10, op_id="in-1")
        self.error("POST", "/coldroom/inbound",
                   {"op_id": "in-2", "site": "COLD", "batch": "B", "seal": "S1",
                    "weight": 10}, 409, "seal_exists")
        # Same op_id + same content replays the first 201 result.
        again = self.expect("POST", "/coldroom/inbound",
                            {"op_id": "in-1", "site": "COLD", "batch": "B1",
                             "seal": "S1", "weight": 10}, 201)
        assert again["seal"] == "S1"
        # Same op_id with different content is an op conflict.
        self.error("POST", "/coldroom/inbound",
                   {"op_id": "in-1", "site": "COLD", "batch": "B1", "seal": "S1",
                    "weight": 11}, 409, "op_id_conflict")


class TestRepackBalancing(ColdRoomCase):
    def setUp(self):
        super().setUp()
        self.station()
        self.inbound("A", batch="B-REC", weight=100)
        self.inbound("C", batch="B-OK", weight=80)

    def test_split_creates_seals_balances_weights_and_unions_batches(self):
        slip = self.repack("SLIP-1", ["A", "C"], [
            {"seal": "X", "allocations": [{"input": "A", "weight": 60},
                                          {"input": "C", "weight": 40}]},
            {"seal": "Y", "allocations": [{"input": "A", "weight": 40},
                                          {"input": "C", "weight": 40}]},
        ])
        assert slip["revision"] == 1
        by_seal = {o["seal"]: o for o in slip["outputs"]}
        assert by_seal["X"]["weight"] == 100
        assert by_seal["Y"]["weight"] == 80
        # Inputs are fully used and marked consumed.
        for seal in ("A", "C"):
            p = self.get(f"/coldroom/parcels/{seal}")
            assert p["status"] == "consumed"
            assert p["consumed_at"] is not None
        x = self.get("/coldroom/parcels/X")
        assert x["kind"] == "output" and x["weight"] == 100
        assert x["source_batches"] == ["B-OK", "B-REC"]  # union, sorted
        chain = self.get("/coldroom/parcels/X/chain")
        assert {e["from_seal"] for e in chain["edges"]} == {"A", "C"}
        assert all(e["revision"] == 1 and e["slip"] == "SLIP-1"
                   for e in chain["edges"])

    def test_input_row_sum_must_equal_input_weight(self):
        self.error("POST", "/coldroom/repacks", {
            "op_id": "rp-bad", "code": "SLIP-BAD", "site": "COLD",
            "inputs": ["A", "C"],
            "outputs": [{"seal": "X", "allocations": [
                {"input": "A", "weight": 90}, {"input": "C", "weight": 80}]}]
        }, 409, "weight_mismatch")
        # Whole operation rolled back: no slip, no output, inputs still in stock.
        assert self.client.get("/coldroom/repacks/SLIP-BAD")[0] == 404
        assert self.get("/coldroom/parcels/A")["status"] == "in_stock"
        assert self.client.get("/coldroom/parcels/X")[0] == 404

    def test_output_declared_weight_must_match_allocations(self):
        self.error("POST", "/coldroom/repacks", {
            "op_id": "rp-w", "code": "SLIP-W", "site": "COLD",
            "inputs": ["A"],
            "outputs": [{"seal": "X", "weight": 99,
                         "allocations": [{"input": "A", "weight": 100}]}]
        }, 409, "weight_mismatch")

    def test_matrix_reference_and_shape_validation(self):
        self.error("POST", "/coldroom/repacks", {
            "op_id": "rp-u", "code": "SLIP-U", "site": "COLD",
            "inputs": ["A"],
            "outputs": [{"seal": "X",
                         "allocations": [{"input": "GHOST", "weight": 10}]}]
        }, 400, "unknown_input")
        self.error("POST", "/coldroom/repacks", {
            "op_id": "rp-e", "code": "SLIP-E", "site": "COLD",
            "inputs": ["A"], "outputs": [{"seal": "X", "allocations": []}]
        }, 400, "empty_output")
        self.error("POST", "/coldroom/repacks", {
            "op_id": "rp-d", "code": "SLIP-D", "site": "COLD",
            "inputs": ["A", "A"],
            "outputs": [{"seal": "X", "allocations": [{"input": "A", "weight": 100}]}]
        }, 400, "duplicate_input")
        # A valid slip consumes A and creates the fresh output OK1.
        self.repack("SLIP-OK", ["A"], [
            {"seal": "OK1", "allocations": [{"input": "A", "weight": 100}]}],
            op_id="rp-ok")
        # Reusing an existing output seal is rejected even with fresh inputs.
        self.error("POST", "/coldroom/repacks", {
            "op_id": "rp-c", "code": "SLIP-C", "site": "COLD",
            "inputs": ["C"],
            "outputs": [{"seal": "OK1", "allocations": [{"input": "C", "weight": 80}]}]
        }, 409, "seal_exists")

    def test_inputs_must_share_the_submitted_site(self):
        self.station("OTHER")
        self.inbound("D", batch="B9", weight=5, site="OTHER", op_id="in-d")
        self.error("POST", "/coldroom/repacks", {
            "op_id": "rp-mix", "code": "SLIP-MIX", "site": "COLD",
            "inputs": ["A", "D"],
            "outputs": [{"seal": "Z", "allocations": [
                {"input": "A", "weight": 100}, {"input": "D", "weight": 5}]}]
        }, 409, "mixed_sites")

    def test_consumed_or_delivered_parcel_cannot_be_repacked(self):
        self.repack("SLIP-1", ["A"], [
            {"seal": "X", "allocations": [{"input": "A", "weight": 100}]}])
        self.error("POST", "/coldroom/repacks", {
            "op_id": "rp-again", "code": "SLIP-2", "site": "COLD",
            "inputs": ["A"],
            "outputs": [{"seal": "Y", "allocations": [{"input": "A", "weight": 100}]}]
        }, 409, "parcel_not_in_stock")
        self.deliver("X", receipt="RX")
        self.error("POST", "/coldroom/repacks", {
            "op_id": "rp-dv", "code": "SLIP-3", "site": "COLD",
            "inputs": ["X"],
            "outputs": [{"seal": "Y", "allocations": [{"input": "X", "weight": 100}]}]
        }, 409, "parcel_not_in_stock")

    def test_multi_level_repack_lineage_is_transitive(self):
        self.repack("SLIP-1", ["A", "C"], [
            {"seal": "X", "allocations": [{"input": "A", "weight": 100}]},
            {"seal": "Y", "allocations": [{"input": "C", "weight": 80}]}])
        # Second-level repack consumes X (batch B-REC) and Y (B-OK) together.
        self.repack("SLIP-2", ["X", "Y"], [
            {"seal": "Z", "allocations": [{"input": "X", "weight": 100},
                                          {"input": "Y", "weight": 80}]}],
            op_id="rp-2")
        z = self.get("/coldroom/parcels/Z")
        assert z["source_batches"] == ["B-OK", "B-REC"]
        chain = self.get("/coldroom/parcels/Z/chain")
        slips = {(e["slip"], e["revision"]) for e in chain["edges"]}
        assert ("SLIP-1", 1) in slips and ("SLIP-2", 1) in slips
        # Every edge weight is checkable against the stored matrices.
        slip2 = self.get("/coldroom/repacks/SLIP-2")
        assert slip2["outputs"][0]["allocations"] == [
            {"input": "X", "weight": 100}, {"input": "Y", "weight": 80}]

    def test_repack_op_id_replay_returns_first_result(self):
        payload = {"op_id": "rp-idem", "code": "SLIP-IDEM", "site": "COLD",
                   "inputs": ["A"],
                   "outputs": [{"seal": "X1",
                                "allocations": [{"input": "A", "weight": 100}]}]}
        first = self.expect("POST", "/coldroom/repacks", payload, 201)
        second = self.expect("POST", "/coldroom/repacks", payload, 201)
        assert second["code"] == first["code"]
        assert self.get("/coldroom/parcels/A")["status"] == "consumed"
        assert len(self.get("/coldroom/repacks")["items"]) == 1


class TestRecallAndSealing(ColdRoomCase):
    def setUp(self):
        super().setUp()
        self.station()
        self.inbound("A", batch="B-REC", weight=100)
        self.inbound("C", batch="B-OK", weight=100)
        self.repack("SLIP-1", ["A", "C"], [
            {"seal": "P", "allocations": [{"input": "A", "weight": 60},
                                          {"input": "C", "weight": 40}]},
            {"seal": "Q", "allocations": [{"input": "C", "weight": 60},
                                          {"input": "A", "weight": 40}]}])

    def test_recall_lists_in_stock_seals_and_blocks_entries(self):
        recall = self.recall("RCL-1", "B-REC")
        seals = {p["seal"] for p in recall["in_stock_seals"]}
        assert seals == {"P", "Q"}  # both outputs carry B-REC
        for seal in ("P", "Q"):
            view = self.get(f"/coldroom/parcels/{seal}")
            assert view["sealed"] is True
            assert view["matched_recalls"] == ["RCL-1"]
        # Repack entry is blocked for a sealed input.
        self.error("POST", "/coldroom/repacks", {
            "op_id": "rp-blocked", "code": "SLIP-2", "site": "COLD",
            "inputs": ["P"],
            "outputs": [{"seal": "R", "allocations": [{"input": "P", "weight": 100}]}]
        }, 409, "parcel_sealed")
        # Delivery entry is blocked too.
        self.error("POST", "/coldroom/deliveries",
                   {"op_id": "d-blocked", "seal": "P", "customer": "C",
                    "receipt": "RP-BLOCK"}, 409, "parcel_sealed")
        assert self.client.get("/coldroom/deliveries/RP-BLOCK")[0] == 404
        assert self.get("/coldroom/parcels/P")["status"] == "in_stock"

    def test_parcel_can_hit_multiple_recalls_and_lifting_one_keeps_others(self):
        self.recall("RCL-1", "B-REC", op_id="r1")
        self.recall("RCL-2", "B-OK", op_id="r2")
        p = self.get("/coldroom/parcels/P")
        assert sorted(p["matched_recalls"]) == ["RCL-1", "RCL-2"]
        # Both recalls name P as an in-stock affected seal.
        assert {x["seal"] for x in self.get("/coldroom/recalls/RCL-1")["in_stock_seals"]} == {"P", "Q"}
        assert {x["seal"] for x in self.get("/coldroom/recalls/RCL-2")["in_stock_seals"]} == {"P", "Q"}
        # Lift RCL-1: P still sealed by RCL-2 and both entries stay blocked.
        lifted = self.lift("RCL-1", op_id="lift1")
        assert lifted["status"] == "lifted" and lifted["active"] is False
        p = self.get("/coldroom/parcels/P")
        assert p["sealed"] is True and p["matched_recalls"] == ["RCL-2"]
        self.error("POST", "/coldroom/deliveries",
                   {"op_id": "d-still", "seal": "P", "customer": "C",
                    "receipt": "RP-STILL"}, 409, "parcel_sealed")
        # Lift the last recall: the parcel is free and can be delivered.
        self.lift("RCL-2", op_id="lift2")
        assert self.get("/coldroom/parcels/P")["sealed"] is False
        self.deliver("P", receipt="RP-FREE", op_id="d-free")
        assert self.get("/coldroom/deliveries/RP-FREE")["seal"] == "P"

    def test_duplicate_recall_code_and_double_lift(self):
        self.recall("RCL-1", "B-REC")
        self.error("POST", "/coldroom/recalls",
                   {"op_id": "r-dup", "code": "RCL-1", "batch": "B-OK"},
                   409, "recall_exists")
        self.lift("RCL-1")
        self.error("POST", "/coldroom/recalls/RCL-1/lift",
                   {"op_id": "lift-again"}, 409, "recall_not_active")

    def test_recall_impact_includes_delivered_receipts_and_chain(self):
        self.deliver("P", customer="ALPHA", receipt="RCPT-P", op_id="d-p")
        self.deliver("Q", customer="BETA", receipt="RCPT-Q", op_id="d-q")
        recall = self.recall("RCL-1", "B-REC")
        receipts = {d["receipt"]: d for d in recall["delivered_receipts"]}
        assert set(receipts) == {"RCPT-P", "RCPT-Q"}
        entry = receipts["RCPT-P"]
        assert entry["customer"] == "ALPHA" and entry["seal"] == "P"
        assert entry["source_batches"] == ["B-OK", "B-REC"]
        assert entry["chain_edges"], "recall impact must carry the source chain"
        # The delivery view exposes per-recall comparison state.
        dv = self.get("/coldroom/deliveries/RCPT-P")
        state = next(r for r in dv["recalls"] if r["recall"] == "RCL-1")
        assert state["current_hit"] is True
        assert state["last_notice_kind"] is None
        assert state["desired_todo"] == "recall"

    def test_unknown_recall_and_todo_routes_are_404(self):
        self.get("/coldroom/recalls/NOPE", 404)
        self.get("/coldroom/todos/999", 404)


class TestDeliveryRules(ColdRoomCase):
    def setUp(self):
        super().setUp()
        self.station()
        self.inbound("A", batch="B1", weight=10)
        self.repack("SLIP-1", ["A"], [
            {"seal": "P", "allocations": [{"input": "A", "weight": 10}]}])

    def test_delivery_records_customer_and_unique_receipt_and_locks_parcel(self):
        d = self.deliver("P", customer="Co-op Shop", receipt="R-001")
        assert d["receipt"] == "R-001"
        assert d["customer"] == "Co-op Shop"
        assert d["seal"] == "P"
        assert d["source_batches"] == ["B1"]
        assert self.get("/coldroom/parcels/P")["status"] == "delivered"
        assert self.get("/coldroom/deliveries/R-001")["customer"] == "Co-op Shop"
        assert {x["receipt"] for x in self.get("/coldroom/deliveries")["items"]} == {"R-001"}

    def test_receipt_unique_and_parcel_cannot_be_delivered_twice(self):
        self.deliver("P", receipt="R-1")
        self.error("POST", "/coldroom/deliveries",
                   {"op_id": "d-dup-receipt", "seal": "P", "customer": "C2",
                    "receipt": "R-1"}, 409, "receipt_exists")
        self.error("POST", "/coldroom/deliveries",
                   {"op_id": "d-again", "seal": "P", "customer": "C2",
                    "receipt": "R-2"}, 409, "parcel_already_delivered")

    def test_delivering_consumed_input_is_rejected(self):
        # A itself was consumed by SLIP-1.
        self.error("POST", "/coldroom/deliveries",
                   {"op_id": "d-a", "seal": "A", "customer": "C",
                    "receipt": "R-A"}, 409, "parcel_used_in_repack")

    def test_delivery_op_id_replay(self):
        payload = {"op_id": "del-idem", "seal": "P", "customer": "C",
                   "receipt": "R-IDEM"}
        first = self.expect("POST", "/coldroom/deliveries", payload, 201)
        second = self.expect("POST", "/coldroom/deliveries", payload, 201)
        assert second["receipt"] == first["receipt"] == "R-IDEM"
        assert len(self.get("/coldroom/deliveries")["items"]) == 1


class TestNotificationStateMachine(ColdRoomCase):
    """The (recall, receipt) comparison and todo id lifecycle."""

    def _cross_written_world(self):
        """A(B-REC,100) + C(B-OK,100); rev1 cross-writes X<-C, Y<-A.

        X is delivered to ALPHA (RX), Y to BETA (RY).  Under the wrong slip
        only Y hits recall RCL-1(B-REC).
        """
        self.station()
        self.inbound("A", batch="B-REC", weight=100)
        self.inbound("C", batch="B-OK", weight=100)
        self.repack("SLIP-1", ["A", "C"], [
            {"seal": "X", "allocations": [{"input": "C", "weight": 100}]},
            {"seal": "Y", "allocations": [{"input": "A", "weight": 100}]}],
            op_id="rp-cross")
        self.deliver("X", customer="ALPHA", receipt="RX", op_id="d-x")
        self.deliver("Y", customer="BETA", receipt="RY", op_id="d-y")
        self.recall("RCL-1", "B-REC", op_id="r1")

    def test_recall_todo_created_for_each_hit_pair(self):
        self._cross_written_world()
        todos = self.open_todos()
        assert len(todos) == 1
        todo = todos[0]
        assert todo["kind"] == "recall" and todo["status"] == "open"
        assert todo["recall"]["code"] == "RCL-1"
        assert todo["delivery"]["receipt"] == "RY"
        assert todo["current_hit"] is True
        assert todo["last_notice_kind"] is None
        assert todo["code"] == f"TODO-{todo['id']:06d}"

    def test_confirm_recall_is_recorded_and_replay_returns_original(self):
        self._cross_written_world()
        todo = self.find_open_todo(receipt="RY", kind="recall")
        first = self.confirm(todo["id"], by="LIN")
        assert first["confirmation"]["kind"] == "recall"
        assert first["confirmation"]["confirmed_by"] == "LIN"
        assert first["todo"]["status"] == "confirmed"
        cid = first["confirmation"]["id"]
        # Confirmation record is queryable.
        confs = self.get("/coldroom/confirmations")["items"]
        assert [c["id"] for c in confs] == [cid]
        assert confs[0]["receipt"] == "RY" and confs[0]["recall"] == "RCL-1"
        # Re-sending the same id returns the original result verbatim.
        again = self.post(f"/coldroom/todos/{todo['id']}/confirm", {})
        assert again["confirmation"]["id"] == cid
        assert again["confirmation"]["confirmed_at"] == \
            first["confirmation"]["confirmed_at"]
        # The todo is no longer open.
        assert self.open_todos() == []
        assert self.get(f"/coldroom/todos/{todo['id']}")["status"] == "confirmed"

    def test_correction_after_recall_notice_generates_correction_todo(self):
        self._cross_written_world()
        recall_todo = self.find_open_todo(receipt="RY", kind="recall")
        self.confirm(recall_todo["id"])
        # Fix the cross-write: X<-A (now recalled), Y<-C (now clean).
        corrected = self.correction("SLIP-1", ["A", "C"], [
            {"seal": "X", "allocations": [{"input": "A", "weight": 100}]},
            {"seal": "Y", "allocations": [{"input": "C", "weight": 100}]}],
            op_id="c1")
        assert corrected["revision"] == 2
        by_receipt = {t["delivery"]["receipt"]: t for t in self.open_todos()}
        assert set(by_receipt) == {"RX", "RY"}
        assert by_receipt["RX"]["kind"] == "recall"      # X newly carries B-REC
        assert by_receipt["RY"]["kind"] == "correction"  # Y no longer hits
        assert by_receipt["RY"]["last_notice_kind"] == "recall"
        # The already-confirmed recall id replays its ORIGINAL result even now.
        replay = self.post(f"/coldroom/todos/{recall_todo['id']}/confirm", {})
        assert replay["confirmation"]["kind"] == "recall"
        # Confirm the correction notice.
        corr_todo = by_receipt["RY"]
        confirmed = self.confirm(corr_todo["id"], by="WANG")
        assert confirmed["confirmation"]["kind"] == "correction"
        # RY pair is settled; RX recall todo remains open.
        remaining = self.open_todos()
        assert [t["delivery"]["receipt"] for t in remaining] == ["RX"]
        ry_view = self.get("/coldroom/deliveries/RY")
        state = next(r for r in ry_view["recalls"] if r["recall"] == "RCL-1")
        assert state["current_hit"] is False
        assert state["last_notice_kind"] == "correction"
        assert state["desired_todo"] is None

    def test_unneeded_todo_invalidated_and_recurrence_gets_new_id(self):
        self.station()
        self.inbound("A", batch="B-REC", weight=100)
        self.inbound("C", batch="B-OK", weight=100)
        self.repack("SLIP-1", ["A", "C"], [
            {"seal": "P", "allocations": [{"input": "A", "weight": 100}]},
            {"seal": "Q", "allocations": [{"input": "C", "weight": 100}]}],
            op_id="rp1")
        self.deliver("P", receipt="RP", op_id="d-p")
        self.recall("RCL-1", "B-REC", op_id="r1")
        old = self.find_open_todo(receipt="RP", kind="recall")
        old_id = old["id"]
        # Before anyone confirms, swap connectivity so P is clean: the open
        # recall todo is no longer needed and is invalidated.
        self.correction("SLIP-1", ["A", "C"], [
            {"seal": "P", "allocations": [{"input": "C", "weight": 100}]},
            {"seal": "Q", "allocations": [{"input": "A", "weight": 100}]}],
            op_id="c-far")
        old_view = self.get(f"/coldroom/todos/{old_id}")
        assert old_view["status"] == "invalidated"
        assert old_view["invalidate_reason"] == "no_longer_needed"
        assert self.open_todos() == []
        # Confirming the stale id is rejected.
        err = self.error("POST", f"/coldroom/todos/{old_id}/confirm",
                         {"confirmed_by": "LIN"}, 409, "todo_invalidated")
        assert err["details"]["todo"] == f"TODO-{old_id:06d}"
        # Swap back: the same recall need reappears as a NEW todo id.
        self.correction("SLIP-1", ["A", "C"], [
            {"seal": "P", "allocations": [{"input": "A", "weight": 100}]},
            {"seal": "Q", "allocations": [{"input": "C", "weight": 100}]}],
            op_id="c-back")
        new = self.find_open_todo(receipt="RP", kind="recall")
        assert new["id"] != old_id
        # The old id still cannot confirm the new todo.
        self.error("POST", f"/coldroom/todos/{old_id}/confirm",
                   {"confirmed_by": "LIN"}, 409, "todo_invalidated")
        ok = self.confirm(new["id"])
        assert ok["confirmation"]["kind"] == "recall"
        # The new id replays.
        assert self.post(f"/coldroom/todos/{new['id']}/confirm",
                         {})["confirmation"]["id"] == ok["confirmation"]["id"]

    def test_lifting_recall_after_recall_notice_creates_correction_todo(self):
        self.station()
        self.inbound("A", batch="B-REC", weight=10)
        self.repack("SLIP-1", ["A"], [
            {"seal": "P", "allocations": [{"input": "A", "weight": 10}]}])
        self.deliver("P", customer="C", receipt="R1")
        self.recall("RCL-1", "B-REC")
        t = self.find_open_todo(receipt="R1", kind="recall")
        self.confirm(t["id"])
        self.lift("RCL-1")
        corr = self.find_open_todo(receipt="R1", kind="correction")
        assert corr["current_hit"] is False
        assert corr["last_notice_kind"] == "recall"
        done = self.confirm(corr["id"], by="LIN")
        assert done["confirmation"]["kind"] == "correction"
        assert self.open_todos() == []

    def test_two_recalls_are_independent_pairs(self):
        self.station()
        self.inbound("A", batch="B1", weight=10)
        self.inbound("C", batch="B2", weight=10)
        self.repack("SLIP-1", ["A", "C"], [
            {"seal": "P", "allocations": [{"input": "A", "weight": 10},
                                          {"input": "C", "weight": 10}]}])
        self.deliver("P", receipt="R1")
        self.recall("R1", "B1", op_id="r1")
        self.recall("R2", "B2", op_id="r2")
        todos = self.open_todos()
        assert {t["recall"]["code"] for t in todos} == {"R1", "R2"}
        # Confirm only R1's notice; R2's todo stays open.
        t1 = self.find_open_todo(receipt="R1", recall="R1")
        self.confirm(t1["id"])
        remaining = self.open_todos()
        assert len(remaining) == 1 and remaining[0]["recall"]["code"] == "R2"
        # Lift R1: its pair now needs a correction; R2 unaffected.
        self.lift("R1", op_id="lift1")
        todos = self.open_todos()
        assert {(t["recall"]["code"], t["kind"]) for t in todos} == {
            ("R2", "recall"), ("R1", "correction")}

    def test_todo_filters_and_alias_routes(self):
        self._cross_written_world()
        todo = self.find_open_todo(receipt="RY")
        self.confirm(todo["id"])
        self.correction("SLIP-1", ["A", "C"], [
            {"seal": "X", "allocations": [{"input": "A", "weight": 100}]},
            {"seal": "Y", "allocations": [{"input": "C", "weight": 100}]}],
            op_id="c1")
        # Canonical and alias routes expose the same todos.
        assert self.get("/coldroom/todos?status=open")["items"]
        assert self.get("/notification-todos?status=open")["items"]
        assert self.get("/coldroom/notification-todos?status=open")["items"]
        filtered = self.get("/coldroom/todos?kind=correction&receipt=RY")["items"]
        assert len(filtered) == 1 and filtered[0]["kind"] == "correction"
        # Top-level resource aliases work for recalls/deliveries/repacks.
        assert self.get("/recalls/RCL-1")["code"] == "RCL-1"
        assert self.get("/deliveries/RY")["receipt"] == "RY"
        assert self.get("/repacks/SLIP-1")["code"] == "SLIP-1"
        assert self.get("/parcels/Y")["seal"] == "Y"
        assert self.get("/supply-batches")["items"]


class TestCorrectionKeepsLaterHistoryValid(ColdRoomCase):
    def test_later_repack_and_delivery_survive_and_lineage_is_rejudged(self):
        self.station()
        self.inbound("A", batch="B-REC", weight=100)
        self.inbound("C", batch="B-OK", weight=100)
        # Wrong cross-write: X recorded as C-only, Y as A-only.
        self.repack("SLIP-1", ["A", "C"], [
            {"seal": "X", "allocations": [{"input": "C", "weight": 100}]},
            {"seal": "Y", "allocations": [{"input": "A", "weight": 100}]}],
            op_id="rp1")
        # A later repack consumes X alone and creates Z; then Z is delivered.
        self.repack("SLIP-2", ["X"], [
            {"seal": "Z", "allocations": [{"input": "X", "weight": 100}]}],
            op_id="rp2")
        self.deliver("Z", customer="GAMMA", receipt="RZ", op_id="d-z")
        self.recall("RCL-1", "B-REC", op_id="r1")
        # Under the wrong slip Z (via X) is clean; Y in stock is the hit seal.
        assert self.get("/coldroom/parcels/Z")["source_batches"] == ["B-OK"]
        recall = self.get("/coldroom/recalls/RCL-1")
        assert [p["seal"] for p in recall["in_stock_seals"]] == ["Y"]
        assert recall["delivered_receipts"] == []
        assert self.open_todos() == []
        # Correct SLIP-1: X now comes from recalled A; Y from safe C.
        self.correction("SLIP-1", ["A", "C"], [
            {"seal": "X", "allocations": [{"input": "A", "weight": 100}]},
            {"seal": "Y", "allocations": [{"input": "C", "weight": 100}]}],
            op_id="c1")
        # SLIP-2 and the delivery remain exactly as they happened.
        slip2 = self.get("/coldroom/repacks/SLIP-2")
        assert slip2["revision"] == 1
        assert slip2["inputs"][0]["seal"] == "X"
        assert slip2["outputs"][0]["seal"] == "Z"
        assert self.get("/coldroom/deliveries/RZ")["customer"] == "GAMMA"
        # Descendant source is re-judged: Z now carries B-REC and a recall todo
        # appears for the original receipt RZ.
        assert self.get("/coldroom/parcels/Z")["source_batches"] == ["B-REC"]
        recall = self.get("/coldroom/recalls/RCL-1")
        assert [p["seal"] for p in recall["in_stock_seals"]] == []
        assert [d["receipt"] for d in recall["delivered_receipts"]] == ["RZ"]
        todo = self.find_open_todo(receipt="RZ", kind="recall")
        assert todo is not None
        chain = self.get("/coldroom/parcels/Z/chain")
        assert {(e["slip"], e["revision"]) for e in chain["edges"]} == {
            ("SLIP-2", 1), ("SLIP-1", 2)}

    def test_correction_rejects_changed_seal_sets_and_margins(self):
        self.station()
        self.inbound("A", batch="B1", weight=100)
        self.inbound("C", batch="B2", weight=50)
        self.repack("SLIP-1", ["A", "C"], [
            {"seal": "X", "allocations": [{"input": "A", "weight": 100}]},
            {"seal": "Y", "allocations": [{"input": "C", "weight": 50}]}],
            op_id="rp1")
        # Drop an original output seal.
        self.error("POST", "/coldroom/repacks/SLIP-1/corrections", {
            "op_id": "c-bad-seals", "inputs": ["A", "C"],
            "outputs": [{"seal": "X",
                         "allocations": [{"input": "A", "weight": 100}]}]
        }, 409, "slip_seals_mismatch")
        # Change a preserved output total.
        self.error("POST", "/coldroom/repacks/SLIP-1/corrections", {
            "op_id": "c-bad-margin", "inputs": ["A", "C"],
            "outputs": [{"seal": "X", "allocations": [
                {"input": "A", "weight": 90}, {"input": "C", "weight": 10}]},
                {"seal": "Y", "allocations": [{"input": "C", "weight": 40}]}]
        }, 409, "weight_mismatch")
        # The failed correction did not advance the revision or alter matrix.
        slip = self.get("/coldroom/repacks/SLIP-1")
        assert slip["revision"] == 1
        assert len(slip["revisions"]) == 1

    def test_correction_history_is_kept_and_op_id_replays(self):
        self.station()
        self.inbound("A", batch="B1", weight=100)
        self.inbound("C", batch="B2", weight=100)
        self.repack("SLIP-1", ["A", "C"], [
            {"seal": "X", "allocations": [{"input": "A", "weight": 100}]},
            {"seal": "Y", "allocations": [{"input": "C", "weight": 100}]}],
            op_id="rp1")
        body = {"op_id": "c-fix", "inputs": ["A", "C"],
                "outputs": [{"seal": "X", "allocations": [
                    {"input": "A", "weight": 60}, {"input": "C", "weight": 40}]},
                    {"seal": "Y", "allocations": [
                        {"input": "A", "weight": 40}, {"input": "C", "weight": 60}]}]}
        first = self.post("/coldroom/repacks/SLIP-1/corrections", body, 200)
        assert first["revision"] == 2
        second = self.post("/coldroom/repacks/SLIP-1/corrections", body, 200)
        assert second["revision"] == 2  # op replay, no third revision
        slip = self.get("/coldroom/repacks/SLIP-1")
        assert [r["revision"] for r in slip["revisions"]] == [1, 2]
        rev1 = next(r for r in slip["revisions"] if r["revision"] == 1)
        rev2 = next(r for r in slip["revisions"] if r["revision"] == 2)
        assert rev1["outputs"][0]["allocations"] == [
            {"input": "A", "weight": 100}]
        assert rev2["outputs"][0]["allocations"] == [
            {"input": "A", "weight": 60}, {"input": "C", "weight": 40}]


class TestRestartPersistence(ColdRoomCase):
    def test_all_evidence_todos_and_confirmations_survive_restart(self):
        self.station()
        self.inbound("A", batch="B-REC", weight=100, op_id="in-a")
        self.inbound("C", batch="B-OK", weight=100, op_id="in-c")
        self.repack("SLIP-1", ["A", "C"], [
            {"seal": "X", "allocations": [{"input": "C", "weight": 100}]},
            {"seal": "Y", "allocations": [{"input": "A", "weight": 100}]}],
            op_id="rp1")
        self.deliver("X", receipt="RX", op_id="d-x")
        self.deliver("Y", receipt="RY", op_id="d-y")
        self.recall("RCL-1", "B-REC", op_id="r1")
        todo = self.find_open_todo(receipt="RY", kind="recall")
        confirmed = self.confirm(todo["id"])
        cid = confirmed["confirmation"]["id"]

        self.restart()

        # Everything is still queryable.
        assert self.get("/health")["status"] == "ok"
        assert self.get("/coldroom/repacks/SLIP-1")["revision"] == 1
        assert self.get("/coldroom/deliveries/RY")["receipt"] == "RY"
        confs = self.get("/coldroom/confirmations")["items"]
        assert len(confs) == 1 and confs[0]["id"] == cid
        # Replaying the confirmed id after restart returns the original result.
        replay = self.post(f"/coldroom/todos/{todo['id']}/confirm", {})
        assert replay["confirmation"]["id"] == cid
        # The correction lands after restart and produces the correction todo.
        self.correction("SLIP-1", ["A", "C"], [
            {"seal": "X", "allocations": [{"input": "A", "weight": 100}]},
            {"seal": "Y", "allocations": [{"input": "C", "weight": 100}]}],
            op_id="c1")
        corr = self.find_open_todo(receipt="RY", kind="correction")
        self.confirm(corr["id"], by="AFTER-RESTART")
        assert len(self.get("/coldroom/confirmations")["items"]) == 2
        # The fixed chain is visible after restart too.
        chain = self.get("/coldroom/parcels/Y/chain")
        assert chain["source_batches"] == ["B-OK"]
        assert chain["edges"][0]["revision"] == 2


class TestConcurrency(ColdRoomCase):
    def test_same_parcel_delivered_by_only_one_thread(self):
        self.station()
        self.inbound("A", batch="B1", weight=10)
        self.repack("SLIP-1", ["A"], [
            {"seal": "P", "allocations": [{"input": "A", "weight": 10}]}])
        results = []

        def deliver(i):
            code, body = self.client.post("/coldroom/deliveries", {
                "op_id": f"conc-d-{i}", "seal": "P",
                "customer": f"C{i}", "receipt": f"R-CONC-{i}"})
            results.append((code, body))

        threads = [threading.Thread(target=deliver, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        winners = [r for r in results if r[0] == 201]
        assert len(winners) == 1, results
        assert self.get("/coldroom/parcels/P")["status"] == "delivered"
        assert len(self.get("/coldroom/deliveries")["items"]) == 1

    def test_same_input_group_consumed_by_only_one_repack(self):
        self.station()
        self.inbound("A", batch="B1", weight=10)
        results = []

        def repack(i):
            code, body = self.client.post("/coldroom/repacks", {
                "op_id": f"conc-rp-{i}", "code": f"SLIP-C{i}", "site": "COLD",
                "inputs": ["A"],
                "outputs": [{"seal": f"P{i}",
                             "allocations": [{"input": "A", "weight": 10}]}]})
            results.append((code, body))

        threads = [threading.Thread(target=repack, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        winners = [r for r in results if r[0] == 201]
        assert len(winners) == 1, [(c, b.get("error", {}).get("code")) for c, b in results]
        assert self.get("/coldroom/parcels/A")["status"] == "consumed"
        # Exactly one output parcel exists.
        parcels = self.get("/coldroom/parcels?kind=output")["items"]
        assert len(parcels) == 1
