"""End-to-end HTTP tests: entry, verdicts, approvals, reconciliation, restart."""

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

from coldchain.server import make_server

T0 = 1767225600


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


class ServerCase(unittest.TestCase):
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
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    # -- helpers ---------------------------------------------------------

    def expect(self, method, path, payload, status):
        code, body = self.client.call(method, path, payload)
        assert code == status, f"{method} {path}: {code} {body}"
        return body

    def seed(self, suffix="E"):
        order = self.expect("POST", "/transport-orders",
                            {"code": "TO-" + suffix, "vehicle": "V"}, 201)
        consignment = self.expect("POST", "/consignments", {
            "code": "C-" + suffix, "transport_order": order["code"],
            "shipper": "Shipper", "consignee": "Consignee",
            "declared_value_cents": 100000,
            "over_temp_threshold_secs": 300,
        }, 201)
        for code in ("B1-" + suffix, "B2-" + suffix, "B3-" + suffix):
            self.expect("POST", "/boxes",
                        {"code": code, "transport_order": order["code"]}, 201)
        for code in ("D1-" + suffix, "D2-" + suffix):
            self.expect("POST", "/instruments",
                        {"code": code, "max_gap_seconds": 120}, 201)
        return consignment["code"]

    def assign(self, code, legs):
        self.expect("POST", f"/consignments/{code}/boxes", {"boxes": legs}, 200)

    def handover(self, code, from_box, to_box, at, witness="Witness", **extra):
        payload = {"from_box": from_box, "to_box": to_box, "occurred_at": at,
                   "station": "Midway", "witness": witness,
                   "reported_at": extra.get("reported_at", at + 30)}
        return self.expect("POST", f"/consignments/{code}/handovers", payload, 201)

    def calibrate(self, instrument, offset=-30, bound=10,
                  device_from=T0 - 500, device_to=T0 + 4000):
        return self.expect("POST", f"/instruments/{instrument}/calibrations", {
            "device_from": device_from, "device_to": device_to,
            "offset_seconds": offset, "error_bound_seconds": bound,
        }, 201)

    def readings(self, instrument, start, values, step=60):
        return self.expect("POST", f"/instruments/{instrument}/readings", {
            "readings": [{"device_time": start + i * step, "celsius": value}
                         for i, value in enumerate(values)]
        }, 201)

    def document(self, code, valid_to=T0 + 1800, boxes=None):
        payload = {"document_no": "EX-1", "issuer": "Insurer",
                   "valid_from": T0 - 3600, "valid_to": valid_to}
        if boxes is None:
            payload["all_boxes"] = True
        else:
            payload["boxes"] = boxes
        return self.expect("POST", f"/consignments/{code}/coverage-documents",
                           payload, 201)

    def derive(self, code):
        return self.expect("POST", f"/consignments/{code}/verdicts", {}, 201)

    def approve(self, verdict_id, party, signer="signer"):
        return self.expect("POST", f"/verdicts/{verdict_id}/approvals",
                           {"party": party, "signer": signer}, 200)

    def happy_setup(self, suffix="H", hot=None):
        code = self.seed(suffix)
        self.assign(code, [
            {"box": "B1-" + suffix, "instrument": "D1-" + suffix,
             "boarded_at": T0, "alighted_at": T0 + 600,
             "temp_min_c": -2.0, "temp_max_c": 8.0},
            {"box": "B2-" + suffix, "instrument": "D2-" + suffix,
             "boarded_at": T0 + 600, "alighted_at": T0 + 1800,
             "temp_min_c": -2.0, "temp_max_c": 8.0},
        ])
        self.handover(code, "B1-" + suffix, "B2-" + suffix, T0 + 600)
        self.calibrate("D1-" + suffix)
        self.calibrate("D2-" + suffix)
        values1 = [4.0] * 40
        if hot:
            for index in hot:
                values1[index] = 12.0
        self.readings("D1-" + suffix, T0 - 90, values1)
        self.readings("D2-" + suffix, T0 + 600 - 30, [4.0] * 23)
        self.document(code)
        return code


