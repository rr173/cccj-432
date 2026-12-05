"""SQLite persistence, logical clock and evidence invalidation.

Everything (evidence and verdicts) lives in SQLite, so a process restart does
not lose state.  Timestamps assigned by the service come from a persisted
monotonic logical clock; business/device timestamps supplied by callers are
kept verbatim.
"""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from typing import Optional

from .errors import ApiError

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS transport_orders (
    id         INTEGER PRIMARY KEY,
    code       TEXT NOT NULL UNIQUE,
    vehicle    TEXT,
    created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS consignments (
    id                       INTEGER PRIMARY KEY,
    code                     TEXT NOT NULL UNIQUE,
    transport_order_id       INTEGER NOT NULL REFERENCES transport_orders(id),
    shipper                  TEXT NOT NULL,
    consignee                TEXT NOT NULL,
    declared_value_cents     INTEGER NOT NULL DEFAULT 0,
    over_temp_threshold_secs INTEGER NOT NULL,
    created_at               INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS boxes (
    id                 INTEGER PRIMARY KEY,
    code               TEXT NOT NULL UNIQUE,
    transport_order_id INTEGER NOT NULL REFERENCES transport_orders(id),
    created_at         INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS instruments (
    id              INTEGER PRIMARY KEY,
    code            TEXT NOT NULL UNIQUE,
    max_gap_seconds INTEGER NOT NULL DEFAULT 120,
    created_at      INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS box_assignments (
    id             INTEGER PRIMARY KEY,
    box_id         INTEGER NOT NULL REFERENCES boxes(id),
    consignment_id INTEGER NOT NULL REFERENCES consignments(id),
    boarded_at     INTEGER NOT NULL,
    alighted_at    INTEGER NOT NULL,
    temp_min_c     REAL NOT NULL,
    temp_max_c     REAL NOT NULL,
    instrument_id  INTEGER REFERENCES instruments(id),
    recorded_at    INTEGER NOT NULL,
    CHECK (alighted_at > boarded_at)
);

CREATE TABLE IF NOT EXISTS readings (
    id            INTEGER PRIMARY KEY,
    instrument_id INTEGER NOT NULL REFERENCES instruments(id),
    device_time   INTEGER NOT NULL,
    celsius       REAL NOT NULL,
    recorded_at   INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_readings_instrument_time
    ON readings(instrument_id, device_time);

CREATE TABLE IF NOT EXISTS calibrations (
    id                  INTEGER PRIMARY KEY,
    instrument_id       INTEGER NOT NULL REFERENCES instruments(id),
    device_from         INTEGER NOT NULL,
    device_to           INTEGER NOT NULL,
    offset_seconds      INTEGER NOT NULL,
    error_bound_seconds INTEGER NOT NULL,
    revision            INTEGER NOT NULL DEFAULT 1,
    status              TEXT NOT NULL DEFAULT 'active',
    superseded_at       INTEGER,
    note                TEXT,
    recorded_at         INTEGER NOT NULL,
    CHECK (device_to > device_from),
    CHECK (error_bound_seconds >= 0)
);
CREATE INDEX IF NOT EXISTS idx_calibrations_instrument
    ON calibrations(instrument_id, device_from);

CREATE TABLE IF NOT EXISTS handovers (
    id             INTEGER PRIMARY KEY,
    consignment_id INTEGER NOT NULL REFERENCES consignments(id),
    from_box_id    INTEGER NOT NULL REFERENCES boxes(id),
    to_box_id      INTEGER NOT NULL REFERENCES boxes(id),
    occurred_at    INTEGER NOT NULL,
    station        TEXT NOT NULL,
    witness        TEXT NOT NULL DEFAULT '',
    reported_at    INTEGER NOT NULL,
    recorded_at    INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS coverage_documents (
    id                 INTEGER PRIMARY KEY,
    consignment_id     INTEGER NOT NULL REFERENCES consignments(id),
    document_no        TEXT NOT NULL,
    revision           INTEGER NOT NULL DEFAULT 1,
    issuer             TEXT,
    valid_from         INTEGER NOT NULL,
    valid_to           INTEGER NOT NULL,
    all_boxes          INTEGER NOT NULL DEFAULT 0,
    status             TEXT NOT NULL DEFAULT 'active',
    superseded_at      INTEGER,
    recorded_at        INTEGER NOT NULL,
    UNIQUE (consignment_id, document_no, revision),
    CHECK (valid_to > valid_from)
);

CREATE TABLE IF NOT EXISTS coverage_scopes (
    document_id INTEGER NOT NULL REFERENCES coverage_documents(id),
    box_id      INTEGER NOT NULL REFERENCES boxes(id),
    PRIMARY KEY (document_id, box_id)
);

CREATE TABLE IF NOT EXISTS evidence_versions (
    consignment_id INTEGER PRIMARY KEY REFERENCES consignments(id),
    version        INTEGER NOT NULL DEFAULT 0,
    updated_at     INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS verdicts (
    id               INTEGER PRIMARY KEY,
    consignment_id   INTEGER NOT NULL REFERENCES consignments(id),
    outcome          TEXT NOT NULL,
    reasons_json     TEXT NOT NULL,
    details_json     TEXT NOT NULL,
    evidence_version INTEGER NOT NULL,
    status           TEXT NOT NULL DEFAULT 'draft',
    created_at       INTEGER NOT NULL,
    decided_at       INTEGER,
    invalidated_at   INTEGER,
    invalidated_note TEXT,
    superseded_by    INTEGER REFERENCES verdicts(id)
);
CREATE INDEX IF NOT EXISTS idx_verdicts_consignment
    ON verdicts(consignment_id, created_at);

CREATE TABLE IF NOT EXISTS verdict_approvals (
    id          INTEGER PRIMARY KEY,
    verdict_id  INTEGER NOT NULL REFERENCES verdicts(id),
    party_role  TEXT NOT NULL,
    signer      TEXT,
    approved_at INTEGER NOT NULL,
    UNIQUE (verdict_id, party_role)
);

CREATE TABLE IF NOT EXISTS reconciliation_lines (
    id                   INTEGER PRIMARY KEY,
    consignment_id       INTEGER NOT NULL REFERENCES consignments(id),
    amount_cents         INTEGER NOT NULL DEFAULT 0,
    status               TEXT NOT NULL DEFAULT 'open',
    verdict_id           INTEGER REFERENCES verdicts(id),
    verdict_outcome      TEXT,
    created_at           INTEGER NOT NULL,
    closed_at            INTEGER,
    closed_verdict_id    INTEGER REFERENCES verdicts(id),
    closed_verdict_outcome TEXT,
    needs_diff_review    INTEGER NOT NULL DEFAULT 0,
    diff_review_note     TEXT,
    diff_reviewed_at     INTEGER,
    diff_reviewed_by     TEXT,
    reviewed_amount_cents INTEGER
);
CREATE INDEX IF NOT EXISTS idx_recon_consignment
    ON reconciliation_lines(consignment_id, status);

CREATE TABLE IF NOT EXISTS events (
    id             INTEGER PRIMARY KEY,
    at             INTEGER NOT NULL,
    kind           TEXT NOT NULL,
    consignment_id INTEGER,
    detail_json    TEXT NOT NULL
);

-- --------------------------------------------------------------------------
-- emergency transfer: stations, trips, rescue orders and booked legs
-- --------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS stations (
    id         INTEGER PRIMARY KEY,
    code       TEXT NOT NULL UNIQUE,
    name       TEXT,
    cold_room  INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS trips (
    id               INTEGER PRIMARY KEY,
    code             TEXT NOT NULL UNIQUE,
    origin_station_id INTEGER NOT NULL REFERENCES stations(id),
    dest_station_id   INTEGER NOT NULL REFERENCES stations(id),
    depart_slot      INTEGER NOT NULL,
    arrive_slot      INTEGER NOT NULL,
    temp_c           REAL NOT NULL,
    capacity         INTEGER NOT NULL,
    accepting        INTEGER NOT NULL DEFAULT 1,
    created_at       INTEGER NOT NULL,
    CHECK (arrive_slot > depart_slot),
    CHECK (capacity >= 1)
);
CREATE INDEX IF NOT EXISTS idx_trips_slots ON trips(depart_slot, code);

CREATE TABLE IF NOT EXISTS box_cold_zones (
    box_id      INTEGER PRIMARY KEY REFERENCES boxes(id),
    temp_min_c  REAL NOT NULL,
    temp_max_c  REAL NOT NULL,
    recorded_at INTEGER NOT NULL,
    CHECK (temp_max_c >= temp_min_c)
);

CREATE TABLE IF NOT EXISTS rescue_orders (
    id                     INTEGER PRIMARY KEY,
    code                   TEXT NOT NULL UNIQUE,
    destination_station_id INTEGER NOT NULL REFERENCES stations(id),
    latest_slot            INTEGER NOT NULL,
    status                 TEXT NOT NULL DEFAULT 'booked',
    created_at             INTEGER NOT NULL,
    updated_at             INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS rescue_order_boxes (
    id                 INTEGER PRIMARY KEY,
    rescue_order_id    INTEGER NOT NULL REFERENCES rescue_orders(id),
    box_id             INTEGER NOT NULL REFERENCES boxes(id),
    origin_station_id  INTEGER NOT NULL REFERENCES stations(id),
    earliest_slot      INTEGER NOT NULL,
    UNIQUE (rescue_order_id, box_id)
);
CREATE INDEX IF NOT EXISTS idx_rescue_order_boxes_box
    ON rescue_order_boxes(box_id);

-- A leg is one booked ride of one box on one trip.  ``seq`` orders the legs
-- of a box.  Statuses: reserved -> loaded -> arrived, or reserved -> released.
CREATE TABLE IF NOT EXISTS transfer_legs (
    id                   INTEGER PRIMARY KEY,
    rescue_order_box_id  INTEGER NOT NULL REFERENCES rescue_order_boxes(id),
    trip_id              INTEGER NOT NULL REFERENCES trips(id),
    seq                  INTEGER NOT NULL,
    status               TEXT NOT NULL DEFAULT 'reserved',
    loaded_at            INTEGER,
    arrived_at           INTEGER,
    released_at          INTEGER,
    created_at           INTEGER NOT NULL,
    UNIQUE (rescue_order_box_id, seq)
);
CREATE INDEX IF NOT EXISTS idx_legs_trip_status ON transfer_legs(trip_id, status);
CREATE INDEX IF NOT EXISTS idx_legs_box ON transfer_legs(rescue_order_box_id, seq);

-- --------------------------------------------------------------------------
-- cold room repacking: supply batches, sealed parcels, repack slips,
-- batch recalls, whole-parcel deliveries and customer notice todos
-- --------------------------------------------------------------------------

-- A supply batch (供货批次) identified by the supplier's batch code.
CREATE TABLE IF NOT EXISTS supply_batches (
    id         INTEGER PRIMARY KEY,
    code       TEXT NOT NULL UNIQUE,
    supplier   TEXT,
    created_at INTEGER NOT NULL
);

-- One independently sealed parcel (一个封签包裹).  ``received`` parcels are the
-- goods registered at inbound; ``output`` parcels are born from a repack slip.
-- status: in_stock -> consumed (used as repack input) | delivered (whole parcel
-- handed to a customer).  A parcel carries the union of its source batches,
-- recomputed live from the current revision of every slip in its ancestry.
CREATE TABLE IF NOT EXISTS parcels (
    id              INTEGER PRIMARY KEY,
    seal            TEXT NOT NULL UNIQUE,
    site_id         INTEGER NOT NULL REFERENCES stations(id),
    kind            TEXT NOT NULL DEFAULT 'received',
    weight          INTEGER NOT NULL CHECK (weight > 0),
    status          TEXT NOT NULL DEFAULT 'in_stock',
    origin_batch_id INTEGER REFERENCES supply_batches(id),
    created_at      INTEGER NOT NULL,
    consumed_at     INTEGER,
    delivered_at    INTEGER
);
CREATE INDEX IF NOT EXISTS idx_parcels_site_status ON parcels(site_id, status);
CREATE INDEX IF NOT EXISTS idx_parcels_status ON parcels(status);
CREATE INDEX IF NOT EXISTS idx_parcels_origin_batch ON parcels(origin_batch_id);

-- A repack slip (分装单).  Corrections keep the same code and seals and add a
-- new revision; the allocation rows of ``current_revision`` are the live
-- matrix while every older revision remains for the auditable source chain.
CREATE TABLE IF NOT EXISTS repack_slips (
    id               INTEGER PRIMARY KEY,
    code             TEXT NOT NULL UNIQUE,
    site_id          INTEGER NOT NULL REFERENCES stations(id),
    current_revision INTEGER NOT NULL DEFAULT 1,
    created_at       INTEGER NOT NULL,
    updated_at       INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS repack_revisions (
    id         INTEGER PRIMARY KEY,
    slip_id    INTEGER NOT NULL REFERENCES repack_slips(id),
    revision   INTEGER NOT NULL,
    op_id      TEXT,
    note       TEXT,
    created_at INTEGER NOT NULL,
    UNIQUE (slip_id, revision)
);

-- One positive-weight edge of one slip revision: ``output`` takes ``weight``
-- from ``input``.  Only positive edges are stored; a missing pair is weight 0.
CREATE TABLE IF NOT EXISTS repack_allocations (
    id               INTEGER PRIMARY KEY,
    slip_id          INTEGER NOT NULL REFERENCES repack_slips(id),
    revision         INTEGER NOT NULL,
    input_parcel_id  INTEGER NOT NULL REFERENCES parcels(id),
    output_parcel_id INTEGER NOT NULL REFERENCES parcels(id),
    weight           INTEGER NOT NULL CHECK (weight > 0),
    created_at       INTEGER NOT NULL,
    UNIQUE (slip_id, revision, input_parcel_id, output_parcel_id)
);
CREATE INDEX IF NOT EXISTS idx_alloc_slip_rev
    ON repack_allocations(slip_id, revision);
CREATE INDEX IF NOT EXISTS idx_alloc_output ON repack_allocations(output_parcel_id);
CREATE INDEX IF NOT EXISTS idx_alloc_input ON repack_allocations(input_parcel_id);

-- A named batch recall (具名召回) initiated by the duty officer.  status is
-- active -> lifted; lifting never deletes the record (notification history
-- must still be explainable).
CREATE TABLE IF NOT EXISTS recalls (
    id         INTEGER PRIMARY KEY,
    code       TEXT NOT NULL UNIQUE,
    batch_id   INTEGER NOT NULL REFERENCES supply_batches(id),
    reason     TEXT,
    status     TEXT NOT NULL DEFAULT 'active',
    op_id      TEXT,
    issued_by  TEXT,
    created_at INTEGER NOT NULL,
    lifted_at  INTEGER,
    lift_op_id TEXT,
    lift_note  TEXT,
    lifted_by  TEXT
);
CREATE INDEX IF NOT EXISTS idx_recalls_batch_status ON recalls(batch_id, status);

-- A whole-parcel delivery with the customer and the unique receipt number.
-- parcel_id is unique: a parcel can be delivered at most once.
CREATE TABLE IF NOT EXISTS deliveries (
    id         INTEGER PRIMARY KEY,
    receipt    TEXT NOT NULL UNIQUE,
    parcel_id  INTEGER NOT NULL UNIQUE REFERENCES parcels(id),
    site_id    INTEGER NOT NULL REFERENCES stations(id),
    customer   TEXT NOT NULL,
    op_id      TEXT,
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_deliveries_customer ON deliveries(customer);

-- Materialised notification todo for one (recall, delivery receipt) pair.
-- Exactly the currently required todo (if any) is open; superseded needs are
-- marked invalidated and a later recurrence gets a NEW row/id so an old id can
-- never confirm a new todo.  A confirmed row freezes its original reply.
CREATE TABLE IF NOT EXISTS notification_todos (
    id                INTEGER PRIMARY KEY,
    code              TEXT NOT NULL UNIQUE,
    recall_id         INTEGER NOT NULL REFERENCES recalls(id),
    delivery_id       INTEGER NOT NULL REFERENCES deliveries(id),
    kind              TEXT NOT NULL,  -- recall | correction
    status            TEXT NOT NULL DEFAULT 'open',  -- open|confirmed|invalidated
    created_at        INTEGER NOT NULL,
    invalidated_at    INTEGER,
    invalidate_reason TEXT,
    confirmed_at      INTEGER,
    confirmed_by      TEXT,
    confirmation_id   INTEGER,
    response_json     TEXT
);
CREATE INDEX IF NOT EXISTS idx_todos_pair ON notification_todos(recall_id, delivery_id);
CREATE INDEX IF NOT EXISTS idx_todos_status ON notification_todos(status);

-- Immutable record of a notice the site confirmed as sent (no SMS/email here).
CREATE TABLE IF NOT EXISTS notification_confirmations (
    id           INTEGER PRIMARY KEY,
    todo_id      INTEGER NOT NULL REFERENCES notification_todos(id),
    recall_id    INTEGER NOT NULL REFERENCES recalls(id),
    delivery_id INTEGER NOT NULL REFERENCES deliveries(id),
    kind         TEXT NOT NULL,  -- recall | correction: what the customer was told
    confirmed_by TEXT,
    note         TEXT,
    confirmed_at INTEGER NOT NULL,
    response_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_confirmations_pair
    ON notification_confirmations(recall_id, delivery_id, id);

-- Caller-supplied operation ids for idempotent writes (survive restart).
CREATE TABLE IF NOT EXISTS operations (
    op_id        TEXT PRIMARY KEY,
    kind         TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    status_code  INTEGER NOT NULL,
    response_json TEXT NOT NULL,
    created_at   INTEGER NOT NULL
);

-- --------------------------------------------------------------------------
-- shelf stocktaking: shelves, shelf stays, stocktake rounds/scans/results
-- and shortage-loss freezes (independent of batch-recall sealing)
-- --------------------------------------------------------------------------

-- A shelf (货架) registered for one station.  Shelf codes are globally unique
-- so a shelf can be addressed without naming its site every time.
CREATE TABLE IF NOT EXISTS shelves (
    id         INTEGER PRIMARY KEY,
    code       TEXT NOT NULL UNIQUE,
    site_id    INTEGER NOT NULL REFERENCES stations(id),
    note       TEXT,
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_shelves_site ON shelves(site_id);

-- One continuous on-shelf stay (一次连续在架) of one parcel on one shelf.
-- A parcel has at most one open stay at a time; ending a stay and starting a
-- new one (move, off-shelf delivery/consumption then re-rack) opens a new row
-- so stocktakes can tell a returning parcel from one that never left.
CREATE TABLE IF NOT EXISTS shelf_stays (
    id          INTEGER PRIMARY KEY,
    parcel_id   INTEGER NOT NULL REFERENCES parcels(id),
    shelf_id    INTEGER NOT NULL REFERENCES shelves(id),
    started_at  INTEGER NOT NULL,
    ended_at    INTEGER,
    end_reason  TEXT,  -- moved | delivered | consumed
    UNIQUE (parcel_id, started_at)
);
CREATE INDEX IF NOT EXISTS idx_stays_parcel ON shelf_stays(parcel_id);
CREATE INDEX IF NOT EXISTS idx_stays_shelf_time
    ON shelf_stays(shelf_id, started_at);
CREATE UNIQUE INDEX IF NOT EXISTS idx_stays_open_one_per_parcel
    ON shelf_stays(parcel_id) WHERE ended_at IS NULL;

-- One stocktake round (盘点轮次) for one shelf.  Overlapping independent
-- rounds for the same shelf are allowed; each keeps its own scans and a
-- frozen result snapshot taken at closing.
CREATE TABLE IF NOT EXISTS stocktake_rounds (
    id           INTEGER PRIMARY KEY,
    code         TEXT NOT NULL UNIQUE,
    shelf_id     INTEGER NOT NULL REFERENCES shelves(id),
    status       TEXT NOT NULL DEFAULT 'open',  -- open | closed
    opened_at    INTEGER NOT NULL,
    opened_by    TEXT,
    closed_at    INTEGER,
    closed_by    TEXT,
    verified_count        INTEGER NOT NULL DEFAULT 0,
    shortage_count        INTEGER NOT NULL DEFAULT 0,
    recount_count         INTEGER NOT NULL DEFAULT 0,
    offbook_scan_count    INTEGER NOT NULL DEFAULT 0,
    result_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_rounds_shelf ON stocktake_rounds(shelf_id);
CREATE INDEX IF NOT EXISTS idx_rounds_status ON stocktake_rounds(status);

-- One accepted physical scan (实扫封签).  The classification is judged against
-- the book state *at scan acceptance* and stored verbatim: later book changes
-- never rewrite this row.  Only an on_shelf scan (valid=1) proves the
-- continuous stay it landed in.
CREATE TABLE IF NOT EXISTS stocktake_scans (
    id           INTEGER PRIMARY KEY,
    round_id     INTEGER NOT NULL REFERENCES stocktake_rounds(id),
    parcel_id    INTEGER REFERENCES parcels(id),  -- NULL for an unknown seal
    seal_text    TEXT NOT NULL,
    scanned_at   INTEGER NOT NULL,
    scanned_by   TEXT,
    note         TEXT,
    source       TEXT NOT NULL DEFAULT 'scan',  -- scan | recover_sighting
    valid        INTEGER NOT NULL DEFAULT 0,
    classification TEXT NOT NULL,  -- on_shelf | other_location | unknown_seal
                                   -- | delivered_or_consumed
    shelf_code_at_scan  TEXT,
    snapshot_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_scans_round ON stocktake_scans(round_id, id);
CREATE INDEX IF NOT EXISTS idx_scans_parcel ON stocktake_scans(parcel_id);
CREATE INDEX IF NOT EXISTS idx_scans_valid
    ON stocktake_scans(parcel_id, valid, scanned_at);

-- The frozen per-parcel result of one closed round (结盘结果项).  One row per
-- parcel still on the shelf at closing.
CREATE TABLE IF NOT EXISTS stocktake_round_items (
    id               INTEGER PRIMARY KEY,
    round_id         INTEGER NOT NULL REFERENCES stocktake_rounds(id),
    parcel_id        INTEGER NOT NULL REFERENCES parcels(id),
    stay_id          INTEGER NOT NULL REFERENCES shelf_stays(id),
    classification   TEXT NOT NULL,  -- verified | shortage_candidate | recount
    present_at_open  INTEGER NOT NULL,
    verified_scan_id INTEGER REFERENCES stocktake_scans(id),
    UNIQUE (round_id, parcel_id)
);
CREATE INDEX IF NOT EXISTS idx_round_items_round
    ON stocktake_round_items(round_id);

-- A freeze placed on a parcel.  reason=stocktake_loss freezes are confirmed
-- by a supervisor from a round's shortage candidates and released by a
-- recovery; reason=recall rows are not created here (recall sealing stays a
-- live derivation), the reason space is shared so views can name both
-- independent hold causes.  Lifting one never touches the other.
CREATE TABLE IF NOT EXISTS parcel_freezes (
    id            INTEGER PRIMARY KEY,
    code          TEXT NOT NULL UNIQUE,
    parcel_id     INTEGER NOT NULL REFERENCES parcels(id),
    reason        TEXT NOT NULL,  -- stocktake_loss
    status        TEXT NOT NULL DEFAULT 'active',  -- active | recovered
    source_round_id INTEGER REFERENCES stocktake_rounds(id),
    source_item_id  INTEGER REFERENCES stocktake_round_items(id),
    shelf_id      INTEGER NOT NULL REFERENCES shelves(id),
    created_at    INTEGER NOT NULL,
    created_by    TEXT,
    note          TEXT,
    recovered_at  INTEGER,
    recovered_by  TEXT,
    recover_note  TEXT,
    CHECK (reason IN ('stocktake_loss')),
    CHECK (status IN ('active', 'recovered'))
);
CREATE INDEX IF NOT EXISTS idx_freezes_parcel ON parcel_freezes(parcel_id);
CREATE INDEX IF NOT EXISTS idx_freezes_status ON parcel_freezes(status);
"""


def connect(path: str) -> sqlite3.Connection:
    directory = os.path.dirname(os.path.abspath(path))
    if directory:
        os.makedirs(directory, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def init_db(path: str) -> None:
    conn = connect(path)
    try:
        conn.executescript(SCHEMA)
        conn.execute("INSERT OR IGNORE INTO meta(key, value) VALUES ('clock', '1700000000')")
    finally:
        conn.close()


@contextmanager
def transaction(conn):
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except Exception:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def next_clock(conn) -> int:
    row = conn.execute("SELECT value FROM meta WHERE key='clock'").fetchone()
    value = int(row["value"]) + 1
    conn.execute("UPDATE meta SET value=? WHERE key='clock'", (str(value),))
    return value


def current_clock(conn) -> int:
    row = conn.execute("SELECT value FROM meta WHERE key='clock'").fetchone()
    return int(row["value"])


def ensure_evidence_row(conn, consignment_id: int, at: int | None = None) -> None:
    row = conn.execute(
        "SELECT * FROM evidence_versions WHERE consignment_id=?", (consignment_id,)
    ).fetchone()
    if row is None:
        conn.execute(
            "INSERT INTO evidence_versions(consignment_id, version, updated_at) VALUES (?, 0, ?)",
            (consignment_id, at if at is not None else current_clock(conn)),
        )


def evidence_version(conn, consignment_id: int) -> int:
    ensure_evidence_row(conn, consignment_id)
    row = conn.execute(
        "SELECT version FROM evidence_versions WHERE consignment_id=?", (consignment_id,)
    ).fetchone()
    return int(row["version"])


def _invalidate_verdicts(conn, consignment_id: int, reason: str, at: int) -> None:
    rows = conn.execute(
        "SELECT id, outcome, status FROM verdicts WHERE consignment_id=? "
        "AND status IN ('approved')",
        (consignment_id,),
    ).fetchall()
    for row in rows:
        conn.execute(
            "UPDATE verdicts SET status='invalidated', invalidated_at=?, invalidated_note=? "
            "WHERE id=?",
            (at, reason, row["id"]),
        )
        # Closed lines are frozen and flagged for a difference review.
        conn.execute(
            "UPDATE reconciliation_lines SET needs_diff_review=1, diff_review_note=? "
            "WHERE status='closed' AND closed_verdict_id=? AND needs_diff_review=0",
            (f"closed with invalidated verdict {row['id']}: {reason}", row["id"]),
        )
        # Open lines must not be closed on the expired conclusion any more.
        conn.execute(
            "UPDATE reconciliation_lines SET verdict_id=NULL, verdict_outcome=NULL "
            "WHERE status='open' AND verdict_id=?",
            (row["id"],),
        )
        conn.execute(
            "INSERT INTO events(at, kind, consignment_id, detail_json) "
            "VALUES (?, 'verdict_invalidated', ?, ?)",
            (at, consignment_id,
             json.dumps({"verdict_id": row["id"], "outcome": row["outcome"],
                         "reason": reason}, sort_keys=True)),
        )

    # Drafts that already carry an approval cannot be completed on old evidence.
    conn.execute(
        "UPDATE verdicts SET status='invalidated', invalidated_at=?, invalidated_note=? "
        "WHERE consignment_id=? AND status='draft' AND id IN "
        "(SELECT DISTINCT verdict_id FROM verdict_approvals)",
        (at, f"evidence changed before both approvals: {reason}", consignment_id),
    )


def bump_evidence(conn, consignment_id: Optional[int], reason: str) -> int | None:
    """Record changed evidence, retire accepted verdicts and return new version."""
    if consignment_id is None:
        return None
    at = next_clock(conn)
    ensure_evidence_row(conn, consignment_id, at)
    conn.execute(
        "UPDATE evidence_versions SET version=version+1, updated_at=? WHERE consignment_id=?",
        (at, consignment_id),
    )
    version = evidence_version(conn, consignment_id)
    conn.execute(
        "INSERT INTO events(at, kind, consignment_id, detail_json) VALUES (?, 'evidence', ?, ?)",
        (at, consignment_id, json.dumps({"reason": reason, "version": version},
                                        sort_keys=True)),
    )
    _invalidate_verdicts(conn, consignment_id, reason, at)
    return version


# ---------------------------------------------------------------------------
# lookup helpers
# ---------------------------------------------------------------------------

def _require(conn, table: str, code_or_id, kind: str, code_column: str = "code"):
    row = None
    if isinstance(code_or_id, int) and not isinstance(code_or_id, bool):
        row = conn.execute(f"SELECT * FROM {table} WHERE id=?", (code_or_id,)).fetchone()
    elif isinstance(code_or_id, str) and code_or_id.isdigit():
        row = conn.execute(f"SELECT * FROM {table} WHERE id=?",
                           (int(code_or_id),)).fetchone()
        if row is None:
            row = conn.execute(f"SELECT * FROM {table} WHERE {code_column}=?",
                               (code_or_id,)).fetchone()
    elif isinstance(code_or_id, str):
        row = conn.execute(f"SELECT * FROM {table} WHERE {code_column}=?",
                           (code_or_id,)).fetchone()
    if row is None:
        raise ApiError("not_found", f"{kind} {code_or_id!r} not found", 404)
    return row


def require_order(conn, code_or_id):
    return _require(conn, "transport_orders", code_or_id, "transport order")


def require_consignment(conn, code_or_id):
    return _require(conn, "consignments", code_or_id, "consignment")


def require_box(conn, code_or_id):
    return _require(conn, "boxes", code_or_id, "box")


def require_instrument(conn, code_or_id):
    return _require(conn, "instruments", code_or_id, "instrument")


def require_station(conn, code_or_id):
    return _require(conn, "stations", code_or_id, "station")


def require_trip(conn, code_or_id):
    return _require(conn, "trips", code_or_id, "trip")


def require_rescue_order(conn, code_or_id):
    return _require(conn, "rescue_orders", code_or_id, "rescue order")


def row_to_dict(row) -> Optional[dict]:
    if row is None:
        return None
    return {key: row[key] for key in row.keys()}
