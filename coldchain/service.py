"""Business operations: validation, evidence entry, verdicts, reconciliation."""

from __future__ import annotations

import json
import sqlite3
from typing import Dict, List, Optional

from . import db as dbm
from .engine import CLAIM, EXEMPT, MANUAL, derive, summarize
from .errors import ApiError
from .snapshot import load_snapshot
from .timeutil import format_time, parse_time

OUTCOMES = (EXEMPT, CLAIM, MANUAL)
PARTY_ROLES = ("shipper", "consignee")


# ---------------------------------------------------------------------------
# input helpers
# ---------------------------------------------------------------------------

def _body(body) -> dict:
    if not isinstance(body, dict):
        raise ApiError("invalid_body", "request body must be a JSON object", 400)
    return body


def _text(body: dict, key: str, required: bool = True, default: Optional[str] = None,
          allow_blank: bool = False):
    value = body.get(key, default)
    if value is None:
        if required:
            raise ApiError("missing_field", f"missing field {key!r}", 400, {"field": key})
        return None
    if not isinstance(value, str):
        raise ApiError("invalid_field", f"field {key!r} must be a string", 400,
                       {"field": key})
    if not allow_blank and not value.strip():
        raise ApiError("invalid_field", f"field {key!r} must be a non-empty string", 400,
                       {"field": key})
    return value.strip()


def _int(body: dict, key: str, required: bool = True, default=None, minimum=None):
    value = body.get(key, default)
    if value is None:
        if required:
            raise ApiError("missing_field", f"missing field {key!r}", 400, {"field": key})
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        if isinstance(value, float) and value.is_integer():
            value = int(value)
        else:
            raise ApiError("invalid_field", f"field {key!r} must be an integer", 400,
                           {"field": key})
    if minimum is not None and value < minimum:
        raise ApiError("invalid_field", f"field {key!r} must be >= {minimum}", 400,
                       {"field": key})
    return value


def _float(body: dict, key: str, required: bool = True, default=None):
    value = body.get(key, default)
    if value is None:
        if required:
            raise ApiError("missing_field", f"missing field {key!r}", 400, {"field": key})
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ApiError("invalid_field", f"field {key!r} must be a number", 400,
                       {"field": key})
    return float(value)


def _time(body: dict, key: str, required: bool = True, default=None) -> Optional[int]:
    value = body.get(key, default)
    if value is None:
        if required:
            raise ApiError("missing_field", f"missing field {key!r}", 400, {"field": key})
        return None
    try:
        return parse_time(value)
    except ValueError as exc:
        raise ApiError("invalid_timestamp", str(exc), 400, {"field": key}) from exc


def _iso(seconds: Optional[int]) -> Optional[str]:
    return format_time(seconds) if seconds is not None else None


def _json_load(text: str):
    return json.loads(text)


# ---------------------------------------------------------------------------
# transport orders / consignments / boxes
# ---------------------------------------------------------------------------

def create_order(conn, body):
    body = _body(body)
    code = _text(body, "code")
    vehicle = _text(body, "vehicle", required=False)
    with dbm.transaction(conn):
        if conn.execute("SELECT 1 FROM transport_orders WHERE code=?", (code,)).fetchone():
            raise ApiError("conflict", f"transport order {code!r} already exists", 409)
        at = dbm.next_clock(conn)
        cur = conn.execute(
            "INSERT INTO transport_orders(code, vehicle, created_at) VALUES (?,?,?)",
            (code, vehicle, at),
        )
    return order_view(conn, cur.lastrowid)


def create_consignment(conn, body):
    body = _body(body)
    code = _text(body, "code")
    order = dbm.require_order(conn, body.get("transport_order"))
    shipper = _text(body, "shipper")
    consignee = _text(body, "consignee")
    value = _int(body, "declared_value_cents", default=0, minimum=0)
    threshold = _int(body, "over_temp_threshold_secs", default=600, minimum=1)
    with dbm.transaction(conn):
        if conn.execute("SELECT 1 FROM consignments WHERE code=?", (code,)).fetchone():
            raise ApiError("conflict", f"consignment {code!r} already exists", 409)
        at = dbm.next_clock(conn)
        cur = conn.execute(
            "INSERT INTO consignments(code, transport_order_id, shipper, consignee, "
            "declared_value_cents, over_temp_threshold_secs, created_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (code, order["id"], shipper, consignee, value, threshold, at),
        )
        dbm.ensure_evidence_row(conn, cur.lastrowid, at)
    return consignment_view(conn, code)


def create_box(conn, body):
    body = _body(body)
    code = _text(body, "code")
    order = dbm.require_order(conn, body.get("transport_order"))
    with dbm.transaction(conn):
        if conn.execute("SELECT 1 FROM boxes WHERE code=?", (code,)).fetchone():
            raise ApiError("conflict", f"box {code!r} already exists", 409)
        at = dbm.next_clock(conn)
        cur = conn.execute(
            "INSERT INTO boxes(code, transport_order_id, created_at) VALUES (?,?,?)",
            (code, order["id"], at),
        )
    return box_view(conn, cur.lastrowid)


