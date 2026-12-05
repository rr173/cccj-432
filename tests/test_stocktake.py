"""End-to-end tests for shelf stocktaking and shortage-loss freezes.

Run with the project runner::

    python3 -I run_tests.py stocktake

Every test spins up the real HTTP server on an ephemeral port and a fresh
SQLite file, so routing, transactions, idempotent op_id replay, restart
persistence and concurrency are all exercised over HTTP.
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


class StocktakeCase(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.tmpdir, "stocktake.sqlite3")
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

    # -- fixtures -----------------------------------------------------------

    def station(self, code="COLD", cold_room=True):
        self.post("/stations", {"code": code, "name": f"Station {code}",
                                "cold_room": cold_room}, 201)

    def shelf(self, code, site="COLD", op_id=None, status=201):
        payload = {"op_id": op_id or f"shelf-{code}-{status}",
                   "code": code, "site": site}
        return self.post("/coldroom/shelves", payload, status)

    def inbound(self, seal, batch="B1", weight=100, site="COLD", op_id=None):
        payload = {"op_id": op_id or f"in-{seal}", "site": site,
                   "batch": batch, "seal": seal, "weight": weight}
        return self.post("/coldroom/inbound", payload, 201)

    def place(self, seal, shelf_code, op_id=None, status=200):
        payload = {"op_id": op_id or f"place-{seal}-{shelf_code}",
                   "seal": seal, "shelf": shelf_code}
        return self.post("/coldroom/shelves/place", payload, status)

    def parcel(self, seal):
        return self.get(f"/coldroom/parcels/{seal}")

    def open_round(self, shelf_code, code=None, op_id=None, status=201):
        payload = {"op_id": op_id or f"open-{shelf_code}-{code or 'auto'}",
                   "shelf": shelf_code}
        if code:
            payload["code"] = code
        return self.post("/coldroom/stocktake/rounds", payload, status)

    def scan(self, round_ref, seal, op_id=None, status=201, **extra):
        payload = {"op_id": op_id or f"scan-{round_ref}-{seal}", "seal": seal}
        payload.update(extra)
        return self.post(f"/coldroom/stocktake/rounds/{round_ref}/scans",
                         payload, status)

    def close(self, round_ref, op_id=None, status=200):
        return self.post(f"/coldroom/stocktake/rounds/{round_ref}/close",
                         {"op_id": op_id or f"close-{round_ref}", "by": "LIN"},
                         status)

    def freeze(self, round_ref, seal, op_id=None, status=201, **extra):
        payload = {"op_id": op_id or f"fz-{round_ref}-{seal}", "seal": seal,
                   "by": "SUPERVISOR"}
        payload.update(extra)
        return self.post(f"/coldroom/stocktake/rounds/{round_ref}/freezes",
                         payload, status)

    def recover(self, freeze_ref, op_id=None, status=200, **extra):
        payload = {"op_id": op_id or f"rec-{freeze_ref}", "by": "STAFF"}
        payload.update(extra)
        return self.post(f"/coldroom/stocktake/freezes/{freeze_ref}/recover",
                         payload, status)

    def deliver(self, seal, receipt=None, status=201):
        receipt = receipt or f"RCPT-{seal}"
        return self.post("/coldroom/deliveries",
                         {"op_id": f"del-{receipt}", "seal": seal,
                          "customer": "CUST", "receipt": receipt}, status)

    def repack_one(self, slip, in_seal, out_seal, weight=100, status=201):
        return self.post("/coldroom/repacks", {
            "op_id": f"rp-{slip}", "code": slip, "site": "COLD",
            "inputs": [in_seal],
            "outputs": [{"seal": out_seal,
                         "allocations": [{"input": in_seal, "weight": weight}]}],
        }, status)

    def item_map(self, round_view):
        return {item["seal"]: item for item in round_view["items"]}

    def scan_map(self, round_view):
        return {s["seal"]: s for s in round_view["scans"]}


class TestShelfAndPlacement(StocktakeCase):
    def test_shelf_registration_is_idempotent_and_lists_parcels(self):
        self.station()
        first = self.shelf("A1")
        assert first["code"] == "A1" and first["site"] == "COLD"
        again = self.shelf("A1", status=200)
        assert again["parcels_on_shelf"] == 0
        shelves = self.get("/coldroom/shelves?site=COLD")["items"]
        assert [s["code"] for s in shelves] == ["A1"]
        self.error("POST", "/coldroom/shelves",
                   {"op_id": "ghost", "code": "X", "site": "NOPE"},
                   404, "not_found")

    def test_place_move_and_same_shelf_reregister_is_noop(self):
        self.station()
        self.shelf("A")
        self.shelf("B")
        self.inbound("P1")
        # Fresh inbound parcels are unracked.
        view = self.parcel("P1")
        assert view["location_kind"] == "unracked" and view["shelf"] is None
        placed = self.place("P1", "A")
        assert placed["shelf"] == "A" and placed["moved"] is False
        stay_id = placed["stay_id"]
        # Re-registering on the very same shelf changes nothing.
        again = self.place("P1", "A")
        assert again["stay_id"] == stay_id and again["moved"] is False
        # Moving to another shelf opens a new stay.
        moved = self.place("P1", "B")
        assert moved["moved"] is True and moved["stay_id"] != stay_id
        shelf_a = self.get("/coldroom/shelves/A")
        shelf_b = self.get("/coldroom/shelves/B")
        assert shelf_a["parcels"] == []
        assert [p["seal"] for p in shelf_b["parcels"]] == ["P1"]
        view = self.parcel("P1")
        assert view["location_kind"] == "shelf" and view["shelf"] == "B"

    def test_placement_requires_same_site_and_in_stock_parcel(self):
        self.station("COLD")
        self.station("MARKET", cold_room=False)
        self.shelf("A", site="COLD")
        self.shelf("M1", site="MARKET")
        self.inbound("P1")
        self.error("POST", "/coldroom/shelves/place",
                   {"op_id": "p1", "seal": "P1", "shelf": "M1"},
                   409, "wrong_site")
        self.place("P1", "A")
        self.deliver("P1")
        self.error("POST", "/coldroom/shelves/place",
                   {"op_id": "p2", "seal": "P1", "shelf": "A"},
                   409, "parcel_not_in_stock")
        self.error("POST", "/coldroom/shelves/place",
                   {"op_id": "p3", "seal": "GHOST", "shelf": "A"},
                   404, "not_found")

    def test_delivery_and_consumption_take_parcels_off_the_shelf(self):
        self.station()
        self.shelf("A")
        self.inbound("D1")
        self.inbound("C1", weight=50)
        self.place("D1", "A")
        self.place("C1", "A")
        self.deliver("D1")
        view = self.parcel("D1")
        assert view["location_kind"] == "delivered" and view["shelf"] is None
        self.repack_one("SLIP-1", "C1", "OUT-1", weight=50)
        view = self.parcel("C1")
        assert view["location_kind"] == "consumed" and view["shelf"] is None
        # The repack output is a fresh, unracked parcel.
        out = self.parcel("OUT-1")
        assert out["location_kind"] == "unracked"
        assert self.get("/coldroom/shelves/A")["parcels"] == []


class TestScanClassification(StocktakeCase):
    def test_four_scan_classes_are_distinguished_and_frozen(self):
        self.station()
        self.shelf("A")
        self.shelf("B")
        self.inbound("ON")
        self.inbound("ELSE")
        self.inbound("UNRACKED")
        self.inbound("GONE")
        self.inbound("USED", weight=10)
        self.place("ON", "A")
        self.place("ELSE", "B")
        self.place("GONE", "A")
        self.place("USED", "A")
        self.deliver("GONE")
        self.repack_one("SLIP-U", "USED", "U-OUT", weight=10)
        round_ref = self.open_round("A", code="R-1")["code"]

        on = self.scan(round_ref, "ON")
        assert on["classification"] == "on_shelf" and on["valid"] is True
        assert on["snapshot"]["shelf"] == "A"

        other = self.scan(round_ref, "ELSE")
        assert other["classification"] == "other_location"
        assert other["valid"] is False and other["snapshot"]["shelf"] == "B"

        unracked = self.scan(round_ref, "UNRACKED")
        assert unracked["classification"] == "other_location"
        assert unracked["snapshot"]["location"] == "unracked"

        unknown = self.scan(round_ref, "GHOST-SEAL")
        assert unknown["classification"] == "unknown_seal"
        assert unknown["parcel_id"] is None and unknown["valid"] is False

        delivered = self.scan(round_ref, "GONE")
        assert delivered["classification"] == "delivered_or_consumed"
        consumed = self.scan(round_ref, "USED")
        assert consumed["classification"] == "delivered_or_consumed"

        # Later book movement must not rewrite an accepted scan.
        self.place("UNRACKED", "A")
        stored = self.scan_map(self.get(f"/stocktakes/{round_ref}"))["UNRACKED"]
        assert stored["classification"] == "other_location"
        assert stored["snapshot"]["location"] == "unracked"
        now_valid = self.scan(round_ref, "UNRACKED", op_id="scan-unracked-now")
        assert now_valid["classification"] == "on_shelf" and now_valid["valid"]

    def test_closed_round_rejects_scans_and_unknown_round_404(self):
        self.station()
        self.shelf("A")
        round_ref = self.open_round("A", code="R-1")["code"]
        self.close(round_ref)
        self.error("POST", f"/coldroom/stocktake/rounds/{round_ref}/scans",
                   {"op_id": "late", "seal": "X"}, 409, "round_not_open")
        self.error("POST", "/coldroom/stocktake/rounds/NO-SUCH/scans",
                   {"op_id": "x", "seal": "X"}, 404, "not_found")


class TestClosingSemantics(StocktakeCase):
    def _shelf_with_history(self):
        self.station()
        self.shelf("A")
        self.shelf("B")
        # P1 and P2 are on the shelf before the round opens.
        self.inbound("P1")
        self.inbound("P2")
        self.inbound("P5")
        self.place("P1", "A")
        self.place("P2", "A")
        self.place("P5", "A")
        round_ref = self.open_round("A", code="R-1")["code"]
        # P1 is counted; P2 is never scanned.
        self.scan(round_ref, "P1", op_id="scan-p1")
        # P3 arrives on the shelf while the round is open.
        self.inbound("P3")
        self.place("P3", "A", op_id="place-p3")
        # P5 leaves the shelf and comes back: its new stay needs a recount.
        self.place("P5", "B", op_id="move-p5-b")
        self.place("P5", "A", op_id="move-p5-a")
        # An off-book seal is scanned and must be counted separately.
        self.scan(round_ref, "OFF-BOOK", op_id="scan-offbook")
        return round_ref

    def test_verified_shortage_and_recount_at_closing(self):
        round_ref = self._shelf_with_history()
        result = self.close(round_ref)
        items = self.item_map(result)
        assert items["P1"]["classification"] == "verified"
        assert items["P1"]["verified_scan_id"] is not None
        assert items["P2"]["classification"] == "shortage_candidate"
        assert items["P2"]["present_at_open"] is True
        assert items["P3"]["classification"] == "recount"
        assert items["P3"]["present_at_open"] is False
        assert items["P5"]["classification"] == "recount"
        assert items["P5"]["present_at_open"] is False
        counts = result["counts"]
        assert counts == {"verified": 1, "shortage_candidates": 1,
                          "recount": 2, "offbook_scans": 1}
        # The frozen result survives later book movement.
        self.place("P2", "B", op_id="move-p2-after-close")
        again = self.get(f"/stocktakes/{round_ref}")
        assert again["status"] == "closed"
        assert self.item_map(again)["P2"]["classification"] == "shortage_candidate"
        assert again["result"]["items"] == result["result"]["items"]

    def test_scan_before_leaving_does_not_verify_the_returned_stay(self):
        self.station()
        self.shelf("A")
        self.shelf("B")
        self.inbound("P")
        self.place("P", "A")
        round_ref = self.open_round("A", code="R-1")["code"]
        self.scan(round_ref, "P")  # valid for the first stay
        self.place("P", "B", op_id="p-b")
        self.place("P", "A", op_id="p-a2")  # brand-new stay, no scan
        result = self.close(round_ref)
        assert self.item_map(result)["P"]["classification"] == "recount"

    def test_overlapping_rounds_are_independent(self):
        self.station()
        self.shelf("A")
        self.inbound("P1")
        self.inbound("P2")
        self.place("P1", "A")
        self.place("P2", "A")
        r1 = self.open_round("A", code="R-1")["code"]
        r2 = self.open_round("A", code="R-2")["code"]
        self.scan(r1, "P1", op_id="r1-p1")
        self.scan(r2, "P2", op_id="r2-p2")
        res1 = self.close(r1)
        res2 = self.close(r2)
        i1, i2 = self.item_map(res1), self.item_map(res2)
        assert i1["P1"]["classification"] == "verified"
        assert i1["P2"]["classification"] == "shortage_candidate"
        assert i2["P2"]["classification"] == "verified"
        assert i2["P1"]["classification"] == "shortage_candidate"

    def test_closing_twice_is_conflict_and_keeps_first_result(self):
        self.station()
        self.shelf("A")
        self.inbound("P1")
        self.place("P1", "A")
        round_ref = self.open_round("A", code="R-1")["code"]
        first = self.close(round_ref)
        self.error("POST", f"/coldroom/stocktake/rounds/{round_ref}/close",
                   {"op_id": "again"}, 409, "round_not_open")
        assert self.get(f"/stocktakes/{round_ref}")["closed_at"] == \
            first["closed_at"]


class TestShortageFreezeAndRecovery(StocktakeCase):
    def _round_with_shortage(self, seal="P2", round_code="R-1"):
        self.station()
        self.shelf("A")
        self.inbound("P1")
        self.inbound(seal)
        self.place("P1", "A")
        self.place(seal, "A")
        round_ref = self.open_round("A", code=round_code)["code"]
        self.scan(round_ref, "P1", op_id="scan-p1")
        self.close(round_ref)
        return round_ref

    def test_freeze_blocks_move_delivery_and_repack(self):
        round_ref = self._round_with_shortage()
        freeze = self.freeze(round_ref, "P2", code="FZ-X1")
        assert freeze["reason"] == "stocktake_loss"
        assert freeze["active"] is True and freeze["source_round"] == round_ref
        view = self.parcel("P2")
        assert view["loss_frozen"] is True
        assert view["active_freeze_codes"] == ["FZ-X1"]
        assert view["freeze_reasons"] == ["stocktake_loss"]
        self.error("POST", "/coldroom/shelves/place",
                   {"op_id": "mv", "seal": "P2", "shelf": "A"},
                   409, "parcel_sealed")
        self.error("POST", "/coldroom/deliveries",
                   {"op_id": "d", "seal": "P2", "customer": "C",
                    "receipt": "R-1"}, 409, "parcel_sealed")
        self.inbound("OTHER", weight=10)
        self.error("POST", "/coldroom/repacks", {
            "op_id": "rp-blocked", "code": "SLIP-BAD", "site": "COLD",
            "inputs": ["P2"],
            "outputs": [{"seal": "OUT",
                         "allocations": [{"input": "P2", "weight": 100}]}]},
            409, "parcel_sealed")
        active = self.get("/coldroom/stocktake/freezes?status=active")["items"]
        assert [f["code"] for f in active] == ["FZ-X1"]

    def test_freeze_refused_unless_parcel_is_a_shortage_candidate(self):
        round_ref = self._round_with_shortage()
        # P1 was verified, not a candidate.
        self.error("POST", f"/coldroom/stocktake/rounds/{round_ref}/freezes",
                   {"op_id": "fz1", "seal": "P1"}, 409,
                   "not_shortage_candidate")
        # A seal that never appears in the round result.
        self.inbound("NEVER")
        self.error("POST", f"/coldroom/stocktake/rounds/{round_ref}/freezes",
                   {"op_id": "fz2", "seal": "NEVER"}, 409,
                   "not_shortage_candidate")
        # The original stocktake record is untouched.
        items = self.item_map(self.get(f"/stocktakes/{round_ref}"))
        assert items["P1"]["classification"] == "verified"
        assert items["P2"]["classification"] == "shortage_candidate"

    def test_freeze_refused_when_the_continuous_stay_changed(self):
        self.station()
        self.shelf("A")
        self.shelf("B")
        self.inbound("P2")
        self.place("P2", "A")
        round_ref = self.open_round("A", code="R-1")["code"]
        self.close(round_ref)
        # The parcel moves after closing: the recorded stay has ended.
        self.place("P2", "B", op_id="move-b")
        self.error("POST", f"/coldroom/stocktake/rounds/{round_ref}/freezes",
                   {"op_id": "fz", "seal": "P2"}, 409, "stay_changed")
        assert self.get("/coldroom/stocktake/freezes")["items"] == []

    def test_freeze_refused_when_another_round_validly_saw_it(self):
        self.station()
        self.shelf("A")
        self.inbound("P2")
        self.place("P2", "A")
        r1 = self.open_round("A", code="R-1")["code"]
        r2 = self.open_round("A", code="R-2")["code"]
        # The second round gains a valid sighting while the first has none.
        self.scan(r2, "P2", op_id="r2-sees-p2")
        self.close(r1)
        err = self.error(
            "POST", f"/coldroom/stocktake/rounds/{r1}/freezes",
            {"op_id": "fz", "seal": "P2"}, 409, "seen_elsewhere")
        assert err["details"]["other_round"] == r2
        assert self.get("/coldroom/stocktake/freezes")["items"] == []

    def test_duplicate_freeze_is_refused_and_keeps_the_original(self):
        round_ref = self._round_with_shortage()
        first = self.freeze(round_ref, "P2", code="FZ-1")
        again = self.error(
            "POST", f"/coldroom/stocktake/rounds/{round_ref}/freezes",
            {"op_id": "fz-again", "seal": "P2"}, 409, "freeze_exists")
        assert again["details"]["freeze"] == "FZ-1"
        freezes = self.get("/coldroom/stocktake/freezes")["items"]
        assert len(freezes) == 1 and freezes[0]["code"] == first["code"]

    def test_recovery_releases_freeze_and_counts_as_sighting(self):
        round_ref = self._round_with_shortage()
        freeze_ref = self.freeze(round_ref, "P2")["code"]
        later = self.open_round("A", code="R-2")["code"]
        recovered = self.recover(freeze_ref, shelf="A")
        assert recovered["status"] == "recovered"
        assert recovered["recovered_at"] is not None
        view = self.parcel("P2")
        assert view["loss_frozen"] is False and view["freeze_reasons"] == []
        # The recovery is a valid sighting for the still-open round.
        round2 = self.get(f"/stocktakes/{later}")
        sighting = self.scan_map(round2)["P2"]
        assert sighting["valid"] is True
        assert sighting["source"] == "recover_sighting"
        closed = self.close(later)
        assert self.item_map(closed)["P2"]["classification"] == "verified"
        # The operations are unblocked once the freeze is gone.
        self.place("P2", "A", op_id="move-after-recover")
        # Re-using a recovered freeze is always rejected.
        self.error(
            "POST", f"/coldroom/stocktake/freezes/{freeze_ref}/recover",
            {"op_id": "rec-again"}, 409, "freeze_not_active")

    def test_recovery_validates_where_the_parcel_was_found(self):
        round_ref = self._round_with_shortage()
        freeze_ref = self.freeze(round_ref, "P2")["code"]
        self.shelf("B")
        self.error(
            "POST", f"/coldroom/stocktake/freezes/{freeze_ref}/recover",
            {"op_id": "rec-wrong", "shelf": "B"}, 409, "wrong_shelf")
        # The freeze stays active after the refused recovery.
        assert self.get(
            f"/coldroom/stocktake/freezes/{freeze_ref}")["active"] is True
        self.recover(freeze_ref, op_id="rec-ok", shelf="A")

    def test_loss_freeze_and_recall_seal_are_independent(self):
        self.station()
        self.shelf("A")
        self.inbound("P2", batch="BATCH-X")
        self.place("P2", "A")
        round_ref = self.open_round("A", code="R-1")["code"]
        self.close(round_ref)
        # Both holds apply at once: a recall seal and a shortage freeze.
        self.post("/coldroom/recalls",
                  {"op_id": "recall-1", "code": "RCL-1", "batch": "BATCH-X"},
                  201)
        self.freeze(round_ref, "P2", code="FZ-1")
        view = self.parcel("P2")
        assert view["sealed"] is True  # recall
        assert view["loss_frozen"] is True  # shortage freeze
        # Releasing the shortage freeze must not bypass the recall.
        self.recover("FZ-1")
        view = self.parcel("P2")
        assert view["loss_frozen"] is False and view["sealed"] is True
        self.error("POST", "/coldroom/deliveries",
                   {"op_id": "d-blocked", "seal": "P2", "customer": "C",
                    "receipt": "R-X"}, 409, "parcel_sealed")
        # Lifting the recall removes the remaining hold.
        self.post("/coldroom/recalls/RCL-1/lift",
                  {"op_id": "lift-1", "by": "officer"}, 200)
        self.deliver("P2", receipt="R-FREE")

    def test_freeze_history_is_fully_queryable(self):
        round_ref = self._round_with_shortage()
        created = self.freeze(round_ref, "P2")
        got = self.get(f"/coldroom/stocktake/freezes/{created['code']}")
        assert got["code"] == created["code"]
        assert got["recorded_shelf"] == "A" and got["current_shelf"] == "A"
        self.recover(created["code"])
        view = self.parcel("P2")
        assert len(view["freezes"]) == 1
        assert view["freezes"][0]["status"] == "recovered"
        assert self.get(
            "/coldroom/stocktake/freezes?status=recovered")["items"][0][
                "code"] == created["code"]


class TestIdempotencyAndRestart(StocktakeCase):
    def test_op_id_replays_first_result_and_conflicts_on_changed_content(self):
        self.station()
        self.shelf("A")
        self.inbound("P1")
        first = self.post("/coldroom/shelves/place",
                          {"op_id": "place-1", "seal": "P1", "shelf": "A"}, 200)
        replay = self.post("/coldroom/shelves/place",
                           {"op_id": "place-1", "seal": "P1", "shelf": "A"}, 200)
        assert replay["stay_id"] == first["stay_id"]
        self.error("POST", "/coldroom/shelves/place",
                   {"op_id": "place-1", "seal": "P1", "shelf": "A",
                    "note": "changed"}, 409, "op_id_conflict")
        round_ref = self.open_round("A", code="R-1", op_id="open-1")["code"]
        scan1 = self.scan(round_ref, "P1", op_id="scan-1")
        assert self.scan(round_ref, "P1", op_id="scan-1")["id"] == scan1["id"]
        closed = self.close(round_ref, op_id="close-1")
        assert self.close(round_ref, op_id="close-1",
                          status=200)["closed_at"] == closed["closed_at"]

    def test_open_rounds_scans_freezes_survive_restart(self):
        self.station()
        self.shelf("A")
        self.shelf("B")
        self.inbound("P1")
        self.inbound("P2")
        self.place("P1", "A")
        self.place("P2", "A")
        round_ref = self.open_round("A", code="R-1")["code"]
        self.scan(round_ref, "P1", op_id="scan-p1")
        self.restart()
        # The open round continues to accept scans after a restart.
        self.scan(round_ref, "P2", op_id="scan-p2-before-close")
        self.close(round_ref, op_id="close-1")
        # P2 was seen before closing, so freeze a parcel whose candidate
        # status survives: move P2 off and back is not needed here -- instead
        # open a second round after restart in which P2 is never scanned.
        second = self.open_round("A", code="R-2", op_id="open-2")["code"]
        self.restart()
        self.close(second, op_id="close-2")
        freeze_ref = self.freeze(second, "P2", op_id="fz-1")["code"]
        self.restart()
        got = self.get(f"/stocktakes/{round_ref}")
        assert got["status"] == "closed" and len(got["scans"]) == 2
        freeze = self.get(f"/coldroom/stocktake/freezes/{freeze_ref}")
        assert freeze["active"] is True
        self.recover(freeze_ref, op_id="rec-1")
        assert self.get(
            f"/coldroom/stocktake/freezes/{freeze_ref}")["status"] == "recovered"
        # Shelf stay history survived as well.
        assert [p["seal"] for p in
                self.get("/coldroom/shelves/A")["parcels"]] == ["P1", "P2"]


class TestConcurrency(StocktakeCase):
    def test_concurrent_moves_serialize_into_one_open_stay(self):
        self.station()
        shelves = ["A", "B", "C", "D"]
        for code in shelves:
            self.shelf(code)
        self.inbound("P1")
        self.place("P1", "A")
        errors = []

        def move(target):
            try:
                code, body = self.client.post(
                    "/coldroom/shelves/place",
                    {"seal": "P1", "shelf": target})
                if code != 200:
                    errors.append((target, code, body))
            except Exception as exc:  # pragma: no cover
                errors.append((target, "exc", str(exc)))

        threads = [threading.Thread(target=move, args=(s,))
                   for s in shelves * 2]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert errors == [], errors
        view = self.parcel("P1")
        assert view["location_kind"] == "shelf"
        open_stays = [p for p in self.get(
            f"/coldroom/shelves/{view['shelf']}")["parcels"]
            if p["seal"] == "P1"]
        assert len(open_stays) == 1

    def test_only_one_freeze_wins_for_one_shortage_candidate(self):
        self.station()
        self.shelf("A")
        self.inbound("P2")
        self.place("P2", "A")
        round_ref = self.open_round("A", code="R-1")["code"]
        self.close(round_ref)
        outcomes = []

        def confirm(i):
            code, body = self.client.post(
                f"/coldroom/stocktake/rounds/{round_ref}/freezes",
                {"op_id": f"fz-{i}", "seal": "P2", "by": f"SUP-{i}"})
            outcomes.append((code, body))

        threads = [threading.Thread(target=confirm, args=(i,))
                   for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        created = [o for o in outcomes if o[0] == 201]
        refused = [o for o in outcomes if o[0] == 409]
        assert len(created) == 1
        assert all(o[1]["error"]["code"] == "freeze_exists" for o in refused)
        assert len(self.get("/coldroom/stocktake/freezes")["items"]) == 1

    def test_concurrent_scans_are_all_accepted_in_order(self):
        self.station()
        self.shelf("A")
        round_ref = self.open_round("A", code="R-1")["code"]
        seals = [f"S{i}" for i in range(8)]
        for seal in seals:
            self.inbound(seal, weight=10)

        def scan(seal):
            self.client.post(
                f"/coldroom/stocktake/rounds/{round_ref}/scans",
                {"seal": seal})  # unracked -> other_location, still recorded

        threads = [threading.Thread(target=scan, args=(s,)) for s in seals]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        got = self.get(f"/stocktakes/{round_ref}")
        assert sorted(s["seal"] for s in got["scans"]) == sorted(seals)


class TestQueriesAndEvents(StocktakeCase):
    def test_event_stream_and_filtered_queries(self):
        self.station()
        self.shelf("A")
        self.shelf("B")
        self.inbound("P1")
        self.inbound("P2")
        self.place("P1", "A")
        self.place("P2", "B")
        round_ref = self.open_round("A", code="R-1")["code"]
        self.scan(round_ref, "P1", op_id="s1")
        self.scan(round_ref, "P2", op_id="s2")
        self.scan(round_ref, "UNKNOWN", op_id="s3")
        self.close(round_ref)

        events = self.get("/coldroom/stocktake/events")["items"]
        kinds = {e["kind"] for e in events}
        assert {"stocktake_shelf_registered", "stocktake_placed",
                "stocktake_round_opened", "stocktake_scan",
                "stocktake_round_closed"} <= kinds

        scans = self.get(
            f"/coldroom/stocktake/scans?round={round_ref}")["items"]
        assert len(scans) == 3
        only_unknown = self.get(
            f"/coldroom/stocktake/scans?classification=unknown_seal")["items"]
        assert [s["seal"] for s in only_unknown] == ["UNKNOWN"]
        valid = self.get(
            f"/coldroom/stocktake/scans?valid=true")["items"]
        assert [s["seal"] for s in valid] == ["P1"]
        rounds = self.get("/stocktakes?status=closed&shelf=A")["items"]
        assert [r["code"] for r in rounds] == [round_ref]
        assert self.get("/stocktakes?status=open")["items"] == []
        # Parcel queries expose current location and freeze disposition fields.
        view = self.parcel("P1")
        assert view["shelf"] == "A" and view["location_kind"] == "shelf"
        assert view["loss_frozen"] is False and view["freezes"] == []
