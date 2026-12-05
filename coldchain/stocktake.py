"""Shelf stocktaking, shortage freezes and on-shelf placement history.

Business model (see README "货架盘点与盘亏冻结"):

* Every station can register shelves (货架).  An in-stock parcel starts
  *unracked* (no shelf); staff put it on a shelf of its own station or move it
  between that station's shelves.  One seal has at most one open shelf stay at
  a time; re-racking on the same shelf is an idempotent no-op, while leaving a
  shelf and coming back opens a brand-new stay.
* Delivery and repack input consumption end the parcel's open stay (离架).
* A stocktake round covers exactly one shelf; the same shelf may have several
  overlapping, fully independent rounds.  After opening, physical scans are
  submitted one seal at a time and judged against the book state **at scan
  acceptance**.  The classification is frozen on the scan row, so later book
  movement can never rewrite an accepted physical observation.
* Only a scan taken while the parcel really is on that shelf
  (``classification='on_shelf'``) is a valid sighting and only proves the one
  continuous stay it lands in.  Scans of seals not on the shelf are still kept
  and distinguished as ``unknown_seal`` (off-book), ``other_location`` (on
  another shelf or unracked) or ``delivered_or_consumed``.
* At closing, every parcel still on the shelf becomes one result item:
  ``verified`` if this stay has a valid round scan; ``shortage_candidate`` if
  it has been on the shelf continuously since the round opened with no scan;
  everything else is ``recount`` (it left and came back, or arrived during
  the round).  The result and all scans are frozen and stay queryable.
* A supervisor confirms a shortage candidate into an active
  ``stocktake_loss`` freeze only while the parcel is still in that same
  continuous stay and no other round has gained a valid sighting of it since
  this round opened.  A freeze blocks moves, delivery and repack input.
* Finding the parcel again releases that specific freeze (找回); the recovery
  is itself a valid sighting for any open round of the shelf where it was
  found.  Batch-recall sealing (in ``coldroom.py``) and shortage freezes are
  independent: releasing one never bypasses the other.

All writes are single SQLite immediate transactions, optionally idempotent
through the shared ``operations`` table when the caller supplies ``op_id``;
the logical clock gives every operation a total order, so interleaved
placement / delivery / repack / recall / stocktake operations are always
explainable as one complete operation taking effect after another.
"""

from __future__ import annotations

import json
from typing import Optional

from . import db as dbm
from . import coldroom
from .errors import ApiError

# Scan classifications, frozen at scan-acceptance time.
SCAN_ON_SHELF = "on_shelf"
SCAN_OTHER_LOCATION = "other_location"
SCAN_UNKNOWN = "unknown_seal"
SCAN_GONE = "delivered_or_consumed"
SCAN_CLASSES = (SCAN_ON_SHELF, SCAN_OTHER_LOCATION, SCAN_UNKNOWN, SCAN_GONE)

# Closing classifications.
ITEM_VERIFIED = "verified"
ITEM_SHORTAGE = "shortage_candidate"
ITEM_RECOUNT = "recount"

ROUND_OPEN = "open"
ROUND_CLOSED = "closed"

FREEZE_LOSS = "stocktake_loss"
FREEZE_ACTIVE = "active"
FREEZE_RECOVERED = "recovered"

SOURCE_SCAN = "scan"
SOURCE_RECOVER = "recover_sighting"

# Parcel location kinds exposed in queries.
LOC_SHELF = "shelf"
LOC_UNRACKED = "unracked"
LOC_DELIVERED = "delivered"
LOC_CONSUMED = "consumed"

# Parcel status strings (mirror coldroom constants; kept literal here so this
# module never touches the partially-loaded half of the import cycle).
PARCEL_IN_STOCK = "in_stock"
PARCEL_DELIVERED = "delivered"
PARCEL_CONSUMED = "consumed"


def _code(body, keys, *, field=None, required=True, default=None):
    # Resolved at call time: coldroom and stocktake import each other.
    return coldroom._code(body, keys, field=field, required=required,
                          default=default)


def _pick(body, keys, default=None):
    return coldroom._pick(body, keys, default)


def _event(conn, at, kind, detail):
    coldroom._event(conn, at, kind, detail)


def read_snapshot(conn):
    return coldroom.read_snapshot(conn)


def write_op(conn, body, kind, scope, work):
    return coldroom.write_op(conn, body, kind, scope, work)


def require_seal(conn, seal):
    return coldroom.require_seal(conn, seal)


# ---------------------------------------------------------------------------
# lookups
# ---------------------------------------------------------------------------

def require_shelf(conn, code_or_id):
    if isinstance(code_or_id, int) or (isinstance(code_or_id, str)
                                       and code_or_id.isdigit()):
        row = conn.execute(
            "SELECT sh.*, s.code AS site_code, s.name AS site_name, "
            "s.cold_room AS site_cold_room FROM shelves sh "
            "JOIN stations s ON s.id=sh.site_id WHERE sh.id=?",
            (int(code_or_id),)).fetchone()
    else:
        row = conn.execute(
            "SELECT sh.*, s.code AS site_code, s.name AS site_name, "
            "s.cold_room AS site_cold_room FROM shelves sh "
            "JOIN stations s ON s.id=sh.site_id WHERE sh.code=?",
            (code_or_id,)).fetchone()
    if row is None:
        raise ApiError("not_found",
                       f"shelf {code_or_id!r} not found", 404,
                       {"shelf": str(code_or_id)})
    return row