def _parse_box_entry(entry):
    entry = _body(entry)
    leg = {
        "box": _text(entry, "box"),
        "boarded_at": _time(entry, "boarded_at"),
        "alighted_at": _time(entry, "alighted_at"),
        "temp_min_c": _float(entry, "temp_min_c"),
        "temp_max_c": _float(entry, "temp_max_c"),
        "instrument": _text(entry, "instrument", required=False),
    }
    if leg["alighted_at"] <= leg["boarded_at"]:
        raise ApiError("invalid_interval", "alighted_at must be after boarded_at", 400,
                       {"box": leg["box"]})
    if leg["temp_min_c"] > leg["temp_max_c"]:
        raise ApiError("invalid_range", "temp_min_c must not exceed temp_max_c", 400,
                       {"box": leg["box"]})
    return leg


def assign_boxes(conn, consignment_code, body):
    """Assign one or several boxes; also used to backfill a previously missed box."""
    consignment = dbm.require_consignment(conn, consignment_code)
    body = _body(body)
    entries = body.get("boxes") if "boxes" in body else [body]
    if not isinstance(entries, list) or not entries:
        raise ApiError("invalid_body", "boxes must be a non-empty list", 400)
    legs = [_parse_box_entry(entry) for entry in entries]

    with dbm.transaction(conn):
        at = dbm.next_clock(conn)
        for leg in legs:
            box = dbm.require_box(conn, leg["box"])
            instrument_id = None
            if leg["instrument"]:
                instrument = dbm.require_instrument(conn, leg["instrument"])
                instrument_id = instrument["id"]
            if conn.execute("SELECT 1 FROM box_assignments WHERE box_id=?",
                            (box["id"],)).fetchone():
                raise ApiError("conflict",
                               f"box {leg['box']!r} is already assigned", 409,
                               {"box": leg["box"]})
            conn.execute(
                "INSERT INTO box_assignments(box_id, consignment_id, boarded_at, "
                "alighted_at, temp_min_c, temp_max_c, instrument_id, recorded_at) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (box["id"], consignment["id"], leg["boarded_at"], leg["alighted_at"],
                 leg["temp_min_c"], leg["temp_max_c"], instrument_id, at),
            )
        dbm.bump_evidence(conn, consignment["id"],
                          "box assignment recorded (backfill or new box)")
    return consignment_view(conn, consignment["code"])


def create_instrument(conn, body):
    body = _body(body)
    code = _text(body, "code")
    max_gap = _int(body, "max_gap_seconds", default=120, minimum=1)
    with dbm.transaction(conn):
        if conn.execute("SELECT 1 FROM instruments WHERE code=?", (code,)).fetchone():
            raise ApiError("conflict", f"instrument {code!r} already exists", 409)
        at = dbm.next_clock(conn)
        cur = conn.execute(
            "INSERT INTO instruments(code, max_gap_seconds, created_at) VALUES (?,?,?)",
            (code, max_gap, at),
        )
    return instrument_view(conn, cur.lastrowid)


def add_readings(conn, instrument_code, body):
    """Append readings in the instrument's own strictly monotonic clock."""
    instrument = dbm.require_instrument(conn, instrument_code)
    body = _body(body)
    raw = body.get("readings")
    if raw is None:
        raw = [body]
    if not isinstance(raw, list) or not raw:
        raise ApiError("invalid_body", "readings must be a non-empty list", 400)
    pending = []
    for item in raw:
        item = _body(item)
        device_time = _time(item, "device_time")
        celsius = _float(item, "celsius")
        pending.append((device_time, celsius))
    pending.sort(key=lambda pair: pair[0])
    for (a_t, _), (b_t, _) in zip(pending, pending[1:]):
        if b_t <= a_t:
            raise ApiError("invalid_reading_sequence",
                           "device_time must be strictly increasing", 400,
                           {"after": a_t, "next": b_t})

    with dbm.transaction(conn):
        at = dbm.next_clock(conn)
        row = conn.execute(
            "SELECT device_time FROM readings WHERE instrument_id=? "
            "ORDER BY device_time DESC, id DESC LIMIT 1", (instrument["id"],)
        ).fetchone()
        last = row["device_time"] if row else None
        for device_time, celsius in pending:
            if last is not None and device_time <= last:
                raise ApiError(
                    "non_monotonic_reading",
                    "instrument has a monotonic clock: new readings must be later "
                    "than the last recorded reading",
                    409, {"last_device_time": last, "device_time": device_time},
                )
            conn.execute(
                "INSERT INTO readings(instrument_id, device_time, celsius, recorded_at) "
                "VALUES (?,?,?,?)",
                (instrument["id"], device_time, celsius, at),
            )
            last = device_time
        affected = conn.execute(
            "SELECT DISTINCT consignment_id FROM box_assignments WHERE instrument_id=?",
            (instrument["id"],),
        ).fetchall()
        for item in affected:
            dbm.bump_evidence(conn, item["consignment_id"], "new instrument readings")
    return instrument_view(conn, instrument["id"])