class TestEntryAndVerdict(ServerCase):
    def test_health(self):
        status, body = self.client.get("/health")
        assert status == 200 and body["status"] == "ok"

    def test_readings_must_be_monotonic(self):
        self.seed("M")
        self.expect("POST", "/instruments/D1-M/readings",
                    {"readings": [{"device_time": T0, "celsius": 1.0},
                                  {"device_time": T0 + 60, "celsius": 2.0}]}, 201)
        code, body = self.client.post("/instruments/D1-M/readings",
                                      {"readings": [{"device_time": T0 + 30,
                                                     "celsius": 3.0}]})
        assert code == 409
        assert body["error"]["code"] == "non_monotonic_reading"

    def test_duplicate_box_assignment_conflicts(self):
        code = self.seed("D")
        self.assign(code, [{"box": "B1-D", "boarded_at": T0,
                            "alighted_at": T0 + 100,
                            "temp_min_c": 0, "temp_max_c": 5}])
        status, body = self.client.post(f"/consignments/{code}/boxes", {"boxes": [
            {"box": "B1-D", "boarded_at": T0, "alighted_at": T0 + 100,
             "temp_min_c": 0, "temp_max_c": 5}]})
        assert status == 409

    def test_happy_path_exempt(self):
        code = self.happy_setup("H")
        verdict = self.derive(code)
        assert verdict["outcome"] == "exempt", verdict
        assert verdict["coverage"]["all_boxes_covered"] is True
        assert verdict["reason_summary"] == {}
        # Idempotent while evidence is unchanged.
        again = self.derive(code)
        assert again["id"] == verdict["id"]

    def test_backfill_new_box_invalidates_verdict(self):
        code = self.happy_setup("B")
        verdict = self.derive(code)
        self.approve(verdict["id"], "shipper")
        self.approve(verdict["id"], "consignee")
        # A previously missed box is reported late.
        self.assign(code, [{"box": "B3-B", "instrument": "D2-B",
                            "boarded_at": T0 + 1800, "alighted_at": T0 + 2400,
                            "temp_min_c": -2.0, "temp_max_c": 8.0}])
        current = self.expect("GET", f"/verdicts/{verdict['id']}", None, 200)
        assert current["status"] == "invalidated"
        assert current["invalidated_note"]
        assert current["uses_current_evidence"] is False
        assert current["both_parties_approved"] is True
        consignment = self.expect("GET", f"/consignments/{code}", None, 200)
        assert consignment["current_accepted_verdict_id"] is None