def require_round(conn, code_or_id):
    if isinstance(code_or_id, int) or (isinstance(code_or_id, str)
                                       and code_or_id.isdigit()):
        row = conn.execute("SELECT * FROM stocktake_rounds WHERE id=?",
                           (int(code_or_id),)).fetchone()
    else:
        row = conn.execute("SELECT * FROM stocktake_rounds WHERE code=?",
                           (code_or_id,)).fetchone()
    if row is None:
        raise ApiError("not_found",
                       f"stocktake round {code_or_id!r} not found", 404,
                       {"round": str(code_or_id)})
    return row


def require_freeze(conn, code_or_id):
    if isinstance(code_or_id, int) or (isinstance(code_or_id, str)
                                       and code_or_id.isdigit()):
        row = conn.execute("SELECT * FROM parcel_freezes WHERE id=?",
                           (int(code_or_id),)).fetchone()
    else:
        row = conn.execute("SELECT * FROM parcel_freezes WHERE code=?",
                           (code_or_id,)).fetchone()
    if row is None:
        raise ApiError("not_found",
                       f"parcel freeze {code_or_id!r} not found", 404,
                       {"freeze": str(code_or_id)})
    return row


def _open_stay(conn, parcel_id: int):
    return conn.execute(
        "SELECT st.*, sh.code AS shelf_code, sh.site_id AS shelf_site_id "
        "FROM shelf_stays st JOIN shelves sh ON sh.id=st.shelf_id "
        "WHERE st.parcel_id=? AND st.ended_at IS NULL",
        (parcel_id,)).fetchone()


def _next_code(conn, table: str, prefix: str) -> str:
    row = conn.execute(f"SELECT MAX(id) AS m FROM {table}").fetchone()
    return f"{prefix}{(row['m'] or 0) + 1:06d}"


def active_loss_freeze(conn, parcel_id: int):
    return conn.execute(
        "SELECT * FROM parcel_freezes WHERE parcel_id=? AND reason=? "
        "AND status=?", (parcel_id, FREEZE_LOSS, FREEZE_ACTIVE),
    ).fetchone()


def ensure_not_loss_frozen(conn, parcel_id: int, action: str):
    """Raise ``parcel_sealed`` if a shortage freeze blocks this parcel."""
    freeze = active_loss_freeze(conn, parcel_id)
    if freeze is not None:
        raise ApiError(
            "parcel_sealed",
            f"parcel is held by stocktake-loss freeze {freeze['code']!r}; "
            f"{action} is blocked until it is recovered", 409,
            {"freeze": freeze["code"], "freeze_reason": FREEZE_LOSS})


def end_open_stay(conn, parcel_id: int, at: int, reason: str):
    """Hook for delivery / repack consumption: leave whatever shelf it is on."""
    conn.execute(
        "UPDATE shelf_stays SET ended_at=?, end_reason=? "
        "WHERE parcel_id=? AND ended_at IS NULL",
        (at, reason, parcel_id),
    )


# ---------------------------------------------------------------------------
# shelves and placement
# ---------------------------------------------------------------------------

def register_shelf(conn, body):
    def work(conn, at):
        code = _code(body, ("code", "shelf", "shelf_code"), field="code")
        site_code = _code(body, ("site", "site_code", "station", "station_code"),
                          field="site")
        site = dbm.require_station(conn, site_code)
        existing = conn.execute("SELECT * FROM shelves WHERE code=?",
                                (code,)).fetchone()
        if existing is not None:
            return 200, shelf_view(conn, require_shelf(conn, existing["id"]))
        note = _code(body, ("note", "memo", "description"), required=False)
        cur = conn.execute(
            "INSERT INTO shelves(code, site_id, note, created_at) "
            "VALUES (?, ?, ?, ?)", (code, site["id"], note, at),
        )
        _event(conn, at, "stocktake_shelf_registered",
               {"shelf": code, "site": site["code"]})
        return 201, shelf_view(conn, require_shelf(conn, cur.lastrowid))

    return write_op(conn, body, "stocktake.shelf.create",
                    f"shelf:{body.get('code') if isinstance(body, dict) else ''}",
                    work)