def add_calibration(conn, instrument_code, body):
    """Register a clock correction, superseding the instrument's current one."""
    instrument = dbm.require_instrument(conn, instrument_code)
    body = _body(body)
    device_from = _time(body, "device_from")
    device_to = _time(body, "device_to")
    offset = _int(body, "offset_seconds")
    bound = _int(body, "error_bound_seconds", minimum=0)
    note = _text(body, "note", required=False)
    if device_to <= device_from:
        raise ApiError("invalid_interval", "device_to must be after device_from", 400)
    with dbm.transaction(conn):
        at = dbm.next_clock(conn)
        active = conn.execute(
            "SELECT * FROM calibrations WHERE instrument_id=? AND status='active'",
            (instrument["id"],),
        ).fetchall()
        revision = conn.execute(
            "SELECT COALESCE(MAX(revision), 0) + 1 AS r FROM calibrations "
            "WHERE instrument_id=?", (instrument["id"],)
        ).fetchone()["r"]
        for row in active:
            conn.execute(
                "UPDATE calibrations SET status='superseded', superseded_at=? WHERE id=?",
                (at, row["id"]),
            )
        conn.execute(
            "INSERT INTO calibrations(instrument_id, device_from, device_to, "
            "offset_seconds, error_bound_seconds, revision, status, note, recorded_at) "
            "VALUES (?,?,?,?,?,?, 'active', ?, ?)",
            (instrument["id"], device_from, device_to, offset, bound, revision,
             note, at),
        )
        affected = conn.execute(
            "SELECT DISTINCT consignment_id FROM box_assignments WHERE instrument_id=?",
            (instrument["id"],),
        ).fetchall()
        for item in affected:
            dbm.bump_evidence(conn, item["consignment_id"],
                              "calibration correction registered")
    return instrument_view(conn, instrument["id"])


def add_handover(conn, consignment_code, body):
    """Report a handover; an unwitnessed report can be witnessed later."""
    consignment = dbm.require_consignment(conn, consignment_code)
    body = _body(body)
    from_box = dbm.require_box(conn, body.get("from_box"))
    to_box = dbm.require_box(conn, body.get("to_box"))
    occurred_at = _time(body, "occurred_at")
    station = _text(body, "station")
    witness = _text(body, "witness", required=False, default="", allow_blank=True)
    reported_at = _time(body, "reported_at", default=occurred_at)
    with dbm.transaction(conn):
        at = dbm.next_clock(conn)
        for box in (from_box, to_box):
            if not conn.execute(
                "SELECT 1 FROM box_assignments WHERE consignment_id=? AND box_id=?",
                (consignment["id"], box["id"]),
            ).fetchone():
                raise ApiError(
                    "handover_conflict",
                    f"box {box['code']!r} is not assigned to this consignment",
                    409, {"box": box["code"]},
                )
        cur = conn.execute(
            "INSERT INTO handovers(consignment_id, from_box_id, to_box_id, occurred_at, "
            "station, witness, reported_at, recorded_at) VALUES (?,?,?,?,?,?,?,?)",
            (consignment["id"], from_box["id"], to_box["id"], occurred_at, station,
             witness or "", reported_at, at),
        )
        dbm.bump_evidence(conn, consignment["id"], "handover reported")
    return handover_view(conn, cur.lastrowid)


def witness_handover(conn, handover_id, body):
    """Late witnessing of a handover already on the record."""
    body = _body(body)
    witness = _text(body, "witness")
    station = _text(body, "station", required=False)
    with dbm.transaction(conn):
        row = conn.execute("SELECT * FROM handovers WHERE id=?",
                           (int(handover_id),)).fetchone()
        if row is None:
            raise ApiError("not_found", f"handover {handover_id} not found", 404)
        if row["witness"]:
            raise ApiError("conflict", "handover already witnessed", 409)
        at = dbm.next_clock(conn)
        conn.execute(
            "UPDATE handovers SET witness=?, station=COALESCE(?, station) WHERE id=?",
            (witness, station, row["id"]),
        )
        dbm.bump_evidence(conn, row["consignment_id"], "handover witnessed late")
    return handover_view(conn, int(handover_id))