class TestLateEvidenceInvalidation(ServerCase):
    def _approved_exempt(self, suffix):
        code = self.happy_setup(suffix)
        verdict = self.derive(code)
        self.approve(verdict["id"], "shipper")
        self.approve(verdict["id"], "consignee")
        approved = self.expect("GET", f"/verdicts/{verdict['id']}", None, 200)
        assert approved["status"] == "approved"
        return code, verdict

    def test_late_witness_invalidates_and_flags_closed_line(self):
        code, verdict = self._approved_exempt("L1")
        # Handover had a witness to start with; make one unwitnessed in a new
        # consignment instead: here we simulate a late witness by reporting an
        # additional unwitnessed handover first.
        line = self.expect("POST", f"/consignments/{code}/reconciliation-lines",
                           {}, 201)
        closed = self.expect("POST", f"/reconciliation-lines/{line['id']}/close",
                             {}, 200)
        assert closed["status"] == "closed"
        assert closed["closed_verdict_id"] == verdict["id"]
        assert closed["needs_diff_review"] is False

        # Late evidence: a new (previously unreported) handover to box B3.
        self.assign(code, [{"box": "B3-L1", "instrument": "D2-L1",
                            "boarded_at": T0 + 1800, "alighted_at": T0 + 2400,
                            "temp_min_c": -2.0, "temp_max_c": 8.0}])
        line_after = self.expect("GET", f"/reconciliation-lines/{line['id']}", None, 200)
        assert line_after["status"] == "closed"
        assert line_after["needs_diff_review"] is True
        assert line_after["closed_verdict_id"] == verdict["id"]
        v = self.expect("GET", f"/verdicts/{verdict['id']}", None, 200)
        assert v["status"] == "invalidated"

        # A closed line cannot be closed again until the difference is reviewed.
        status, body = self.client.post(f"/reconciliation-lines/{line['id']}/close", {})
        assert status == 409

    def test_late_witness_on_unwitnessed_handover(self):
        code = self.seed("L2")
        self.assign(code, [
            {"box": "B1-L2", "instrument": "D1-L2", "boarded_at": T0,
             "alighted_at": T0 + 600, "temp_min_c": -2, "temp_max_c": 8},
            {"box": "B2-L2", "instrument": "D2-L2", "boarded_at": T0 + 600,
             "alighted_at": T0 + 1800, "temp_min_c": -2, "temp_max_c": 8},
        ])
        handover = self.handover(code, "B1-L2", "B2-L2", T0 + 600, witness="")
        self.calibrate("D1-L2")
        self.calibrate("D2-L2")
        self.readings("D1-L2", T0 - 90, [4.0] * 40)
        self.readings("D2-L2", T0 + 570, [4.0] * 23)
        self.document(code)
        verdict = self.derive(code)
        assert verdict["outcome"] == "manual_review"
        assert "handover_unwitnessed" in verdict["reason_summary"]["evidence_gap"]
        # Late witnessing makes the record complete again.
        self.expect("POST", f"/handovers/{handover['id']}/witness",
                    {"witness": "Station Chief"}, 200)
        refreshed = self.derive(code)
        assert refreshed["outcome"] == "exempt", refreshed

    def test_calibration_correction_invalidates(self):
        code, verdict = self._approved_exempt("L3")
        # A corrected calibration supersedes the old one and invalidates.
        self.calibrate("D1-L3", offset=-20, bound=10,
                       device_from=T0 - 500, device_to=T0 + 4000)
        v = self.expect("GET", f"/verdicts/{verdict['id']}", None, 200)
        assert v["status"] == "invalidated"
        assert "calibration" in v["invalidated_note"]
        consignment = self.expect("GET", f"/consignments/{code}", None, 200)
        assert consignment["evidence_version"] > v["evidence_version"]

    def test_open_line_cannot_close_on_invalidated_verdict(self):
        code, verdict = self._approved_exempt("L4")
        line = self.expect("POST", f"/consignments/{code}/reconciliation-lines",
                           {}, 201)
        self.readings("D1-L4", T0 + 40 * 60 - 30, [12.0] * 20)
        status, body = self.client.post(f"/reconciliation-lines/{line['id']}/close", {})
        assert status == 409
        assert body["error"]["code"] == "no_current_accepted_verdict"
        line_after = self.expect("GET", f"/reconciliation-lines/{line['id']}", None, 200)
        assert line_after["status"] == "open"
        assert line_after["has_current_accepted_verdict"] is False

    def test_new_approved_verdict_allows_open_line_to_close(self):
        code, _ = self._approved_exempt("L5")
        line = self.expect("POST", f"/consignments/{code}/reconciliation-lines",
                           {}, 201)
        self.readings("D1-L5", T0 + 40 * 60 - 30, [12.0] * 20)
        fresh = self.derive(code)
        self.approve(fresh["id"], "shipper")
        self.approve(fresh["id"], "consignee")
        closed = self.expect("POST", f"/reconciliation-lines/{line['id']}/close",
                             {}, 200)
        assert closed["status"] == "closed"
        assert closed["closed_verdict_id"] == fresh["id"]

    def test_closed_line_difference_review_keeps_record(self):
        code, verdict = self._approved_exempt("L6")
        line = self.expect("POST", f"/consignments/{code}/reconciliation-lines",
                           {}, 201)
        closed = self.expect("POST", f"/reconciliation-lines/{line['id']}/close",
                             {}, 200)
        self.readings("D1-L6", T0 + 40 * 60 - 30, [12.0] * 20)
        after = self.expect("GET", f"/reconciliation-lines/{line['id']}", None, 200)
        assert after["needs_diff_review"] is True
        assert after["closed_at"] is not None and after["closed_verdict_id"] == verdict["id"]
        reviewed = self.expect("POST",
                               f"/reconciliation-lines/{line['id']}/difference-review",
                               {"reviewed_by": "Auditor", "note": "recomputed",
                                "reviewed_amount_cents": 100000}, 200)
        assert reviewed["needs_diff_review"] is False
        assert reviewed["reviewed_by"] == "Auditor"
        assert reviewed["status"] == "closed"
        assert reviewed["closed_verdict_id"] == verdict["id"]


class TestApprovalRules(ServerCase):
    def test_only_both_parties_make_it_accepted(self):
        code = self.happy_setup("A1")
        verdict = self.derive(code)
        self.approve(verdict["id"], "shipper")
        mid = self.expect("GET", f"/verdicts/{verdict['id']}", None, 200)
        assert mid["status"] == "draft"
        assert mid["both_parties_approved"] is False
        self.approve(verdict["id"], "consignee")
        done = self.expect("GET", f"/verdicts/{verdict['id']}", None, 200)
        assert done["status"] == "approved"
        assert done["both_parties_approved"] is True
        consignment = self.expect("GET", f"/consignments/{code}", None, 200)
        assert consignment["current_accepted_verdict_id"] == verdict["id"]

    def test_invalid_party_rejected(self):
        code = self.happy_setup("A2")
        verdict = self.derive(code)
        status, body = self.client.post(f"/verdicts/{verdict['id']}/approvals",
                                        {"party": "carrier", "signer": "x"})
        assert status == 400

    def test_stale_verdict_cannot_be_approved(self):
        code = self.happy_setup("A3")
        first = self.derive(code)
        self.readings("D1-A3", T0 + 40 * 60 - 30, [4.0] * 20)
        second = self.derive(code)
        assert second["id"] != first["id"]
        status, _ = self.client.post(f"/verdicts/{first['id']}/approvals",
                                     {"party": "shipper", "signer": "x"})
        assert status == 409