def place_parcel(conn, body):
    """Put an unracked in-stock parcel on a shelf, or move between shelves."""
    def work(conn, at):
        seal = _code(body, ("seal", "seal_code", "parcel", "parcel_seal"),
                     field="seal")
        shelf_code = _code(body, ("shelf", "shelf_code", "to_shelf", "location"),
                           field="shelf")
        parcel = require_seal(conn, seal)
        shelf = require_shelf(conn, shelf_code)
        if parcel["site_id"] != shelf["site_id"]:
            raise ApiError(
                "wrong_site",
                f"parcel {seal!r} belongs to site {parcel['site_code']!r}; "
                f"shelf {shelf_code!r} belongs to {shelf['site_code']!r}", 409,
                {"seal": seal, "parcel_site": parcel["site_code"],
                 "shelf_site": shelf["site_code"]})
        if parcel["status"] != PARCEL_IN_STOCK:
            raise ApiError(
                "parcel_not_in_stock",
                f"parcel {seal!r} is {parcel['status']}; only in-stock parcels "
                "can be placed on a shelf", 409,
                {"seal": seal, "status": parcel["status"]})
        ensure_not_loss_frozen(conn, parcel["id"], "shelf placement / move")
        stay = _open_stay(conn, parcel["id"])
        moved = False
        if stay is not None:
            if stay["shelf_id"] == shelf["id"]:
                # Same seal on the same shelf: treated as standing still.
                _event(conn, at, "stocktake_place_noop",
                       {"seal": seal, "shelf": shelf_code})
                return 200, placement_view(conn, parcel, stay, moved=False)
            conn.execute(
                "UPDATE shelf_stays SET ended_at=?, end_reason='moved' WHERE id=?",
                (at, stay["id"]))
            moved = True
        cur = conn.execute(
            "INSERT INTO shelf_stays(parcel_id, shelf_id, started_at) "
            "VALUES (?, ?, ?)", (parcel["id"], shelf["id"], at),
        )
        new_stay = conn.execute("SELECT * FROM shelf_stays WHERE id=?",
                                (cur.lastrowid,)).fetchone()
        _event(conn, at,
               "stocktake_moved" if moved else "stocktake_placed",
               {"seal": seal, "shelf": shelf_code,
                "from_shelf": stay["shelf_code"] if stay is not None else None,
                "stay_id": new_stay["id"]})
        return 200, placement_view(conn, parcel, new_stay, moved=moved)

    return write_op(conn, body, "stocktake.place",
                    f"place:{body.get('seal') if isinstance(body, dict) else ''}",
                    work)


# ---------------------------------------------------------------------------
# rounds and scans
# ---------------------------------------------------------------------------

def open_round(conn, body):
    def work(conn, at):
        shelf_code = _code(body, ("shelf", "shelf_code"), field="shelf")
        shelf = require_shelf(conn, shelf_code)
        code = _code(body, ("code", "round", "round_code"), required=False)
        if code is not None and conn.execute(
                "SELECT 1 FROM stocktake_rounds WHERE code=?", (code,)).fetchone():
            raise ApiError("round_exists",
                           f"stocktake round {code!r} already exists", 409,
                           {"round": code})
        if code is None:
            code = _next_code(conn, "stocktake_rounds", "ROUND-")
        opened_by = _code(body, ("by", "opened_by", "operator", "officer"),
                          required=False)
        note = _code(body, ("note", "memo"), required=False)
        cur = conn.execute(
            "INSERT INTO stocktake_rounds(code, shelf_id, status, opened_at, "
            "opened_by) VALUES (?, ?, ?, ?, ?)",
            (code, shelf["id"], ROUND_OPEN, at, opened_by),
        )
        _event(conn, at, "stocktake_round_opened",
               {"round": code, "shelf": shelf_code, "by": opened_by,
                "note": note})
        return 201, round_view(conn, conn.execute(
            "SELECT * FROM stocktake_rounds WHERE id=?",
            (cur.lastrowid,)).fetchone())

    return write_op(conn, body, "stocktake.round.open",
                    f"round-open:{body.get('shelf') if isinstance(body, dict) else ''}",
                    work)


def _classify_scan(conn, round_row, seal: str):
    """Judge a scanned seal against the book state right now."""
    parcel = conn.execute(
        "SELECT p.*, s.code AS site_code FROM parcels p "
        "JOIN stations s ON s.id=p.site_id WHERE p.seal=?", (seal,),
    ).fetchone()
    if parcel is None:
        return SCAN_UNKNOWN, None, None, {"seal": seal, "known": False}
    stay = _open_stay(conn, parcel["id"])
    if parcel["status"] == PARCEL_IN_STOCK and stay is not None:
        on_this_shelf = stay["shelf_id"] == round_row["shelf_id"]
        if on_this_shelf:
            snapshot = {
                "seal": seal, "known": True, "parcel_status": parcel["status"],
                "on_shelf": True, "shelf": stay["shelf_code"],
                "shelf_id": stay["shelf_id"], "stay_id": stay["id"],
            }
            return SCAN_ON_SHELF, parcel, stay, snapshot
        snapshot = {
            "seal": seal, "known": True, "parcel_status": parcel["status"],
            "on_shelf": True, "shelf": stay["shelf_code"],
            "shelf_id": stay["shelf_id"], "target_shelf_id": round_row["shelf_id"],
        }
        return SCAN_OTHER_LOCATION, parcel, stay, snapshot
    if parcel["status"] in (PARCEL_DELIVERED, PARCEL_CONSUMED):
        return SCAN_GONE, parcel, stay, {
            "seal": seal, "known": True, "parcel_status": parcel["status"],
            "on_shelf": False}
    # In stock but without an open stay -> still unracked.
    return SCAN_OTHER_LOCATION, parcel, stay, {
        "seal": seal, "known": True, "parcel_status": parcel["status"],
        "on_shelf": False, "location": LOC_UNRACKED}