def add_coverage_document(conn, consignment_code, body):
    consignment = dbm.require_consignment(conn, consignment_code)
    body = _body(body)
    document_no = _text(body, "document_no")
    issuer = _text(body, "issuer", required=False)
    valid_from = _time(body, "valid_from")
    valid_to = _time(body, "valid_to")
    all_boxes = bool(body.get("all_boxes", False))
    box_codes = body.get("boxes", [])
    if not isinstance(box_codes, list):
        raise ApiError("invalid_body", "boxes must be a list", 400)
    if valid_to <= valid_from:
        raise ApiError("invalid_interval", "valid_to must be after valid_from", 400)
    if not all_boxes and not box_codes:
        raise ApiError("invalid_body", "either all_boxes or an explicit boxes list "
                       "is required", 400)
    with dbm.transaction(conn):
        at = dbm.next_clock(conn)
        boxes = [dbm.require_box(conn, code) for code in box_codes]
        for box in boxes:
            if not conn.execute(
                "SELECT 1 FROM box_assignments WHERE consignment_id=? AND box_id=?",
                (consignment["id"], box["id"]),
            ).fetchone():
                raise ApiError("coverage_scope_conflict",
                               f"box {box['code']!r} is not part of this consignment",
                               409, {"box": box["code"]})
        previous = conn.execute(
            "SELECT * FROM coverage_documents WHERE consignment_id=? AND document_no=? "
            "AND status='active'", (consignment["id"], document_no),
        ).fetchall()
        revision = conn.execute(
            "SELECT COALESCE(MAX(revision), 0) + 1 AS r FROM coverage_documents "
            "WHERE consignment_id=? AND document_no=?",
            (consignment["id"], document_no),
        ).fetchone()["r"]
        for row in previous:
            conn.execute(
                "UPDATE coverage_documents SET status='superseded', superseded_at=? "
                "WHERE id=?", (at, row["id"]),
            )
        cur = conn.execute(
            "INSERT INTO coverage_documents(consignment_id, document_no, revision, "
            "issuer, valid_from, valid_to, all_boxes, status, recorded_at) "
            "VALUES (?,?,?,?,?,?,?, 'active', ?)",
            (consignment["id"], document_no, revision, issuer, valid_from, valid_to,
             1 if all_boxes else 0, at),
        )
        for box in boxes:
            conn.execute(
                "INSERT INTO coverage_scopes(document_id, box_id) VALUES (?,?)",
                (cur.lastrowid, box["id"]),
            )
        dbm.bump_evidence(conn, consignment["id"], "coverage document recorded")
    return document_view(conn, cur.lastrowid)


# ---------------------------------------------------------------------------
# verdicts
# ---------------------------------------------------------------------------

def derive_verdict(conn, consignment_code):
    consignment = dbm.require_consignment(conn, consignment_code)
    with dbm.transaction(conn):
        at = dbm.next_clock(conn)
        version = dbm.evidence_version(conn, consignment["id"])
        existing = conn.execute(
            "SELECT * FROM verdicts WHERE consignment_id=? AND evidence_version=? "
            "ORDER BY id DESC LIMIT 1",
            (consignment["id"], version),
        ).fetchone()
        if existing is not None and existing["status"] in ("draft", "approved"):
            return verdict_view(conn, existing["id"])

        derived = derive(load_snapshot(conn, consignment["id"]))
        outcome = derived["outcome"]
        reason_summary = summarize(derived["reasons"])
        if existing is not None:
            conn.execute("UPDATE verdicts SET status='superseded', superseded_by=NULL "
                         "WHERE id=?", (existing["id"],))
        for row in conn.execute(
            "SELECT id FROM verdicts WHERE consignment_id=? AND status='draft'",
            (consignment["id"],),
        ).fetchall():
            if row["id"] != (existing["id"] if existing else None):
                conn.execute("UPDATE verdicts SET status='superseded' WHERE id=?",
                             (row["id"],))
        cur = conn.execute(
            "INSERT INTO verdicts(consignment_id, outcome, reasons_json, details_json, "
            "evidence_version, status, created_at) VALUES (?,?,?,?,?, 'draft', ?)",
            (consignment["id"], outcome,
             json.dumps(derived["reasons"], sort_keys=True),
             json.dumps({"segments": derived["segments"],
                         "coverage": derived["coverage"],
                         "exposure": derived["exposure"],
                         "notes": derived["notes"],
                         "reason_summary": reason_summary}, sort_keys=True),
             version, at),
        )
        conn.execute(
            "INSERT INTO events(at, kind, consignment_id, detail_json) "
            "VALUES (?, 'verdict_derived', ?, ?)",
            (at, consignment["id"],
             json.dumps({"verdict_id": cur.lastrowid, "outcome": outcome,
                         "evidence_version": version}, sort_keys=True)),
        )
    return verdict_view(conn, cur.lastrowid)


def summarize_reasons(reasons: List[dict]) -> dict:
    return summarize(reasons)