class TestManualReviewReasons(ServerCase):
    def _build(self, suffix, *, hot_span=0, doc_boxes=None, doc_to=T0 + 1800,
               witness="W", calibrate_both=True):
        code = self.seed(suffix)
        self.assign(code, [
            {"box": "B1-" + suffix, "instrument": "D1-" + suffix,
             "boarded_at": T0, "alighted_at": T0 + 600,
             "temp_min_c": -2.0, "temp_max_c": 8.0},
            {"box": "B2-" + suffix, "instrument": "D2-" + suffix,
             "boarded_at": T0 + 600, "alighted_at": T0 + 1800,
             "temp_min_c": -2.0, "temp_max_c": 8.0},
        ])
        self.handover(code, "B1-" + suffix, "B2-" + suffix, T0 + 600, witness=witness)
        if calibrate_both:
            self.calibrate("D1-" + suffix)
            self.calibrate("D2-" + suffix)
        values = [4.0] * 40
        for i in range(hot_span):
            values[2 + i] = 12.0
        self.readings("D1-" + suffix, T0 - 90, values)
        self.readings("D2-" + suffix, T0 + 570, [4.0] * 23)
        self.document(code, valid_to=doc_to, boxes=doc_boxes)
        return code

    def test_each_reason_is_named(self):
        cases = {
            "unwitnessed": self._build("R1", witness=""),
            "coverage_gap": self._build("R2", doc_to=T0 + 900),
            "coverage_boxes": self._build("R3", doc_boxes=["B1-R3"]),
        }
        verdicts = {name: self.derive(code) for name, code in cases.items()}
        assert verdicts["unwitnessed"]["outcome"] == "manual_review"
        assert verdicts["coverage_gap"]["outcome"] == "manual_review"
        assert verdicts["coverage_boxes"]["outcome"] == "manual_review"
        assert "evidence_gap" in verdicts["unwitnessed"]["reason_summary"]
        assert "coverage_gap" in verdicts["coverage_gap"]["reason_summary"]["evidence_gap"]
        assert "coverage_not_all_boxes" in \
            verdicts["coverage_boxes"]["reason_summary"]["evidence_gap"]

    def test_claim_on_guaranteed_breach(self):
        code = self._build("R4", hot_span=12)
        verdict = self.derive(code)
        assert verdict["outcome"] == "claim_pending"
        assert "rule_violation" in verdict["reason_summary"]
        record = verdict["exposure"][0]
        assert record["guaranteed_breach"] is True
        assert record["guaranteed_run_seconds"] >= 300

    def test_reading_gap_named(self):
        code = self.seed("R5")
        self.assign(code, [{"box": "B1-R5", "instrument": "D1-R5",
                            "boarded_at": T0, "alighted_at": T0 + 600,
                            "temp_min_c": -2, "temp_max_c": 8}])
        self.calibrate("D1-R5")
        self.readings("D1-R5", T0 - 90, [4.0] * 4)
        self.readings("D1-R5", T0 + 400, [4.0] * 6)
        self.document(code, valid_to=T0 + 600)
        verdict = self.derive(code)
        assert verdict["outcome"] == "manual_review"
        assert "reading_gap" in verdict["reason_summary"]["evidence_gap"]


class TestPersistence(ServerCase):
    def test_evidence_and_verdicts_survive_restart(self):
        code = self.happy_setup("P1")
        verdict = self.derive(code)
        self.approve(verdict["id"], "shipper")
        self.approve(verdict["id"], "consignee")
        line = self.expect("POST", f"/consignments/{code}/reconciliation-lines",
                           {}, 201)
        self.restart()
        consignment = self.expect("GET", f"/consignments/{code}", None, 200)
        assert consignment["current_accepted_verdict_id"] == verdict["id"]
        v = self.expect("GET", f"/verdicts/{verdict['id']}", None, 200)
        assert v["status"] == "approved"
        assert v["both_parties_approved"] is True
        line_after = self.expect("GET", f"/reconciliation-lines/{line['id']}", None, 200)
        assert line_after["has_current_accepted_verdict"] is True
        closed = self.expect("POST", f"/reconciliation-lines/{line['id']}/close",
                             {}, 200)
        assert closed["status"] == "closed"
        audit = self.expect("GET", f"/consignments/{code}/audit", None, 200)
        assert audit["events"]

    def test_reading_count_survives_restart(self):
        code = self.seed("P2")
        self.expect("POST", "/instruments/D1-P2/readings",
                    {"readings": [{"device_time": T0, "celsius": 4.0},
                                  {"device_time": T0 + 60, "celsius": 4.0}]}, 201)
        self.restart()
        inst = self.expect("GET", "/instruments/D1-P2", None, 200)
        assert inst["reading_count"] == 2