def submit_scan(conn, round_ref, body):
    def work(conn, at):
        round_row = require_round(conn, round_ref)
        if round_row["status"] != ROUND_OPEN:
            raise ApiError("round_not_open",
                           f"round {round_row['code']!r} is {round_row['status']}; "
                           "it no longer accepts scans", 409,
                           {"round": round_row["code"], "status": round_row["status"]})
        seal = _code(body, ("seal", "seal_code", "parcel", "parcel_seal"),
                     field="seal")
        scanned_by = _code(body, ("by", "scanned_by", "operator", "officer"),
                           required=False)
        note = _code(body, ("note", "memo"), required=False)
        source = _pick(body, ("source",)) or SOURCE_SCAN
        if source not in (SOURCE_SCAN, SOURCE_RECOVER):
            raise ApiError("invalid_field",
                           "field 'source' must be 'scan' or 'recover_sighting'",
                           400, {"field": "source"})
        classification, parcel, stay, snapshot = _classify_scan(
            conn, round_row, seal)
        valid = 1 if classification == SCAN_ON_SHELF else 0
        cur = conn.execute(
            "INSERT INTO stocktake_scans(round_id, parcel_id, seal_text, "
            "scanned_at, scanned_by, note, source, valid, classification, "
            "shelf_code_at_scan, snapshot_json) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (round_row["id"], parcel["id"] if parcel is not None else None,
             seal, at, scanned_by, note, source, valid, classification,
             stay["shelf_code"] if stay is not None else None,
             json.dumps(snapshot, sort_keys=True, ensure_ascii=False)),
        )
        scan_id = cur.lastrowid
        _event(conn, at, "stocktake_scan",
               {"round": round_row["code"], "seal": seal,
                "classification": classification, "valid": bool(valid),
                "source": source, "scan_id": scan_id})
        payload = scan_view(conn, conn.execute(
            "SELECT * FROM stocktake_scans WHERE id=?", (scan_id,)).fetchone())
        payload["round"] = round_row["code"]
        return 201, payload

    return write_op(conn, body, "stocktake.scan",
                    f"scan:{round_ref}", work)


def close_round(conn, round_ref, body):
    def work(conn, at):
        round_row = require_round(conn, round_ref)
        if round_row["status"] != ROUND_OPEN:
            raise ApiError("round_not_open",
                           f"round {round_row['code']!r} is already closed; the "
                           "frozen result is unchanged", 409,
                           {"round": round_row["code"],
                            "status": round_row["status"]})
        closed_by = _code(body, ("by", "closed_by", "operator", "officer"),
                          required=False)
        note = _code(body, ("note", "memo"), required=False)
        opened_at = round_row["opened_at"]
        # Every parcel currently still on the shelf gets one result item.
        current = conn.execute(
            "SELECT st.*, p.seal AS parcel_seal, p.id AS parcel_id "
            "FROM shelf_stays st JOIN parcels p ON p.id=st.parcel_id "
            "WHERE st.shelf_id=? AND st.ended_at IS NULL ORDER BY st.id",
            (round_row["shelf_id"],)).fetchall()
        valid_scans = conn.execute(
            "SELECT * FROM stocktake_scans WHERE round_id=? AND valid=1 "
            "ORDER BY id", (round_row["id"],)).fetchall()
        # A valid scan only proves the *one continuous stay* it landed in, so
        # scans are keyed by (parcel, stay): a parcel that left and came back
        # on a new stay is not verified by a scan taken before it left.
        scans_by_stay: dict[tuple[int, int], object] = {}
        for scan in valid_scans:
            try:
                snap = json.loads(scan["snapshot_json"])
            except (json.JSONDecodeError, TypeError):
                snap = {}
            stay_id = snap.get("stay_id")
            if stay_id is not None:
                scans_by_stay.setdefault(
                    (scan["parcel_id"], int(stay_id)), scan)
        items = []
        counts = {ITEM_VERIFIED: 0, ITEM_SHORTAGE: 0, ITEM_RECOUNT: 0}
        for stay in current:
            present_at_open = stay["started_at"] < opened_at
            scan = scans_by_stay.get((stay["parcel_id"], stay["id"]))
            if scan is not None:
                classification = ITEM_VERIFIED
                scan_id = scan["id"]
            elif present_at_open:
                classification = ITEM_SHORTAGE
                scan_id = None
            else:
                # Arrived during the round, or left and came back (new stay
                # starting at/after opening): needs a recount rather than a
                # loss claim.
                classification = ITEM_RECOUNT
                scan_id = None
            cur = conn.execute(
                "INSERT INTO stocktake_round_items(round_id, parcel_id, stay_id, "
                "classification, present_at_open, verified_scan_id) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (round_row["id"], stay["parcel_id"], stay["id"], classification,
                 1 if present_at_open else 0, scan_id),
            )
            items.append(conn.execute(
                "SELECT * FROM stocktake_round_items WHERE id=?",
                (cur.lastrowid,)).fetchone())
            counts[classification] += 1
        offbook = conn.execute(
            "SELECT COUNT(*) AS n FROM stocktake_scans WHERE round_id=? "
            "AND classification=?", (round_row["id"], SCAN_UNKNOWN),
        ).fetchone()["n"]
        result = {
            "round": round_row["code"],
            "closed_at": at,
            "items": [round_item_view(conn, item) for item in items],
        }
        conn.execute(
            "UPDATE stocktake_rounds SET status=?, closed_at=?, closed_by=?, "
            "verified_count=?, shortage_count=?, recount_count=?, "
            "offbook_scan_count=?, result_json=? WHERE id=?",
            (ROUND_CLOSED, at, closed_by, counts[ITEM_VERIFIED],
             counts[ITEM_SHORTAGE], counts[ITEM_RECOUNT], offbook,
             json.dumps(result, sort_keys=True, ensure_ascii=False),
             round_row["id"]),
        )
        _event(conn, at, "stocktake_round_closed",
               {"round": round_row["code"], "by": closed_by, "note": note,
                "verified": counts[ITEM_VERIFIED],
                "shortage_candidates": counts[ITEM_SHORTAGE],
                "recount": counts[ITEM_RECOUNT],
                "offbook_scans": offbook})
        return 200, round_view(conn, conn.execute(
            "SELECT * FROM stocktake_rounds WHERE id=?",
            (round_row["id"],)).fetchone())

    return write_op(conn, body, "stocktake.round.close",
                    f"round-close:{round_ref}", work)