def approve_verdict(conn, verdict_id, body):
    body = _body(body)
    party = _text(body, "party")
    signer = _text(body, "signer")
    if party not in PARTY_ROLES:
        raise ApiError("invalid_party", "party must be 'shipper' or 'consignee'", 400,
                       {"allowed": list(PARTY_ROLES)})
    with dbm.transaction(conn):
        verdict = conn.execute("SELECT * FROM verdicts WHERE id=?",
                               (int(verdict_id),)).fetchone()
        if verdict is None:
            raise ApiError("not_found", f"verdict {verdict_id} not found", 404)
        consignment = dbm.require_consignment(conn, verdict["consignment_id"])
        latest = conn.execute(
            "SELECT id FROM verdicts WHERE consignment_id=? ORDER BY id DESC LIMIT 1",
            (verdict["consignment_id"],),
        ).fetchone()
        if latest["id"] != verdict["id"]:
            raise ApiError("stale_verdict",
                           "only the latest verdict can be approved", 409,
                           {"latest_verdict_id": latest["id"]})
        version = dbm.evidence_version(conn, verdict["consignment_id"])
        if verdict["evidence_version"] != version:
            raise ApiError("stale_verdict",
                           "verdict was derived from superseded evidence", 409,
                           {"verdict_version": verdict["evidence_version"],
                            "current_version": version})
        if verdict["status"] not in ("draft", "approved"):
            raise ApiError("invalid_verdict_state",
                           f"verdict is {verdict['status']} and cannot be approved",
                           409, {"status": verdict["status"]})
        existing = conn.execute(
            "SELECT * FROM verdict_approvals WHERE verdict_id=? AND party_role=?",
            (verdict["id"], party),
        ).fetchone()
        if existing is not None:
            if existing["signer"] == signer:
                return verdict_view(conn, verdict["id"])
            raise ApiError("conflict", f"{party} has already approved this verdict", 409)
        at = dbm.next_clock(conn)
        conn.execute(
            "INSERT INTO verdict_approvals(verdict_id, party_role, signer, approved_at) "
            "VALUES (?,?,?,?)", (verdict["id"], party, signer, at),
        )
        roles = {row["party_role"] for row in conn.execute(
            "SELECT party_role FROM verdict_approvals WHERE verdict_id=?",
            (verdict["id"],),).fetchall()}
        if roles == set(PARTY_ROLES) and verdict["status"] == "draft":
            conn.execute(
                "UPDATE verdicts SET status='approved', decided_at=? WHERE id=?",
                (at, verdict["id"]),
            )
            conn.execute(
                "INSERT INTO events(at, kind, consignment_id, detail_json) "
                "VALUES (?, 'verdict_approved', ?, ?)",
                (at, verdict["consignment_id"],
                 json.dumps({"verdict_id": verdict["id"],
                             "outcome": verdict["outcome"]}, sort_keys=True)),
            )
    return verdict_view(conn, verdict["id"])


def accepted_verdict(conn, consignment_id: int):
    """Latest verdict that both parties approved on current evidence."""
    latest = conn.execute(
        "SELECT * FROM verdicts WHERE consignment_id=? ORDER BY id DESC LIMIT 1",
        (consignment_id,),
    ).fetchone()
    if latest is None:
        return None
    if latest["status"] != "approved":
        return None
    version = dbm.evidence_version(conn, consignment_id)
    if latest["evidence_version"] != version:
        return None
    roles = {row["party_role"] for row in conn.execute(
        "SELECT party_role FROM verdict_approvals WHERE verdict_id=?",
        (latest["id"],),).fetchall()}
    if roles != set(PARTY_ROLES):
        return None
    return latest


# ---------------------------------------------------------------------------
# reconciliation
# ---------------------------------------------------------------------------

def create_reconciliation_line(conn, consignment_code, body):
    consignment = dbm.require_consignment(conn, consignment_code)
    body = _body(body)
    amount = _int(body, "amount_cents", default=consignment["declared_value_cents"],
                  minimum=0)
    with dbm.transaction(conn):
        at = dbm.next_clock(conn)
        cur = conn.execute(
            "INSERT INTO reconciliation_lines(consignment_id, amount_cents, status, "
            "created_at) VALUES (?,?, 'open', ?)",
            (consignment["id"], amount, at),
        )
    return line_view(conn, cur.lastrowid)


