"""Evidence snapshot: everything the pure engine needs, read from SQLite."""

from __future__ import annotations

from typing import Dict, List


def load_snapshot(conn, consignment_id: int) -> dict:
    consignment = conn.execute(
        "SELECT * FROM consignments WHERE id=?", (consignment_id,)
    ).fetchone()

    legs = []
    for row in conn.execute(
        """
        SELECT a.*, b.code AS box_code, i.code AS instrument_code
        FROM box_assignments a
        JOIN boxes b ON b.id = a.box_id
        LEFT JOIN instruments i ON i.id = a.instrument_id
        WHERE a.consignment_id=?
        ORDER BY a.boarded_at, a.alighted_at, a.id
        """,
        (consignment_id,),
    ).fetchall():
        legs.append({
            "box": row["box_code"],
            "instrument": row["instrument_code"],
            "boarded_at": row["boarded_at"],
            "alighted_at": row["alighted_at"],
            "temp_min_c": row["temp_min_c"],
            "temp_max_c": row["temp_max_c"],
            "recorded_at": row["recorded_at"],
        })

    handovers = []
    for row in conn.execute(
        """
        SELECT h.*, f.code AS from_code, t.code AS to_code
        FROM handovers h
        JOIN boxes f ON f.id = h.from_box_id
        JOIN boxes t ON t.id = h.to_box_id
        WHERE h.consignment_id=?
        ORDER BY h.occurred_at, h.id
        """,
        (consignment_id,),
    ).fetchall():
        handovers.append({
            "id": row["id"],
            "from_box": row["from_code"],
            "to_box": row["to_code"],
            "occurred_at": row["occurred_at"],
            "station": row["station"],
            "witness": row["witness"],
            "reported_at": row["reported_at"],
        })

    documents = []
    for row in conn.execute(
        "SELECT * FROM coverage_documents WHERE consignment_id=? ORDER BY id",
        (consignment_id,),
    ).fetchall():
        scopes = conn.execute(
            "SELECT b.code AS code FROM coverage_scopes s "
            "JOIN boxes b ON b.id = s.box_id WHERE s.document_id=?",
            (row["id"],),
        ).fetchall()
        documents.append({
            "id": row["id"],
            "document_no": row["document_no"],
            "revision": row["revision"],
            "issuer": row["issuer"],
            "valid_from": row["valid_from"],
            "valid_to": row["valid_to"],
            "status": row["status"],
            "all_boxes": bool(row["all_boxes"]),
            "boxes": sorted(scope["code"] for scope in scopes),
        })

    instruments: Dict[str, dict] = {}
    for leg in legs:
        code = leg["instrument"]
        if not code or code in instruments:
            continue
        row = conn.execute("SELECT * FROM instruments WHERE code=?", (code,)).fetchone()
        calibrations = []
        for cal in conn.execute(
            "SELECT * FROM calibrations WHERE instrument_id=? ORDER BY device_from, id",
            (row["id"],),
        ).fetchall():
            calibrations.append({
                "device_from": cal["device_from"],
                "device_to": cal["device_to"],
                "offset_seconds": cal["offset_seconds"],
                "error_bound_seconds": cal["error_bound_seconds"],
                "revision": cal["revision"],
                "active": cal["status"] == "active",
            })
        readings = []
        for reading in conn.execute(
            "SELECT device_time, celsius FROM readings WHERE instrument_id=? "
            "ORDER BY device_time, id",
            (row["id"],),
        ).fetchall():
            readings.append({
                "device_time": reading["device_time"],
                "celsius": reading["celsius"],
            })
        instruments[code] = {
            "code": code,
            "max_gap_seconds": row["max_gap_seconds"],
            "calibrations": calibrations,
            "readings": readings,
        }

    return {
        "consignment": {
            "id": consignment["id"],
            "code": consignment["code"],
            "shipper": consignment["shipper"],
            "consignee": consignment["consignee"],
            "declared_value_cents": consignment["declared_value_cents"],
            "over_temp_threshold_secs": consignment["over_temp_threshold_secs"],
        },
        "legs": legs,
        "handovers": handovers,
        "documents": documents,
        "instruments": instruments,
    }