# ---------------------------------------------------------------------------
# shortage freezes and recovery
# ---------------------------------------------------------------------------

def _other_round_sighting(conn, parcel_id: int, since_at: int,
                          exclude_round_id: int):
    """A valid sighting of this parcel in another round at/after ``since_at``."""
    return conn.execute(
        "SELECT sc.*, r.code AS round_code, r.shelf_id AS round_shelf_id "
        "FROM stocktake_scans sc JOIN stocktake_rounds r ON r.id=sc.round_id "
        "WHERE sc.parcel_id=? AND sc.valid=1 AND sc.scanned_at>=? "
        "AND sc.round_id<>? ORDER BY sc.id LIMIT 1",
        (parcel_id, since_at, exclude_round_id),
    ).fetchone()


def confirm_shortage_freeze(conn, round_ref, body):
    def work(conn, at):
        round_row = require_round(conn, round_ref)
        seal = _code(body, ("seal", "seal_code", "parcel", "parcel_seal"),
                     field="seal")
        parcel = require_seal(conn, seal)
        if round_row["status"] != ROUND_CLOSED:
            raise ApiError("round_not_closed",
                           "a shortage freeze can only be confirmed from a closed "
                           "round", 409, {"round": round_row["code"],
                                          "status": round_row["status"]})
        item = conn.execute(
            "SELECT * FROM stocktake_round_items WHERE round_id=? AND parcel_id=?",
            (round_row["id"], parcel["id"])).fetchone()
        if item is None or item["classification"] != ITEM_SHORTAGE:
            raise ApiError(
                "not_shortage_candidate",
                f"parcel {seal!r} is not a shortage candidate of round "
                f"{round_row['code']!r}; the original stocktake record is kept",
                409, {"round": round_row["code"], "seal": seal})
        stay = _open_stay(conn, parcel["id"])
        if stay is None or stay["id"] != item["stay_id"]:
            raise ApiError(
                "stay_changed",
                f"parcel {seal!r} is no longer in the continuous on-shelf stay "
                "recorded by this round; freeze refused and the original "
                "stocktake record is kept", 409,
                {"round": round_row["code"], "seal": seal,
                 "recorded_stay_id": item["stay_id"]})
        sighting = _other_round_sighting(
            conn, parcel["id"], round_row["opened_at"], round_row["id"])
        if sighting is not None:
            raise ApiError(
                "seen_elsewhere",
                f"parcel {seal!r} was validly scanned in round "
                f"{sighting['round_code']!r} after this round opened; freeze "
                "refused and the original stocktake record is kept", 409,
                {"round": round_row["code"], "seal": seal,
                 "other_round": sighting["round_code"],
                 "scanned_at": sighting["scanned_at"]})
        existing = active_loss_freeze(conn, parcel["id"])
        if existing is not None:
            raise ApiError(
                "freeze_exists",
                f"parcel {seal!r} already has an active stocktake-loss freeze "
                f"{existing['code']!r}; the original stocktake record is kept",
                409, {"seal": seal, "freeze": existing["code"]})
        by = _code(body, ("by", "confirmed_by", "supervisor", "officer"),
                   required=False)
        note = _code(body, ("note", "memo", "reason"), required=False)
        code = _code(body, ("code", "freeze", "freeze_code"), required=False)
        if code is not None and conn.execute(
                "SELECT 1 FROM parcel_freezes WHERE code=?", (code,)).fetchone():
            raise ApiError("freeze_exists",
                           f"freeze code {code!r} already exists", 409,
                           {"freeze": code})
        if code is None:
            code = _next_code(conn, "parcel_freezes", "FZ-")
        cur = conn.execute(
            "INSERT INTO parcel_freezes(code, parcel_id, reason, status, "
            "source_round_id, source_item_id, shelf_id, created_at, created_by, "
            "note) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (code, parcel["id"], FREEZE_LOSS, FREEZE_ACTIVE, round_row["id"],
             item["id"], stay["shelf_id"], at, by, note),
        )
        _event(conn, at, "stocktake_freeze_confirmed",
               {"freeze": code, "seal": seal, "round": round_row["code"],
                "shelf": stay["shelf_code"], "by": by})
        return 201, freeze_view(conn, conn.execute(
            "SELECT * FROM parcel_freezes WHERE id=?",
            (cur.lastrowid,)).fetchone())

    return write_op(conn, body, "stocktake.freeze.confirm",
                    f"freeze:{round_ref}", work)