def close_reconciliation_line(conn, line_id, body):
    body = _body(body or {})
    with dbm.transaction(conn):
        line = conn.execute("SELECT * FROM reconciliation_lines WHERE id=?",
                            (int(line_id),)).fetchone()
        if line is None:
            raise ApiError("not_found", f"reconciliation line {line_id} not found", 404)
        if line["status"] == "closed":
            raise ApiError("conflict", "reconciliation line is already closed", 409)
        verdict = accepted_verdict(conn, line["consignment_id"])
        if verdict is None:
            latest = conn.execute(
                "SELECT id, status, evidence_version FROM verdicts "
                "WHERE consignment_id=? ORDER BY id DESC LIMIT 1",
                (line["consignment_id"],),
            ).fetchone()
            raise ApiError(
                "no_current_accepted_verdict",
                "an open line can only be closed on the latest verdict approved by "
                "both parties for the current evidence", 409,
                {"latest_verdict": dbm.row_to_dict(latest)},
            )
        at = dbm.next_clock(conn)
        settled = 0 if verdict["outcome"] == EXEMPT else line["amount_cents"]
        conn.execute(
            "UPDATE reconciliation_lines SET status='closed', closed_at=?, "
            "verdict_id=?, verdict_outcome=?, closed_verdict_id=?, "
            "closed_verdict_outcome=?, reviewed_amount_cents=? WHERE id=?",
            (at, verdict["id"], verdict["outcome"], verdict["id"],
             verdict["outcome"], settled, line["id"]),
        )
        conn.execute(
            "INSERT INTO events(at, kind, consignment_id, detail_json) "
            "VALUES (?, 'reconciliation_closed', ?, ?)",
            (at, line["consignment_id"],
             json.dumps({"line_id": line["id"], "verdict_id": verdict["id"],
                         "outcome": verdict["outcome"]}, sort_keys=True)),
        )
    return line_view(conn, int(line_id))


def review_difference(conn, line_id, body):
    body = _body(body)
    reviewer = _text(body, "reviewed_by")
    note = _text(body, "note", required=False)
    amount = _int(body, "reviewed_amount_cents", required=False, minimum=0)
    with dbm.transaction(conn):
        line = conn.execute("SELECT * FROM reconciliation_lines WHERE id=?",
                            (int(line_id),)).fetchone()
        if line is None:
            raise ApiError("not_found", f"reconciliation line {line_id} not found", 404)
        if line["status"] != "closed":
            raise ApiError("invalid_line_state",
                           "difference review only applies to closed lines", 409)
        if not line["needs_diff_review"]:
            raise ApiError("conflict", "line has no pending difference review", 409)
        at = dbm.next_clock(conn)
        conn.execute(
            "UPDATE reconciliation_lines SET needs_diff_review=0, diff_reviewed_at=?, "
            "diff_reviewed_by=?, diff_review_note=?, reviewed_amount_cents=COALESCE(?, "
            "reviewed_amount_cents) WHERE id=?",
            (at, reviewer, note, amount, line["id"]),
        )
    return line_view(conn, int(line_id))


# ---------------------------------------------------------------------------
# views
# ---------------------------------------------------------------------------

def order_view(conn, order_id_or_code):
    order = dbm.require_order(conn, order_id_or_code)
    return {
        "code": order["code"],
        "vehicle": order["vehicle"],
        "created_at": order["created_at"],
        "created_at_iso": _iso(order["created_at"]),
    }


def box_view(conn, box_id_or_code):
    box = dbm.require_box(conn, box_id_or_code)
    return {"code": box["code"], "transport_order": box_id_to_order_code(conn, box),
            "created_at": box["created_at"]}


def box_id_to_order_code(conn, box):
    order = conn.execute("SELECT code FROM transport_orders WHERE id=?",
                         (box["transport_order_id"],)).fetchone()
    return order["code"]


def instrument_view(conn, instrument_id_or_code):
    instrument = dbm.require_instrument(conn, instrument_id_or_code)
    calibrations = []
    for row in conn.execute(
        "SELECT * FROM calibrations WHERE instrument_id=? ORDER BY device_from, id",
        (instrument["id"],),
    ).fetchall():
        calibrations.append({
            "device_from": row["device_from"],
            "device_from_iso": _iso(row["device_from"]),
            "device_to": row["device_to"],
            "device_to_iso": _iso(row["device_to"]),
            "offset_seconds": row["offset_seconds"],
            "error_bound_seconds": row["error_bound_seconds"],
            "revision": row["revision"],
            "status": row["status"],
        })
    reading_row = conn.execute(
        "SELECT COUNT(*) AS n, MIN(device_time) AS first, MAX(device_time) AS last "
        "FROM readings WHERE instrument_id=?", (instrument["id"],)
    ).fetchone()
    return {
        "code": instrument["code"],
        "max_gap_seconds": instrument["max_gap_seconds"],
        "calibrations": calibrations,
        "reading_count": reading_row["n"],
        "first_reading_device_time": reading_row["first"],
        "last_reading_device_time": reading_row["last"],
    }