def recover_freeze(conn, freeze_ref, body):
    """Staff found the parcel: release one specific shortage freeze."""
    def work(conn, at):
        freeze = require_freeze(conn, freeze_ref)
        if freeze["status"] != FREEZE_ACTIVE:
            raise ApiError("freeze_not_active",
                           f"freeze {freeze['code']!r} is already {freeze['status']}",
                           409, {"freeze": freeze["code"], "status": freeze["status"]})
        parcel = conn.execute(
            "SELECT p.*, s.code AS site_code FROM parcels p "
            "JOIN stations s ON s.id=p.site_id WHERE p.id=?",
            (freeze["parcel_id"],)).fetchone()
        stay = _open_stay(conn, parcel["id"])
        found_shelf_code = _code(
            body, ("shelf", "shelf_code", "found_shelf", "location"),
            required=False)
        if stay is None:
            raise ApiError(
                "parcel_not_on_shelf",
                f"parcel {parcel['seal']!r} is not currently on any shelf; it "
                "must be placed on a shelf before its freeze can be recovered",
                409, {"seal": parcel["seal"]})
        if found_shelf_code is not None:
            found_shelf = require_shelf(conn, found_shelf_code)
            if found_shelf["id"] != stay["shelf_id"]:
                raise ApiError(
                    "wrong_shelf",
                    f"parcel {parcel['seal']!r} is on shelf {stay['shelf_code']!r} "
                    f"but recovery names {found_shelf_code!r}", 409,
                    {"seal": parcel["seal"], "current_shelf": stay["shelf_code"],
                     "submitted_shelf": found_shelf_code})
        by = _code(body, ("by", "recovered_by", "operator", "officer"),
                   required=False)
        note = _code(body, ("note", "memo"), required=False)
        conn.execute(
            "UPDATE parcel_freezes SET status=?, recovered_at=?, recovered_by=?, "
            "recover_note=? WHERE id=?",
            (FREEZE_RECOVERED, at, by, note, freeze["id"]),
        )
        # The recovery itself counts as a valid sighting for every open round
        # of the shelf where the parcel was found.
        open_rounds = conn.execute(
            "SELECT * FROM stocktake_rounds WHERE shelf_id=? AND status=?",
            (stay["shelf_id"], ROUND_OPEN)).fetchall()
        sighting_ids = []
        recover_body = dict(body) if isinstance(body, dict) else {}
        for other in open_rounds:
            snapshot = {
                "seal": parcel["seal"], "known": True,
                "parcel_status": parcel["status"], "on_shelf": True,
                "shelf": stay["shelf_code"], "shelf_id": stay["shelf_id"],
                "stay_id": stay["id"], "from_freeze": freeze["code"],
            }
            cur = conn.execute(
                "INSERT INTO stocktake_scans(round_id, parcel_id, seal_text, "
                "scanned_at, scanned_by, note, source, valid, classification, "
                "shelf_code_at_scan, snapshot_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)",
                (other["id"], parcel["id"], parcel["seal"], at, by,
                 note or f"recovery of {freeze['code']}", SOURCE_RECOVER,
                 SCAN_ON_SHELF, stay["shelf_code"],
                 json.dumps(snapshot, sort_keys=True, ensure_ascii=False)),
            )
            sighting_ids.append(cur.lastrowid)
            _event(conn, at, "stocktake_scan",
                   {"round": other["code"], "seal": parcel["seal"],
                    "classification": SCAN_ON_SHELF, "valid": True,
                    "source": SOURCE_RECOVER, "scan_id": cur.lastrowid,
                    "freeze": freeze["code"]})
        _event(conn, at, "stocktake_freeze_recovered",
               {"freeze": freeze["code"], "seal": parcel["seal"],
                "shelf": stay["shelf_code"], "by": by,
                "sighting_scan_ids": sighting_ids})
        return 200, freeze_view(conn, conn.execute(
            "SELECT * FROM parcel_freezes WHERE id=?",
            (freeze["id"],)).fetchone())

    return write_op(conn, body, "stocktake.freeze.recover",
                    f"freeze-recover:{freeze_ref}", work)


# ---------------------------------------------------------------------------
# views
# ---------------------------------------------------------------------------

def shelf_view(conn, row) -> dict:
    count = conn.execute(
        "SELECT COUNT(*) AS n FROM shelf_stays WHERE shelf_id=? "
        "AND ended_at IS NULL", (row["id"],)).fetchone()["n"]
    return {
        "code": row["code"],
        "site": row["site_code"],
        "site_name": row["site_name"] if "site_name" in row.keys() else None,
        "note": row["note"],
        "created_at": row["created_at"],
        "parcels_on_shelf": count,
    }


def placement_view(conn, parcel_row, stay_row, moved: bool) -> dict:
    shelf = require_shelf(conn, stay_row["shelf_id"])
    return {
        "seal": parcel_row["seal"],
        "site": parcel_row["site_code"],
        "location_kind": LOC_SHELF,
        "shelf": shelf["code"],
        "stay_id": stay_row["id"],
        "started_at": stay_row["started_at"],
        "moved": moved,
    }


def scan_view(conn, row) -> dict:
    try:
        snapshot = json.loads(row["snapshot_json"])
    except (json.JSONDecodeError, TypeError):
        snapshot = {}
    return {
        "id": row["id"],
        "round_id": row["round_id"],
        "seal": row["seal_text"],
        "parcel_id": row["parcel_id"],
        "scanned_at": row["scanned_at"],
        "scanned_by": row["scanned_by"],
        "note": row["note"],
        "source": row["source"],
        "valid": bool(row["valid"]),
        "classification": row["classification"],
        "shelf_at_scan": row["shelf_code_at_scan"],
        "snapshot": snapshot,
    }


def round_item_view(conn, row) -> dict:
    parcel = conn.execute("SELECT seal FROM parcels WHERE id=?",
                          (row["parcel_id"],)).fetchone()
    stay = conn.execute(
        "SELECT st.*, sh.code AS shelf_code FROM shelf_stays st "
        "JOIN shelves sh ON sh.id=st.shelf_id WHERE st.id=?",
        (row["stay_id"],)).fetchone()
    return {
        "seal": parcel["seal"],
        "parcel_id": row["parcel_id"],
        "stay_id": row["stay_id"],
        "shelf": stay["shelf_code"],
        "classification": row["classification"],
        "present_at_open": bool(row["present_at_open"]),
        "verified_scan_id": row["verified_scan_id"],
    }


def round_view(conn, row) -> dict:
    shelf = require_shelf(conn, row["shelf_id"])
    scans = [scan_view(conn, r) for r in conn.execute(
        "SELECT * FROM stocktake_scans WHERE round_id=? ORDER BY id",
        (row["id"],)).fetchall()]
    items = [round_item_view(conn, r) for r in conn.execute(
        "SELECT * FROM stocktake_round_items WHERE round_id=? ORDER BY id",
        (row["id"],)).fetchall()]
    stored_result = None
    if row["result_json"]:
        try:
            stored_result = json.loads(row["result_json"])
        except (json.JSONDecodeError, TypeError):
            stored_result = None
    offbook = [s for s in scans if s["classification"] == SCAN_UNKNOWN]
    return {
        "id": row["id"],
        "code": row["code"],
        "shelf": shelf["code"],
        "site": shelf["site_code"],
        "status": row["status"],
        "opened_at": row["opened_at"],
        "opened_by": row["opened_by"],
        "closed_at": row["closed_at"],
        "closed_by": row["closed_by"],
        "counts": {
            "verified": row["verified_count"],
            "shortage_candidates": row["shortage_count"],
            "recount": row["recount_count"],
            "offbook_scans": row["offbook_scan_count"],
        },
        "scans": scans,
        "offbook_scans": offbook,
        "items": items,
        "result": stored_result,
    }


def freeze_view(conn, row) -> dict:
    parcel = conn.execute(
        "SELECT p.*, s.code AS site_code FROM parcels p "
        "JOIN stations s ON s.id=p.site_id WHERE p.id=?",
        (row["parcel_id"],)).fetchone()
    shelf = require_shelf(conn, row["shelf_id"])
    round_row = conn.execute("SELECT code FROM stocktake_rounds WHERE id=?",
                             (row["source_round_id"],)).fetchone()
    stay = _open_stay(conn, row["parcel_id"])
    return {
        "id": row["id"],
        "code": row["code"],
        "seal": parcel["seal"],
        "site": parcel["site_code"],
        "reason": row["reason"],
        "status": row["status"],
        "active": row["status"] == FREEZE_ACTIVE,
        "source_round": round_row["code"] if round_row else None,
        "source_item_id": row["source_item_id"],
        "recorded_shelf": shelf["code"],
        "current_shelf": stay["shelf_code"] if stay is not None else None,
        "created_at": row["created_at"],
        "created_by": row["created_by"],
        "note": row["note"],
        "recovered_at": row["recovered_at"],
        "recovered_by": row["recovered_by"],
        "recover_note": row["recover_note"],
    }


# ---------------------------------------------------------------------------
# parcel location enrichment (used by coldroom parcel views)
# ---------------------------------------------------------------------------

def parcel_stocktake_view(conn, parcel_id: int) -> dict:
    parcel = conn.execute("SELECT * FROM parcels WHERE id=?",
                          (parcel_id,)).fetchone()
    stay = _open_stay(conn, parcel_id) if parcel is not None else None
    if parcel is None:
        location_kind = None
    elif parcel["status"] == PARCEL_DELIVERED:
        location_kind = LOC_DELIVERED
    elif parcel["status"] == PARCEL_CONSUMED:
        location_kind = LOC_CONSUMED
    elif stay is not None:
        location_kind = LOC_SHELF
    else:
        location_kind = LOC_UNRACKED
    freezes = [freeze_view(conn, r) for r in conn.execute(
        "SELECT * FROM parcel_freezes WHERE parcel_id=? ORDER BY id",
        (parcel_id,)).fetchall()]
    active = [f for f in freezes if f["active"]]
    return {
        "location_kind": location_kind,
        "shelf": stay["shelf_code"] if stay is not None else None,
        "stay_id": stay["id"] if stay is not None else None,
        "on_shelf_since": stay["started_at"] if stay is not None else None,
        "loss_frozen": bool(active),
        "active_freeze_codes": [f["code"] for f in active],
        "freeze_reasons": sorted({f["reason"] for f in active}),
        "freezes": freezes,
    }