def document_view(conn, document_id):
    row = conn.execute("SELECT * FROM coverage_documents WHERE id=?",
                       (document_id,)).fetchone()
    scopes = [r["code"] for r in conn.execute(
        "SELECT b.code AS code FROM coverage_scopes s JOIN boxes b ON b.id=s.box_id "
        "WHERE s.document_id=? ORDER BY b.code", (document_id,)).fetchall()]
    return {
        "document_no": row["document_no"],
        "revision": row["revision"],
        "issuer": row["issuer"],
        "valid_from": row["valid_from"],
        "valid_from_iso": _iso(row["valid_from"]),
        "valid_to": row["valid_to"],
        "valid_to_iso": _iso(row["valid_to"]),
        "all_boxes": bool(row["all_boxes"]),
        "boxes": scopes,
        "status": row["status"],
    }


def handover_view(conn, handover_id):
    row = conn.execute(
        "SELECT h.*, f.code AS from_code, t.code AS to_code FROM handovers h "
        "JOIN boxes f ON f.id=h.from_box_id JOIN boxes t ON t.id=h.to_box_id "
        "WHERE h.id=?", (handover_id,),
    ).fetchone()
    return {
        "id": row["id"],
        "from_box": row["from_code"],
        "to_box": row["to_code"],
        "occurred_at": row["occurred_at"],
        "occurred_at_iso": _iso(row["occurred_at"]),
        "station": row["station"],
        "witness": row["witness"],
        "witnessed": bool(row["witness"]),
        "reported_at": row["reported_at"],
        "reported_at_iso": _iso(row["reported_at"]),
    }


def verdict_view(conn, verdict_id):
    row = conn.execute("SELECT * FROM verdicts WHERE id=?",
                       (int(verdict_id),)).fetchone()
    if row is None:
        raise ApiError("not_found", f"verdict {verdict_id} not found", 404)
    consignment = conn.execute("SELECT code FROM consignments WHERE id=?",
                               (row["consignment_id"],)).fetchone()
    approvals = []
    for approval in conn.execute(
        "SELECT * FROM verdict_approvals WHERE verdict_id=? ORDER BY id",
        (row["id"],),
    ).fetchall():
        approvals.append({
            "party": approval["party_role"],
            "signer": approval["signer"],
            "approved_at": approval["approved_at"],
            "approved_at_iso": _iso(approval["approved_at"]),
        })
    details = _json_load(row["details_json"])
    latest = conn.execute(
        "SELECT id FROM verdicts WHERE consignment_id=? ORDER BY id DESC LIMIT 1",
        (row["consignment_id"],),
    ).fetchone()["id"]
    version = dbm.evidence_version(conn, row["consignment_id"])
    return {
        "id": row["id"],
        "consignment": consignment["code"],
        "outcome": row["outcome"],
        "status": row["status"],
        "reasons": _json_load(row["reasons_json"]),
        "reason_summary": details.get("reason_summary", {}),
        "segments": details.get("segments", []),
        "coverage": details.get("coverage", {}),
        "exposure": details.get("exposure", []),
        "notes": details.get("notes", []),
        "evidence_version": row["evidence_version"],
        "current_evidence_version": version,
        "is_latest": row["id"] == latest,
        "approvals": approvals,
        "approved_by": sorted(a["party"] for a in approvals),
        "both_parties_approved": {a["party"] for a in approvals} == set(PARTY_ROLES),
        "created_at": row["created_at"],
        "created_at_iso": _iso(row["created_at"]),
        "decided_at": row["decided_at"],
        "decided_at_iso": _iso(row["decided_at"]),
        "invalidated_at": row["invalidated_at"],
        "invalidated_at_iso": _iso(row["invalidated_at"]),
        "invalidated_note": row["invalidated_note"],
        "uses_current_evidence": row["evidence_version"] == version,
    }


def line_view(conn, line_id):
    row = conn.execute("SELECT * FROM reconciliation_lines WHERE id=?",
                       (int(line_id),)).fetchone()
    if row is None:
        raise ApiError("not_found", f"reconciliation line {line_id} not found", 404)
    consignment = conn.execute("SELECT code FROM consignments WHERE id=?",
                               (row["consignment_id"],)).fetchone()
    current = accepted_verdict(conn, row["consignment_id"])
    return {
        "id": row["id"],
        "consignment": consignment["code"],
        "amount_cents": row["amount_cents"],
        "status": row["status"],
        "closed_verdict_id": row["closed_verdict_id"],
        "closed_verdict_outcome": row["closed_verdict_outcome"],
        "closed_at": row["closed_at"],
        "closed_at_iso": _iso(row["closed_at"]),
        "needs_diff_review": bool(row["needs_diff_review"]),
        "diff_review_note": row["diff_review_note"],
        "diff_reviewed_at": row["diff_reviewed_at"],
        "diff_reviewed_at_iso": _iso(row["diff_reviewed_at"]),
        "diff_reviewed_by": row["diff_reviewed_by"],
        "reviewed_by": row["diff_reviewed_by"],
        "reviewed_amount_cents": row["reviewed_amount_cents"],
        "settled_amount_cents": (row["reviewed_amount_cents"]
                                 if row["reviewed_amount_cents"] is not None
                                 else row["amount_cents"]),
        "stale_verdict_id": row["closed_verdict_id"]
        if row["needs_diff_review"] else None,
        "has_current_accepted_verdict": current is not None,
        "current_accepted_verdict_id": current["id"] if current is not None else None,
    }