# ---------------------------------------------------------------------------
# queries
# ---------------------------------------------------------------------------

def list_shelves(conn, query: Optional[dict] = None):
    query = query or {}
    with read_snapshot(conn):
        rows = conn.execute(
            "SELECT sh.*, s.code AS site_code, s.name AS site_name, "
            "s.cold_room AS site_cold_room FROM shelves sh "
            "JOIN stations s ON s.id=sh.site_id ORDER BY sh.id").fetchall()
        items = []
        for row in rows:
            if query.get("site") and row["site_code"] != query["site"]:
                continue
            items.append(shelf_view(conn, row))
        return {"items": items}


def get_shelf(conn, code):
    with read_snapshot(conn):
        shelf = require_shelf(conn, code)
        view = shelf_view(conn, shelf)
        stays = conn.execute(
            "SELECT st.*, p.seal AS parcel_seal FROM shelf_stays st "
            "JOIN parcels p ON p.id=st.parcel_id "
            "WHERE st.shelf_id=? AND st.ended_at IS NULL ORDER BY st.id",
            (shelf["id"],)).fetchall()
        view["parcels"] = [
            {"seal": s["parcel_seal"], "stay_id": s["id"],
             "on_shelf_since": s["started_at"]} for s in stays]
        view["rounds"] = [r["code"] for r in conn.execute(
            "SELECT code FROM stocktake_rounds WHERE shelf_id=? ORDER BY id",
            (shelf["id"],)).fetchall()]
        return view


def list_rounds(conn, query: Optional[dict] = None):
    query = query or {}
    with read_snapshot(conn):
        sql = "SELECT * FROM stocktake_rounds WHERE 1=1"
        args = []
        if query.get("shelf"):
            shelf = require_shelf(conn, query["shelf"])
            sql += " AND shelf_id=?"
            args.append(shelf["id"])
        if query.get("status"):
            sql += " AND status=?"
            args.append(query["status"])
        sql += " ORDER BY id"
        rows = conn.execute(sql, args).fetchall()
        return {"items": [round_view(conn, row) for row in rows]}


def get_round(conn, ref):
    with read_snapshot(conn):
        return round_view(conn, require_round(conn, ref))


def list_scans(conn, query: Optional[dict] = None):
    query = query or {}
    with read_snapshot(conn):
        sql = "SELECT sc.* FROM stocktake_scans sc"
        where = []
        args = []
        if query.get("round"):
            round_row = require_round(conn, query["round"])
            where.append("sc.round_id=?")
            args.append(round_row["id"])
        if query.get("seal"):
            where.append("sc.seal_text=?")
            args.append(query["seal"])
        if query.get("classification"):
            where.append("sc.classification=?")
            args.append(query["classification"])
        if query.get("valid") in ("1", "true", "yes"):
            where.append("sc.valid=1")
        sql = (sql + (" WHERE " + " AND ".join(where) if where else "")
               + " ORDER BY sc.id DESC LIMIT 500")
        rows = conn.execute(sql, args).fetchall()
        return {"items": [scan_view(conn, row) for row in reversed(rows)]}


def list_freezes(conn, query: Optional[dict] = None):
    query = query or {}
    with read_snapshot(conn):
        sql = "SELECT * FROM parcel_freezes WHERE 1=1"
        args = []
        if query.get("status"):
            sql += " AND status=?"
            args.append(query["status"])
        if query.get("reason"):
            sql += " AND reason=?"
            args.append(query["reason"])
        if query.get("seal"):
            parcel = require_seal(conn, query["seal"])
            sql += " AND parcel_id=?"
            args.append(parcel["id"])
        sql += " ORDER BY id"
        rows = conn.execute(sql, args).fetchall()
        return {"items": [freeze_view(conn, row) for row in rows]}


def get_freeze(conn, ref):
    with read_snapshot(conn):
        return freeze_view(conn, require_freeze(conn, ref))


def stocktake_events(conn, query: Optional[dict] = None):
    query = query or {}
    with read_snapshot(conn):
        try:
            limit = int(query.get("limit", "200") or "200")
        except (TypeError, ValueError):
            limit = 200
        limit = max(1, min(limit, 1000))
        rows = conn.execute(
            "SELECT * FROM events WHERE kind LIKE 'stocktake_%' "
            "ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        items = []
        for row in reversed(rows):
            try:
                detail = json.loads(row["detail_json"])
            except (json.JSONDecodeError, TypeError):
                detail = row["detail_json"]
            items.append({"id": row["id"], "at": row["at"], "kind": row["kind"],
                          "detail": detail})
        return {"items": items}