def consignment_view(conn, code_or_id):
    consignment = dbm.require_consignment(conn, code_or_id)
    order = conn.execute("SELECT code FROM transport_orders WHERE id=?",
                         (consignment["transport_order_id"],)).fetchone()
    legs = []
    for row in conn.execute(
        "SELECT a.*, b.code AS box_code, i.code AS instrument_code FROM box_assignments a "
        "JOIN boxes b ON b.id=a.box_id LEFT JOIN instruments i ON i.id=a.instrument_id "
        "WHERE a.consignment_id=? ORDER BY a.boarded_at, a.id",
        (consignment["id"],),
    ).fetchall():
        legs.append({
            "box": row["box_code"],
            "instrument": row["instrument_code"],
            "boarded_at": row["boarded_at"],
            "boarded_at_iso": _iso(row["boarded_at"]),
            "alighted_at": row["alighted_at"],
            "alighted_at_iso": _iso(row["alighted_at"]),
            "temp_min_c": row["temp_min_c"],
            "temp_max_c": row["temp_max_c"],
        })
    handovers = [handover_view(conn, r["id"]) for r in conn.execute(
        "SELECT id FROM handovers WHERE consignment_id=? ORDER BY occurred_at, id",
        (consignment["id"],)).fetchall()]
    documents = [document_view(conn, r["id"]) for r in conn.execute(
        "SELECT id FROM coverage_documents WHERE consignment_id=? ORDER BY id",
        (consignment["id"],)).fetchall()]
    verdicts = [r["id"] for r in conn.execute(
        "SELECT id FROM verdicts WHERE consignment_id=? ORDER BY id",
        (consignment["id"],)).fetchall()]
    lines = [r["id"] for r in conn.execute(
        "SELECT id FROM reconciliation_lines WHERE consignment_id=? ORDER BY id",
        (consignment["id"],)).fetchall()]
    current = accepted_verdict(conn, consignment["id"])
    return {
        "code": consignment["code"],
        "transport_order": order["code"],
        "shipper": consignment["shipper"],
        "consignee": consignment["consignee"],
        "declared_value_cents": consignment["declared_value_cents"],
        "over_temp_threshold_secs": consignment["over_temp_threshold_secs"],
        "evidence_version": dbm.evidence_version(conn, consignment["id"]),
        "boxes": legs,
        "handovers": handovers,
        "coverage_documents": documents,
        "verdict_ids": verdicts,
        "latest_verdict_id": verdicts[-1] if verdicts else None,
        "current_accepted_verdict_id": current["id"] if current is not None else None,
        "reconciliation_line_ids": lines,
    }


def list_consignments(conn):
    return [consignment_view(conn, row["code"]) for row in conn.execute(
        "SELECT code FROM consignments ORDER BY id").fetchall()]


def list_orders(conn):
    return [order_view(conn, row["id"]) for row in conn.execute(
        "SELECT id FROM transport_orders ORDER BY id").fetchall()]


def list_instruments(conn):
    return [instrument_view(conn, row["id"]) for row in conn.execute(
        "SELECT id FROM instruments ORDER BY id").fetchall()]


def list_lines(conn, status=None):
    query = "SELECT id FROM reconciliation_lines"
    params = ()
    if status:
        query += " WHERE status=?"
        params = (status,)
    query += " ORDER BY id"
    return [line_view(conn, row["id"]) for row in conn.execute(query, params).fetchall()]


def list_verdicts(conn, consignment_code=None):
    query = "SELECT id FROM verdicts"
    params = ()
    if consignment_code:
        consignment = dbm.require_consignment(conn, consignment_code)
        query += " WHERE consignment_id=?"
        params = (consignment["id"],)
    query += " ORDER BY id"
    return [verdict_view(conn, row["id"]) for row in conn.execute(query, params).fetchall()]


def consignment_audit(conn, consignment_code):
    consignment = dbm.require_consignment(conn, consignment_code)
    events = []
    for row in conn.execute(
        "SELECT * FROM events WHERE consignment_id=? ORDER BY at, id",
        (consignment["id"],),
    ).fetchall():
        events.append({
            "at": row["at"],
            "at_iso": _iso(row["at"]),
            "kind": row["kind"],
            "detail": _json_load(row["detail_json"]),
        })
    return {"consignment": consignment["code"], "events": events}
