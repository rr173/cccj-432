"""Cold-room repacking, batch recalls, deliveries and notice todos.

Business model (see README "冷房分装与召回"):

* Inbound registration records a supply batch, one independent seal and a
  positive integer weight for a parcel at a registered station.
* A repack slip consumes, at one site and in one transaction, a group of
  in-stock, non-quarantined input parcels in full and creates new sealed
  output parcels.  The submitted matrix says how much weight every output
  takes from every input; every input row sum and every output column sum
  must equal the corresponding parcel weight.
* Any positive weight inherited from a parcel carries *all* of that parcel's
  source batches, so an output's batch set is the union of its inputs' sets
  (recomputed live from the current slip revision, which is why correcting a
  slip re-judges every descendant parcel).
* A named recall targets one supply batch and is active until lifted.  An
  in-stock parcel hitting any active recall is sealed: repack and delivery
  entries reject it.  One parcel may hit several recalls at once.
* A delivery hands over one whole parcel, records a customer and a unique
  receipt, after which the parcel can neither be delivered nor repacked.
* For every (recall, delivery receipt) pair the desired customer notice is
  derived from the current hit state and the latest *confirmed* notice kind
  (``recall`` / ``correction``).  Materialised todo rows carry stable ids:
  unneeded open todos are invalidated and a recurrence gets a new id;
  confirming an id freezes the original reply and replays it forever.

All writes are single SQLite immediate transactions (serialised), optionally
idempotent through the shared ``operations`` table when the caller supplies
``op_id``.  Every state-changing operation also reconciles todos inside the
same transaction, so a query always observes the result of one complete
operation order.
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from typing import Optional

from . import db as dbm
# Stocktake hooks (shelf stays, shortage freezes) are resolved at call time:
# stocktake imports this module too, so a top-level attribute lookup breaks the
# import cycle while keeping the modules' public names available everywhere.
from . import stocktake as _stocktake
from .errors import ApiError
from .service import _body, _text
from .transfer import _abort, _begin, _finish

TODO_RECALL = "recall"
TODO_CORRECTION = "correction"
TODO_OPEN = "open"
TODO_CONFIRMED = "confirmed"
TODO_INVALIDATED = "invalidated"

PARCEL_IN_STOCK = "in_stock"
PARCEL_CONSUMED = "consumed"
PARCEL_DELIVERED = "delivered"

RECALL_ACTIVE = "active"
RECALL_LIFTED = "lifted"


# ---------------------------------------------------------------------------
# small input helpers (with a few field-name aliases for HTTP clients)
# ---------------------------------------------------------------------------

def _pick(body: dict, keys, default=None):
    for key in keys:
        if key in body and body[key] is not None:
            return body[key]
    return default


def _code(body: dict, keys, *, field: Optional[str] = None, required: bool = True,
          default=None):
    value = _pick(body, keys, default)
    if value is None:
        if required:
            name = field or keys[0]
            raise ApiError("missing_field", f"missing field {name!r}", 400,
                           {"field": name})
        return None
    if not isinstance(value, str) or not value.strip():
        name = field or keys[0]
        raise ApiError("invalid_field",
                       f"field {name!r} must be a non-empty string", 400,
                       {"field": name})
    return value.strip()


def _positive_int(value, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        if isinstance(value, float) and value.is_integer():
            value = int(value)
        else:
            raise ApiError("invalid_field",
                           f"field {field!r} must be a positive integer", 400,
                           {"field": field})
    if value < 1:
        raise ApiError("invalid_field",
                       f"field {field!r} must be a positive integer (>= 1)",
                       400, {"field": field})
    return value


def _required_positive(body: dict, keys, field: str) -> int:
    value = _pick(body, keys)
    if value is None:
        raise ApiError("missing_field", f"missing field {field!r}", 400,
                       {"field": field})
    return _positive_int(value, field)


def _string_list(value, field: str) -> list[str]:
    if not isinstance(value, list) or not value:
        raise ApiError("invalid_field",
                       f"field {field!r} must be a non-empty list", 400,
                       {"field": field})
    out = []
    for item in value:
        if isinstance(item, dict):
            item = _pick(item, ("seal", "seal_code", "code", "parcel"))
        if not isinstance(item, str) or not item.strip():
            raise ApiError("invalid_field",
                           f"every entry of {field!r} must be a seal string", 400,
                           {"field": field})
        out.append(item.strip())
    return out


@contextmanager
def read_snapshot(conn):
    """Consistent read snapshot for a multi-statement GET (no nested tx)."""
    own = not conn.in_transaction
    if own:
        conn.execute("BEGIN")
    try:
        yield
    finally:
        if own:
            conn.execute("COMMIT")


def write_op(conn, body: dict, kind: str, scope: str, work):
    """Run a write as one serialised transaction.

    ``work(conn, at) -> (status, payload)`` receives the allocated logical
    clock tick.  An optional ``op_id`` gives restart-safe idempotent replay
    via the shared ``operations`` table; without it the write is still atomic
    and guarded by natural uniqueness constraints.
    """
    body = _body(body)
    op_id = body.get("op_id")
    if op_id is not None:
        if not isinstance(op_id, str) or not op_id.strip() or len(op_id) > 200:
            raise ApiError("invalid_field",
                           "op_id must be a non-empty string of at most 200 chars",
                           400, {"field": "op_id"})
        op_id = op_id.strip()
        saved = {}
        reply = _begin(conn, saved, op_id, kind, scope, body)
        if reply is not None:
            return reply
        try:
            at = dbm.next_clock(conn)
            status, payload = work(conn, at)
            _finish(conn, saved, op_id, kind, scope, body, status, payload, at)
            return status, payload
        except Exception as exc:  # noqa: BLE001 - rollback and re-raise
            _abort(conn, saved, exc)
    with dbm.transaction(conn):
        at = dbm.next_clock(conn)
        status, payload = work(conn, at)
    return status, payload


def _event(conn, at: int, kind: str, detail: dict) -> None:
    conn.execute(
        "INSERT INTO events(at, kind, consignment_id, detail_json) "
        "VALUES (?, ?, NULL, ?)",
        (at, kind, json.dumps(detail, sort_keys=True, ensure_ascii=False)),
    )


def _canonical_json(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False)


# ---------------------------------------------------------------------------
# lookup helpers and live source lineage
# ---------------------------------------------------------------------------

def require_station_code(conn, code):
    return dbm.require_station(conn, code)


def require_seal(conn, seal: str):
    row = conn.execute(
        "SELECT p.*, s.code AS site_code, s.name AS site_name, "
        "s.cold_room AS site_cold_room "
        "FROM parcels p JOIN stations s ON s.id = p.site_id "
        "WHERE p.seal=?", (seal,),
    ).fetchone()
    if row is None:
        raise ApiError("not_found", f"parcel seal {seal!r} not found", 404,
                       {"seal": seal})
    return row


def require_slip(conn, code_or_id):
    if isinstance(code_or_id, int) or (isinstance(code_or_id, str)
                                       and code_or_id.isdigit()):
        row = conn.execute("SELECT * FROM repack_slips WHERE id=?",
                           (int(code_or_id),)).fetchone()
    else:
        row = conn.execute("SELECT * FROM repack_slips WHERE code=?",
                           (code_or_id,)).fetchone()
    if row is None:
        raise ApiError("not_found",
                       f"repack slip {code_or_id!r} not found", 404,
                       {"slip": str(code_or_id)})
    return row


def require_recall(conn, code_or_id):
    if isinstance(code_or_id, int) or (isinstance(code_or_id, str)
                                       and code_or_id.isdigit()):
        row = conn.execute(
            "SELECT r.*, b.code AS batch_code FROM recalls r "
            "JOIN supply_batches b ON b.id=r.batch_id WHERE r.id=?",
            (int(code_or_id),)).fetchone()
    else:
        row = conn.execute(
            "SELECT r.*, b.code AS batch_code FROM recalls r "
            "JOIN supply_batches b ON b.id=r.batch_id WHERE r.code=?",
            (code_or_id,)).fetchone()
    if row is None:
        raise ApiError("not_found", f"recall {code_or_id!r} not found", 404,
                       {"recall": str(code_or_id)})
    return row


def require_delivery(conn, receipt):
    row = conn.execute(
        "SELECT d.*, p.seal AS parcel_seal, p.weight AS parcel_weight, "
        "p.status AS parcel_status, p.id AS parcel_id, "
        "s.code AS site_code FROM deliveries d "
        "JOIN parcels p ON p.id=d.parcel_id "
        "JOIN stations s ON s.id=d.site_id WHERE d.receipt=?",
        (receipt,),
    ).fetchone()
    if row is None:
        raise ApiError("not_found",
                       f"delivery receipt {receipt!r} not found", 404,
                       {"receipt": receipt})
    return row


def require_todo(conn, ref):
    if isinstance(ref, int) or (isinstance(ref, str) and ref.isdigit()):
        row = conn.execute("SELECT * FROM notification_todos WHERE id=?",
                           (int(ref),)).fetchone()
    else:
        row = conn.execute("SELECT * FROM notification_todos WHERE code=?",
                           (ref,)).fetchone()
    if row is None:
        raise ApiError("not_found", f"notification todo {ref!r} not found",
                       404, {"todo": str(ref)})
    return row


def ensure_batch(conn, code: str, at: int, supplier: Optional[str] = None):
    row = conn.execute("SELECT * FROM supply_batches WHERE code=?",
                       (code,)).fetchone()
    if row is None:
        cur = conn.execute(
            "INSERT INTO supply_batches(code, supplier, created_at) VALUES (?,?,?)",
            (code, supplier, at),
        )
        row = conn.execute("SELECT * FROM supply_batches WHERE id=?",
                           (cur.lastrowid,)).fetchone()
    return row


def active_recall_rows(conn):
    return conn.execute(
        "SELECT r.*, b.code AS batch_code FROM recalls r "
        "JOIN supply_batches b ON b.id=r.batch_id "
        "WHERE r.status='active' ORDER BY r.id",
    ).fetchall()


def all_recall_rows(conn):
    return conn.execute(
        "SELECT r.*, b.code AS batch_code FROM recalls r "
        "JOIN supply_batches b ON b.id=r.batch_id ORDER BY r.id",
    ).fetchall()


def source_batches(conn, parcel_id: int, memo: Optional[dict] = None) -> frozenset:
    """Current set of supply-batch codes carried by a parcel.

    Recurses through the *current* revision of every slip in the ancestry.
    Because every positive edge carries the input parcel's whole batch set,
    weights never matter for membership -- only connectivity does.
    """
    if memo is None:
        memo = {}
    cached = memo.get(parcel_id)
    if cached is not None:
        return cached
    parcel = conn.execute("SELECT * FROM parcels WHERE id=?",
                          (parcel_id,)).fetchone()
    if parcel is None:
        result = frozenset()
    elif parcel["kind"] == "received":
        if parcel["origin_batch_id"] is None:
            result = frozenset()
        else:
            batch = conn.execute("SELECT code FROM supply_batches WHERE id=?",
                                 (parcel["origin_batch_id"],)).fetchone()
            result = frozenset({batch["code"]}) if batch else frozenset()
    else:
        slip = conn.execute(
            "SELECT s.id, s.current_revision FROM repack_slips s "
            "JOIN repack_allocations a ON a.slip_id=s.id "
            "AND a.revision=s.current_revision "
            "WHERE a.output_parcel_id=? LIMIT 1",
            (parcel_id,),
        ).fetchone()
        if slip is None:
            result = frozenset()
        else:
            codes: set[str] = set()
            edges = conn.execute(
                "SELECT input_parcel_id FROM repack_allocations "
                "WHERE slip_id=? AND revision=? AND output_parcel_id=?",
                (slip["id"], slip["current_revision"], parcel_id),
            ).fetchall()
            for edge in edges:
                codes |= source_batches(conn, edge["input_parcel_id"], memo)
            result = frozenset(codes)
    memo[parcel_id] = result
    return result


def matched_active_recalls(conn, parcel_id: int, memo=None, recalls=None):
    if recalls is None:
        recalls = active_recall_rows(conn)
    batches = source_batches(conn, parcel_id, memo)
    return [r for r in recalls if r["batch_code"] in batches]


def chain_edges(conn, parcel_id: int, memo=None):
    """Flat, ordered provenance edges from a parcel down to received leaves."""
    edges = []
    seen = set()

    def walk(pid: int):
        parcel = conn.execute("SELECT * FROM parcels WHERE id=?",
                              (pid,)).fetchone()
        if parcel is None or parcel["kind"] == "received":
            return
        slip = conn.execute(
            "SELECT s.id, s.code, s.current_revision FROM repack_slips s "
            "JOIN repack_allocations a ON a.slip_id=s.id "
            "AND a.revision=s.current_revision "
            "WHERE a.output_parcel_id=? LIMIT 1",
            (pid,),
        ).fetchone()
        if slip is None:
            return
        rows = conn.execute(
            "SELECT a.*, i.seal AS input_seal, o.seal AS output_seal "
            "FROM repack_allocations a JOIN parcels i ON i.id=a.input_parcel_id "
            "JOIN parcels o ON o.id=a.output_parcel_id "
            "WHERE a.slip_id=? AND a.revision=? AND a.output_parcel_id=? "
            "ORDER BY i.seal",
            (slip["id"], slip["current_revision"], pid),
        ).fetchall()
        for row in rows:
            key = (slip["id"], slip["current_revision"], row["input_parcel_id"],
                   row["output_parcel_id"])
            if key not in seen:
                seen.add(key)
                edges.append({
                    "slip": slip["code"],
                    "revision": slip["current_revision"],
                    "from_seal": row["input_seal"],
                    "to_seal": row["output_seal"],
                    "weight": row["weight"],
                })
            walk(row["input_parcel_id"])

    walk(parcel_id)
    return edges


# ---------------------------------------------------------------------------
# notification reconciliation (the heart of the todo state machine)
# ---------------------------------------------------------------------------

def _latest_confirmation_kind(conn, recall_id: int, delivery_id: int):
    row = conn.execute(
        "SELECT kind FROM notification_confirmations "
        "WHERE recall_id=? AND delivery_id=? ORDER BY id DESC LIMIT 1",
        (recall_id, delivery_id),
    ).fetchone()
    return row["kind"] if row else None


def pair_state(conn, recall_row, delivery_row, memo=None):
    """Return (hit_now, last_confirmed_kind, desired_todo_kind)."""
    batches = source_batches(conn, delivery_row["parcel_id"], memo)
    hit = (recall_row["status"] == RECALL_ACTIVE
           and recall_row["batch_code"] in batches)
    last_kind = _latest_confirmation_kind(
        conn, recall_row["id"], delivery_row["id"])
    if hit:
        desired = None if last_kind == TODO_RECALL else TODO_RECALL
    else:
        desired = TODO_CORRECTION if last_kind == TODO_RECALL else None
    return hit, last_kind, desired


def reconcile_todos(conn, at: int) -> dict:
    """Materialise the required todo for every (recall, receipt) pair.

    Runs inside the triggering write transaction.  Open todos that are no
    longer the desired need are invalidated; a missing desired todo is created
    with a fresh id.  Returns the id lists of what changed.
    """
    recalls = all_recall_rows(conn)
    deliveries = conn.execute(
        "SELECT d.*, p.id AS parcel_id FROM deliveries d "
        "JOIN parcels p ON p.id=d.parcel_id ORDER BY d.id",
    ).fetchall()
    created: list[int] = []
    invalidated: list[int] = []
    memo: dict = {}
    for recall in recalls:
        for delivery in deliveries:
            _, _, desired = pair_state(conn, recall, delivery, memo)
            opens = conn.execute(
                "SELECT * FROM notification_todos "
                "WHERE recall_id=? AND delivery_id=? AND status=? ORDER BY id",
                (recall["id"], delivery["id"], TODO_OPEN),
            ).fetchall()
            matching = None
            for todo in opens:
                if todo["kind"] == desired:
                    matching = todo
                else:
                    conn.execute(
                        "UPDATE notification_todos SET status=?, "
                        "invalidated_at=?, invalidate_reason=? WHERE id=?",
                        (TODO_INVALIDATED, at, "no_longer_needed", todo["id"]),
                    )
                    invalidated.append(todo["id"])
            if desired is not None and matching is None:
                cur = conn.execute(
                    "INSERT INTO notification_todos(code, recall_id, "
                    "delivery_id, kind, status, created_at) "
                    "VALUES ('', ?, ?, ?, ?, ?)",
                    (recall["id"], delivery["id"], desired, TODO_OPEN, at),
                )
                todo_id = cur.lastrowid
                conn.execute("UPDATE notification_todos SET code=? WHERE id=?",
                            (f"TODO-{todo_id:06d}", todo_id))
                created.append(todo_id)
    return {"created": created, "invalidated": invalidated}


# ---------------------------------------------------------------------------
# views
# ---------------------------------------------------------------------------

def batch_view(conn, row) -> dict:
    active = [r["code"] for r in conn.execute(
        "SELECT r.code FROM recalls r JOIN supply_batches b ON b.id=r.batch_id "
        "WHERE r.batch_id=? AND r.status='active' ORDER BY r.id", (row["id"],)
    ).fetchall()]
    inbound = conn.execute(
        "SELECT COUNT(*) AS n FROM parcels WHERE origin_batch_id=?",
        (row["id"],)).fetchone()["n"]
    return {
        "code": row["code"], "supplier": row["supplier"],
        "created_at": row["created_at"],
        "inbound_parcels": inbound, "active_recalls": active,
    }


def parcel_view(conn, row, memo=None, recalls=None, with_chain: bool = False) -> dict:
    if memo is None:
        memo = {}
    if recalls is None:
        recalls = active_recall_rows(conn)
    batches = sorted(source_batches(conn, row["id"], memo))
    matched = [r["code"] for r in recalls if r["batch_code"] in batches]
    view = {
        "seal": row["seal"],
        "site": row["site_code"],
        "site_name": row["site_name"] if "site_name" in row.keys() else None,
        "kind": row["kind"],
        "weight": row["weight"],
        "status": row["status"],
        "source_batches": batches,
        "matched_recalls": matched,
        # ``sealed`` means "currently hit by at least one active recall".
        # The repack/delivery entries additionally enforce it for in-stock rows.
        "sealed": bool(matched),
        "created_at": row["created_at"],
        "consumed_at": row["consumed_at"],
        "delivered_at": row["delivered_at"],
    }
    if with_chain:
        view["chain_edges"] = chain_edges(conn, row["id"], memo)
    # Shelf location and stocktake-loss freeze state (independent of recall
    # sealing; resolved via the module-level alias to avoid an import cycle).
    view.update(_stocktake.parcel_stocktake_view(conn, row["id"]))
    return view


def _allocation_rows(conn, slip_id: int, revision: int):
    return conn.execute(
        "SELECT a.*, i.seal AS input_seal, o.seal AS output_seal, "
        "iw.weight AS input_weight, ow.weight AS output_weight "
        "FROM repack_allocations a "
        "JOIN parcels i ON i.id=a.input_parcel_id "
        "JOIN parcels o ON o.id=a.output_parcel_id "
        "JOIN parcels iw ON iw.id=a.input_parcel_id "
        "JOIN parcels ow ON ow.id=a.output_parcel_id "
        "WHERE a.slip_id=? AND a.revision=? ORDER BY o.seal, i.seal",
        (slip_id, revision),
    ).fetchall()


def slip_view(conn, code_or_id) -> dict:
    slip = require_slip(conn, code_or_id)
    site = dbm.require_station(conn, slip["site_id"])
    revisions = []
    for rev_row in conn.execute(
        "SELECT * FROM repack_revisions WHERE slip_id=? ORDER BY revision",
        (slip["id"],),
    ).fetchall():
        edges = _allocation_rows(conn, slip["id"], rev_row["revision"])
        matrix: dict[str, list[dict]] = {}
        for edge in edges:
            matrix.setdefault(edge["output_seal"], []).append(
                {"input": edge["input_seal"], "weight": edge["weight"]})
        revisions.append({
            "revision": rev_row["revision"],
            "op_id": rev_row["op_id"], "note": rev_row["note"],
            "created_at": rev_row["created_at"],
            "outputs": [{"seal": out, "allocations": lines}
                        for out, lines in sorted(matrix.items())],
        })
    current_edges = _allocation_rows(conn, slip["id"], slip["current_revision"])
    outputs: dict[str, dict] = {}
    input_totals: dict[str, int] = {}
    output_totals: dict[str, int] = {}
    input_seals = []
    for edge in current_edges:
        out = outputs.setdefault(edge["output_seal"],
                                  {"seal": edge["output_seal"], "allocations": []})
        out["allocations"].append({"input": edge["input_seal"],
                                   "weight": edge["weight"]})
        output_totals[edge["output_seal"]] = output_totals.get(
            edge["output_seal"], 0) + edge["weight"]
        input_totals[edge["input_seal"]] = input_totals.get(
            edge["input_seal"], 0) + edge["weight"]
        if edge["input_seal"] not in input_seals:
            input_seals.append(edge["input_seal"])
    for out in outputs.values():
        out["weight"] = output_totals[out["seal"]]
        out["allocations"] = sorted(out["allocations"], key=lambda x: x["input"])
    # Fixed parcel weights are the reconciliation margins.
    input_weights = {r["seal"]: r["weight"] for r in conn.execute(
        "SELECT p.seal, p.weight FROM parcels p JOIN repack_allocations a "
        "ON a.input_parcel_id=p.id WHERE a.slip_id=? AND a.revision=1 "
        "GROUP BY p.id ORDER BY p.seal", (slip["id"],)).fetchall()}
    output_weights = {r["seal"]: r["weight"] for r in conn.execute(
        "SELECT p.seal, p.weight FROM parcels p JOIN repack_allocations a "
        "ON a.output_parcel_id=p.id WHERE a.slip_id=? AND a.revision=1 "
        "GROUP BY p.id ORDER BY p.seal", (slip["id"],)).fetchall()}
    return {
        "code": slip["code"],
        "site": site["code"],
        "revision": slip["current_revision"],
        "created_at": slip["created_at"],
        "updated_at": slip["updated_at"],
        "inputs": [{"seal": seal, "weight": input_weights.get(seal),
                    "allocated_total": input_totals.get(seal, 0)}
                   for seal in sorted(input_weights)],
        "outputs": [outputs[seal] if seal in outputs
                    else {"seal": seal, "weight": output_weights[seal],
                          "allocations": []}
                    for seal in sorted(output_weights)],
        "output_weights": output_weights,
        "revisions": revisions,
    }


def confirmation_view(conn, conf_row) -> dict:
    todo = conn.execute("SELECT code FROM notification_todos WHERE id=?",
                        (conf_row["todo_id"],)).fetchone()
    recall = conn.execute("SELECT code FROM recalls WHERE id=?",
                          (conf_row["recall_id"],)).fetchone()
    delivery = conn.execute(
        "SELECT d.receipt, d.customer FROM deliveries d WHERE d.id=?",
        (conf_row["delivery_id"],)).fetchone()
    return {
        "id": conf_row["id"],
        "todo_id": conf_row["todo_id"],
        "todo_code": todo["code"] if todo else None,
        "recall": recall["code"] if recall else None,
        "receipt": delivery["receipt"] if delivery else None,
        "customer": delivery["customer"] if delivery else None,
        "kind": conf_row["kind"],
        "confirmed_by": conf_row["confirmed_by"],
        "note": conf_row["note"],
        "confirmed_at": conf_row["confirmed_at"],
    }


def todo_view(conn, todo_row) -> dict:
    recall = conn.execute(
        "SELECT r.*, b.code AS batch_code FROM recalls r "
        "JOIN supply_batches b ON b.id=r.batch_id WHERE r.id=?",
        (todo_row["recall_id"],)).fetchone()
    delivery = require_delivery(conn, _receipt_of(conn, todo_row["delivery_id"]))
    hit, last_kind, desired = pair_state(
        conn, recall, delivery, memo={})
    confirmation = None
    if todo_row["confirmation_id"]:
        conf = conn.execute("SELECT * FROM notification_confirmations WHERE id=?",
                            (todo_row["confirmation_id"],)).fetchone()
        if conf is not None:
            confirmation = confirmation_view(conn, conf)
    return {
        "id": todo_row["id"],
        "code": todo_row["code"],
        "kind": todo_row["kind"],
        "status": todo_row["status"],
        "desired_kind": desired,
        "current_hit": hit,
        "last_notice_kind": last_kind,
        "recall": {"code": recall["code"], "batch": recall["batch_code"],
                   "active": recall["status"] == RECALL_ACTIVE,
                   "status": recall["status"]},
        "delivery": {"receipt": delivery["receipt"],
                     "customer": delivery["customer"],
                     "seal": delivery["parcel_seal"],
                     "site": delivery["site_code"]},
        "created_at": todo_row["created_at"],
        "confirmed_at": todo_row["confirmed_at"],
        "confirmed_by": todo_row["confirmed_by"],
        "invalidated_at": todo_row["invalidated_at"],
        "invalidate_reason": todo_row["invalidate_reason"],
        "confirmation": confirmation,
    }


def _receipt_of(conn, delivery_id: int) -> str:
    row = conn.execute("SELECT receipt FROM deliveries WHERE id=?",
                       (delivery_id,)).fetchone()
    return row["receipt"]


def delivery_view(conn, delivery_row) -> dict:
    memo: dict = {}
    batches = sorted(source_batches(conn, delivery_row["parcel_id"], memo))
    recalls = all_recall_rows(conn)
    recall_states = []
    for recall in recalls:
        hit, last_kind, desired = pair_state(
            conn, recall, delivery_row, memo)
        todo = conn.execute(
            "SELECT * FROM notification_todos WHERE recall_id=? AND delivery_id=? "
            "ORDER BY id DESC LIMIT 1",
            (recall["id"], delivery_row["id"])).fetchone()
        open_todo = conn.execute(
            "SELECT * FROM notification_todos WHERE recall_id=? AND delivery_id=? "
            "AND status='open' ORDER BY id DESC LIMIT 1",
            (recall["id"], delivery_row["id"])).fetchone()
        recall_states.append({
            "recall": recall["code"],
            "batch": recall["batch_code"],
            "status": recall["status"],
            "current_hit": hit,
            "last_notice_kind": last_kind,
            "desired_todo": desired,
            "open_todo": ({"id": open_todo["id"], "code": open_todo["code"],
                           "kind": open_todo["kind"]}
                          if open_todo is not None else None),
            "latest_todo": ({"id": todo["id"], "code": todo["code"],
                             "kind": todo["kind"], "status": todo["status"]}
                            if todo is not None else None),
        })
    return {
        "receipt": delivery_row["receipt"],
        "customer": delivery_row["customer"],
        "site": delivery_row["site_code"],
        "seal": delivery_row["parcel_seal"],
        "weight": delivery_row["parcel_weight"],
        "delivered_at": delivery_row["created_at"],
        "source_batches": batches,
        "matched_active_recalls": [r["code"] for r in recalls
                                   if r["status"] == RECALL_ACTIVE
                                   and r["batch_code"] in batches],
        "recalls": recall_states,
    }


def recall_view(conn, code_or_id) -> dict:
    recall = require_recall(conn, code_or_id)
    memo: dict = {}
    in_stock = []
    for parcel in conn.execute(
        "SELECT p.*, s.code AS site_code, s.name AS site_name, "
        "s.cold_room AS site_cold_room FROM parcels p "
        "JOIN stations s ON s.id=p.site_id "
        "WHERE p.status=? ORDER BY p.seal", (PARCEL_IN_STOCK,),
    ).fetchall():
        batches = source_batches(conn, parcel["id"], memo)
        if recall["batch_code"] in batches:
            view = parcel_view(conn, parcel, memo=memo)
            view["chain_edges"] = chain_edges(conn, parcel["id"], memo)
            in_stock.append(view)
    delivered = []
    for delivery in conn.execute(
        "SELECT d.*, p.id AS parcel_id, p.seal AS parcel_seal, "
        "p.weight AS parcel_weight, p.status AS parcel_status, "
        "s.code AS site_code FROM deliveries d "
        "JOIN parcels p ON p.id=d.parcel_id "
        "JOIN stations s ON s.id=d.site_id ORDER BY d.id",
    ).fetchall():
        batches = source_batches(conn, delivery["parcel_id"], memo)
        if recall["batch_code"] in batches:
            view = delivery_view(conn, delivery)
            view["chain_edges"] = chain_edges(conn, delivery["parcel_id"], memo)
            delivered.append(view)
    open_todos = [todo_view(conn, t) for t in conn.execute(
        "SELECT * FROM notification_todos WHERE recall_id=? AND status=? "
        "ORDER BY id", (recall["id"], TODO_OPEN)).fetchall()]
    return {
        "code": recall["code"],
        "batch": recall["batch_code"],
        "reason": recall["reason"],
        "issued_by": recall["issued_by"] if "issued_by" in recall.keys() else None,
        "status": recall["status"],
        "active": recall["status"] == RECALL_ACTIVE,
        "created_at": recall["created_at"],
        "lifted_at": recall["lifted_at"],
        "lift_note": recall["lift_note"],
        "lifted_by": recall["lifted_by"] if "lifted_by" in recall.keys() else None,
        "in_stock_seals": in_stock,
        "delivered_receipts": delivered,
        "open_todos": open_todos,
    }


# ---------------------------------------------------------------------------
# matrix parsing and validation
# ---------------------------------------------------------------------------

def _parse_matrix(body: dict):
    """Normalise a repack submission into (input_seals, outputs).

    outputs: [{"seal": str, "lines": [(input_seal, weight), ...]}]
    Accepts the nested canonical shape and a flat ``lines``/``allocations``
    matrix with explicit ``output``/``to`` fields.
    """
    raw_outputs = body.get("outputs")
    flat = body.get("lines", body.get("allocations"))
    outputs = []
    if isinstance(raw_outputs, list) and raw_outputs:
        for item in raw_outputs:
            item = _body(item)
            out_seal = _code(item, ("seal", "seal_code", "code", "parcel"),
                             field="output.seal")
            raw_lines = item.get("allocations", item.get("lines",
                                  item.get("parts", item.get("weights"))))
            if raw_lines is None:
                raw_lines = []
            if not isinstance(raw_lines, list):
                raise ApiError("invalid_field",
                               "output allocations must be a list", 400,
                               {"field": "outputs[].allocations"})
            lines = []
            seen_pairs = set()
            for line in raw_lines:
                line = _body(line)
                in_seal = _code(line, ("input", "input_seal", "from",
                                       "from_seal", "source"),
                                field="allocation.input")
                weight = _required_positive(
                    line, ("weight", "amount", "qty"), "allocation.weight")
                if in_seal in seen_pairs:
                    raise ApiError("duplicate_allocation",
                                   f"duplicate allocation {out_seal} <- {in_seal}",
                                   400, {"output": out_seal, "input": in_seal})
                seen_pairs.add(in_seal)
                lines.append((in_seal, weight))
            outputs.append({"seal": out_seal, "lines": lines,
                            "weight": _pick(item, ("weight",))})
    elif isinstance(flat, list) and flat:
        grouped: dict[str, list[tuple[str, int]]] = {}
        order = []
        for line in flat:
            line = _body(line)
            out_seal = _code(line, ("output", "output_seal", "to", "to_seal",
                                    "seal"), field="line.output")
            in_seal = _code(line, ("input", "input_seal", "from", "from_seal",
                                   "source"), field="line.input")
            weight = _required_positive(line, ("weight", "amount", "qty"),
                                        "line.weight")
            grouped.setdefault(out_seal, []).append((in_seal, weight))
            if out_seal not in order:
                order.append(out_seal)
        outputs = [{"seal": out, "lines": grouped[out], "weight": None}
                   for out in order]
    else:
        raise ApiError("invalid_body",
                       "provide outputs:[{seal, allocations:[{input, weight}]}] "
                       "or a flat lines matrix", 400)

    input_seals = _string_list(
        _pick(body, ("inputs", "input_seals", "input_seals_list")), "inputs")
    if len(set(input_seals)) != len(input_seals):
        raise ApiError("duplicate_input", "input seals must be distinct", 400)

    out_seals = [o["seal"] for o in outputs]
    if len(set(out_seals)) != len(out_seals):
        raise ApiError("duplicate_output", "output seals must be distinct", 400)

    for out in outputs:
        if not out["lines"]:
            raise ApiError("empty_output",
                           f"output parcel {out['seal']!r} needs at least one "
                           "positive allocation", 400, {"output": out["seal"]})
        for in_seal, _ in out["lines"]:
            if in_seal not in set(input_seals):
                raise ApiError("unknown_input",
                               f"allocation of output {out['seal']!r} references "
                               f"input {in_seal!r} outside the submitted inputs",
                               400, {"output": out["seal"], "input": in_seal})
    return input_seals, outputs


def _resolve_site(conn, body: dict, input_rows):
    site_code = _pick(body, ("site", "site_code", "station", "station_code"))
    site_ids = {row["site_id"] for row in input_rows}
    if site_code is not None:
        station = require_station_code(conn, site_code)
        if len(site_ids) > 1 or station["id"] not in site_ids:
            raise ApiError("mixed_sites",
                           "every repack input must be at the submitted site",
                           409, {"site": station["code"],
                                 "input_sites": sorted({
                                     conn.execute(
                                         "SELECT code FROM stations WHERE id=?",
                                         (sid,)).fetchone()["code"]
                                     for sid in site_ids})})
        return station
    if len(site_ids) != 1:
        raise ApiError("mixed_sites",
                       "all repack inputs must be at the same site; pass site "
                       "explicitly", 400)
    return dbm.require_station(conn, next(iter(site_ids)))


def _validate_matrix(conn, input_seals, outputs, *, preserve: Optional[dict] = None):
    """Load input parcels, enforce status/quarantine and weight margins.

    ``preserve`` is None for a new slip; for a correction it maps the fixed
    original seal sets and totals that must be kept.  Returns
    ``(input_rows_by_seal, matrix, col_weights)``.
    """
    input_rows = {}
    for seal in input_seals:
        row = require_seal(conn, seal)
        input_rows[seal] = row

    if preserve is not None:
        if set(input_seals) != set(preserve["input_seals"]):
            raise ApiError("slip_seals_mismatch",
                           "a correction must keep the original input seals",
                           409, {"expected_inputs": sorted(preserve["input_seals"]),
                                 "submitted_inputs": sorted(input_seals)})
        out_seals = [o["seal"] for o in outputs]
        if set(out_seals) != set(preserve["output_seals"]):
            raise ApiError("slip_seals_mismatch",
                           "a correction must keep the original output seals",
                           409, {"expected_outputs": sorted(preserve["output_seals"]),
                                 "submitted_outputs": sorted(out_seals)})

    for seal, row in input_rows.items():
        if preserve is None:
            # A brand-new slip consumes its inputs now: they must still be
            # in stock and free of active recalls.  A correction re-submits the
            # same (already consumed) original inputs; their availability is
            # history and must not block fixing the matrix.
            if row["status"] != PARCEL_IN_STOCK:
                raise ApiError("parcel_not_in_stock",
                               f"input parcel {seal!r} is {row['status']}; only "
                               "in-stock parcels can be repacked", 409,
                               {"seal": seal, "status": row["status"]})
            blocked = matched_active_recalls(conn, row["id"])
            if blocked:
                raise ApiError("parcel_sealed",
                               f"input parcel {seal!r} is held by active recall(s) "
                               f"{[r['code'] for r in blocked]}; repack is blocked",
                               409, {"seal": seal,
                                     "recalls": [r["code"] for r in blocked]})
            # A shortage-loss freeze blocks repack input independently of
            # batch recalls.
            _stocktake.ensure_not_loss_frozen(conn, row["id"], "repack input")

    matrix: dict[tuple[str, str], int] = {}
    col_weights: dict[str, int] = {}
    for out in outputs:
        col_total = 0
        for in_seal, weight in out["lines"]:
            key = (out["seal"], in_seal)
            if key in matrix:
                raise ApiError("duplicate_allocation",
                               f"duplicate allocation {out['seal']} <- {in_seal}",
                               400)
            matrix[key] = weight
            col_total += weight
        col_weights[out["seal"]] = col_total
        explicit = out.get("weight")
        if explicit is not None:
            explicit_w = _positive_int(explicit, f"outputs.{out['seal']}.weight")
            if explicit_w != col_total:
                raise ApiError("weight_mismatch",
                               f"output {out['seal']!r}: declared weight "
                               f"{explicit_w} does not match allocated total "
                               f"{col_total}", 409,
                               {"seal": out["seal"], "declared": explicit_w,
                                "allocated": col_total})
        if preserve is not None:
            expected_out = preserve["output_weights"][out["seal"]]
            if col_total != expected_out:
                raise ApiError("weight_mismatch",
                               f"correction must keep output {out['seal']!r} "
                               f"total {expected_out}; submitted matrix sums to "
                               f"{col_total}", 409,
                               {"seal": out["seal"], "expected": expected_out,
                                "allocated": col_total})

    for seal, row in input_rows.items():
        allocated = sum(w for (out_s, in_s), w in matrix.items()
                        if in_s == seal)
        expected = preserve["input_weights"][seal] if preserve is not None \
            else row["weight"]
        if allocated != expected:
            raise ApiError("weight_mismatch",
                           f"input {seal!r} weight {expected} does not match "
                           f"allocated total {allocated}", 409,
                           {"seal": seal, "expected": expected,
                            "allocated": allocated})

    if preserve is None:
        for out in outputs:
            existing = conn.execute("SELECT 1 FROM parcels WHERE seal=?",
                                    (out["seal"],)).fetchone()
            if existing is not None:
                raise ApiError("seal_exists",
                               f"output seal {out['seal']!r} already exists", 409,
                               {"seal": out["seal"]})
    return input_rows, matrix, col_weights


# ---------------------------------------------------------------------------
# write operations
# ---------------------------------------------------------------------------

def register_batch(conn, body):
    def work(conn, at):
        code = _code(body, ("code", "batch", "batch_code"), field="code")
        supplier = _code(body, ("supplier", "supplier_name"), required=False)
        existing = conn.execute("SELECT * FROM supply_batches WHERE code=?",
                                (code,)).fetchone()
        if existing is not None:
            return 200, batch_view(conn, existing)
        batch = ensure_batch(conn, code, at, supplier)
        _event(conn, at, "coldroom_batch_registered",
               {"batch": code, "supplier": supplier})
        return 201, batch_view(conn, batch)

    return write_op(conn, body, "coldroom.batch.create", "supply-batches", work)


def register_inbound(conn, body):
    def work(conn, at):
        batch_code = _code(body, ("batch", "batch_code", "supply_batch"),
                           field="batch")
        seal = _code(body, ("seal", "seal_code", "parcel", "parcel_seal"),
                     field="seal")
        weight = _required_positive(
            body, ("weight", "weight_kg", "net_weight"), "weight")
        site_code = _code(body, ("site", "site_code", "station", "station_code"),
                          field="site")
        site = require_station_code(conn, site_code)
        if conn.execute("SELECT 1 FROM parcels WHERE seal=?", (seal,)).fetchone():
            raise ApiError("seal_exists", f"seal {seal!r} already registered",
                           409, {"seal": seal})
        batch = ensure_batch(conn, batch_code, at)
        cur = conn.execute(
            "INSERT INTO parcels(seal, site_id, kind, weight, status, "
            "origin_batch_id, created_at) VALUES (?,?, 'received', ?, "
            "'in_stock', ?, ?)",
            (seal, site["id"], weight, batch["id"], at),
        )
        _event(conn, at, "coldroom_inbound",
               {"seal": seal, "site": site["code"], "batch": batch_code,
                "weight": weight, "parcel_id": cur.lastrowid})
        row = require_seal(conn, seal)
        return 201, parcel_view(conn, row)

    return write_op(conn, body, "coldroom.inbound", "coldroom-inbound", work)


def create_repack(conn, body):
    def work(conn, at):
        slip_code = _code(body, ("code", "slip_code", "slip"), field="code")
        if conn.execute("SELECT 1 FROM repack_slips WHERE code=?",
                        (slip_code,)).fetchone():
            raise ApiError("slip_exists",
                           f"repack slip {slip_code!r} already exists; use the "
                           "corrections endpoint to amend it", 409,
                           {"slip": slip_code})
        input_seals, outputs = _parse_matrix(body)
        # First pass only to resolve the common site and load rows.
        input_rows_pre = {s: require_seal(conn, s) for s in input_seals}
        site = _resolve_site(conn, body, list(input_rows_pre.values()))
        input_rows, matrix, col_weights = _validate_matrix(
            conn, input_seals, outputs, preserve=None)

        cur = conn.execute(
            "INSERT INTO repack_slips(code, site_id, current_revision, "
            "created_at, updated_at) VALUES (?, ?, 1, ?, ?)",
            (slip_code, site["id"], at, at),
        )
        slip_id = cur.lastrowid
        op_id = body.get("op_id")
        note = _code(body, ("note", "memo"), required=False)
        conn.execute(
            "INSERT INTO repack_revisions(slip_id, revision, op_id, note, "
            "created_at) VALUES (?, 1, ?, ?, ?)",
            (slip_id, op_id if isinstance(op_id, str) else None, note, at),
        )
        output_ids: dict[str, int] = {}
        for out in outputs:
            cur = conn.execute(
                "INSERT INTO parcels(seal, site_id, kind, weight, status, "
                "created_at) VALUES (?, ?, 'output', ?, 'in_stock', ?)",
                (out["seal"], site["id"], col_weights[out["seal"]], at),
            )
            output_ids[out["seal"]] = cur.lastrowid
        for (out_seal, in_seal), weight in matrix.items():
            conn.execute(
                "INSERT INTO repack_allocations(slip_id, revision, "
                "input_parcel_id, output_parcel_id, weight, created_at) "
                "VALUES (?, 1, ?, ?, ?, ?)",
                (slip_id, input_rows[in_seal]["id"], output_ids[out_seal],
                 weight, at),
            )
        for seal, row in input_rows.items():
            conn.execute(
                "UPDATE parcels SET status=?, consumed_at=? WHERE id=?",
                (PARCEL_CONSUMED, at, row["id"]),
            )
            _stocktake.end_open_stay(conn, row["id"], at, "consumed")
        _event(conn, at, "coldroom_repack", {
            "slip": slip_code, "site": site["code"],
            "inputs": input_seals,
            "outputs": [{"seal": o["seal"], "weight": col_weights[o["seal"]]}
                        for o in outputs],
            "edges": [{"input": i, "output": o, "weight": w}
                      for (o, i), w in sorted(matrix.items())],
        })
        reconciliation = reconcile_todos(conn, at)
        payload = slip_view(conn, slip_id)
        payload["reconciliation"] = reconciliation
        return 201, payload

    return write_op(conn, body, "coldroom.repack.create",
                    f"repack:{body.get('code') if isinstance(body, dict) else ''}",
                    work)


def correct_repack(conn, slip_code, body):
    def work(conn, at):
        slip = require_slip(conn, slip_code)
        body_site = _pick(body, ("site", "site_code", "station", "station_code"))
        if body_site is not None:
            station = require_station_code(conn, body_site)
            if station["id"] != slip["site_id"]:
                raise ApiError("invalid_site",
                               "correction must stay at the slip's original site",
                               409, {"slip_site": dbm.require_station(
                                   conn, slip["site_id"])["code"],
                                     "submitted_site": station["code"]})
        input_seals, outputs = _parse_matrix(body)
        original_inputs = [r["seal"] for r in conn.execute(
            "SELECT p.seal FROM repack_allocations a JOIN parcels p "
            "ON p.id=a.input_parcel_id WHERE a.slip_id=? AND a.revision=1 "
            "GROUP BY p.id ORDER BY p.seal", (slip["id"],)).fetchall()]
        original_outputs = [r["seal"] for r in conn.execute(
            "SELECT p.seal FROM repack_allocations a JOIN parcels p "
            "ON p.id=a.output_parcel_id WHERE a.slip_id=? AND a.revision=1 "
            "GROUP BY p.id ORDER BY p.seal", (slip["id"],)).fetchall()]
        input_weights = {r["seal"]: r["weight"] for r in conn.execute(
            "SELECT p.seal, p.weight FROM repack_allocations a JOIN parcels p "
            "ON p.id=a.input_parcel_id WHERE a.slip_id=? AND a.revision=1 "
            "GROUP BY p.id", (slip["id"],)).fetchall()}
        output_weights = {r["seal"]: r["weight"] for r in conn.execute(
            "SELECT p.seal, p.weight FROM repack_allocations a JOIN parcels p "
            "ON p.id=a.output_parcel_id WHERE a.slip_id=? AND a.revision=1 "
            "GROUP BY p.id", (slip["id"],)).fetchall()}
        preserve = {"input_seals": set(original_inputs),
                    "output_seals": set(original_outputs),
                    "input_weights": input_weights,
                    "output_weights": output_weights}
        input_rows, matrix, col_weights = _validate_matrix(
            conn, input_seals, outputs, preserve=preserve)

        new_revision = slip["current_revision"] + 1
        op_id = body.get("op_id")
        note = _code(body, ("note", "memo", "reason"), required=False)
        conn.execute(
            "INSERT INTO repack_revisions(slip_id, revision, op_id, note, "
            "created_at) VALUES (?, ?, ?, ?, ?)",
            (slip["id"], new_revision,
             op_id if isinstance(op_id, str) else None, note, at),
        )
        out_id = {r["seal"]: r["id"] for r in conn.execute(
            "SELECT id, seal FROM parcels WHERE seal IN (%s)"
            % ",".join("?" for _ in original_outputs), original_outputs).fetchall()}
        for (out_seal, in_seal), weight in matrix.items():
            conn.execute(
                "INSERT INTO repack_allocations(slip_id, revision, "
                "input_parcel_id, output_parcel_id, weight, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (slip["id"], new_revision, input_rows[in_seal]["id"],
                 out_id[out_seal], weight, at),
            )
        conn.execute(
            "UPDATE repack_slips SET current_revision=?, updated_at=? WHERE id=?",
            (new_revision, at, slip["id"]),
        )
        _event(conn, at, "coldroom_slip_corrected", {
            "slip": slip["code"], "revision": new_revision,
            "edges": [{"input": i, "output": o, "weight": w}
                      for (o, i), w in sorted(matrix.items())],
        })
        reconciliation = reconcile_todos(conn, at)
        payload = slip_view(conn, slip["id"])
        payload["reconciliation"] = reconciliation
        return 200, payload

    return write_op(conn, body, "coldroom.repack.correct",
                    f"repack-correct:{slip_code}", work)


def create_recall(conn, body):
    def work(conn, at):
        code = _code(body, ("code", "recall_code", "recall"), field="code")
        batch_code = _code(body, ("batch", "batch_code", "supply_batch"),
                           field="batch")
        reason = _code(body, ("reason", "description"), required=False)
        issued_by = _code(body, ("by", "issued_by", "officer", "operator"),
                          required=False)
        if conn.execute("SELECT 1 FROM recalls WHERE code=?", (code,)).fetchone():
            raise ApiError("recall_exists", f"recall {code!r} already exists",
                           409, {"recall": code})
        batch = ensure_batch(conn, batch_code, at)
        op_id = body.get("op_id")
        cur = conn.execute(
            "INSERT INTO recalls(code, batch_id, reason, status, op_id, "
            "issued_by, created_at) VALUES (?, ?, ?, 'active', ?, ?, ?)",
            (code, batch["id"], reason,
             op_id if isinstance(op_id, str) else None, issued_by, at),
        )
        _event(conn, at, "coldroom_recall_started",
               {"recall": code, "batch": batch_code, "by": issued_by,
                "reason": reason})
        reconciliation = reconcile_todos(conn, at)
        payload = recall_view(conn, cur.lastrowid)
        payload["reconciliation"] = reconciliation
        return 201, payload

    return write_op(conn, body, "coldroom.recall.create", "recalls", work)


def lift_recall(conn, recall_code, body):
    def work(conn, at):
        recall = require_recall(conn, recall_code)
        if recall["status"] != RECALL_ACTIVE:
            raise ApiError("recall_not_active",
                           f"recall {recall_code!r} is already lifted", 409,
                           {"recall": recall_code, "status": recall["status"]})
        note = _code(body, ("note", "reason"), required=False)
        by = _code(body, ("by", "lifted_by", "officer", "operator"),
                   required=False)
        op_id = body.get("op_id")
        conn.execute(
            "UPDATE recalls SET status=?, lifted_at=?, lift_op_id=?, "
            "lift_note=?, lifted_by=? WHERE id=?",
            (RECALL_LIFTED, at, op_id if isinstance(op_id, str) else None,
             note, by, recall["id"]),
        )
        _event(conn, at, "coldroom_recall_lifted",
               {"recall": recall["code"], "batch": recall["batch_code"],
                "by": by, "note": note})
        reconciliation = reconcile_todos(conn, at)
        payload = recall_view(conn, recall["id"])
        payload["reconciliation"] = reconciliation
        return 200, payload

    return write_op(conn, body, "coldroom.recall.lift",
                    f"recall-lift:{recall_code}", work)


def create_delivery(conn, body):
    def work(conn, at):
        seal = _code(body, ("seal", "seal_code", "parcel", "parcel_seal"),
                     field="seal")
        customer = _code(body, ("customer", "customer_name", "client", "buyer"),
                         field="customer")
        receipt = _code(body, ("receipt", "receipt_code", "receipt_no",
                               "receipt_number"), field="receipt")
        site_code = _pick(body, ("site", "site_code", "station", "station_code"))
        parcel = require_seal(conn, seal)
        if site_code is not None:
            site = require_station_code(conn, site_code)
            if site["id"] != parcel["site_id"]:
                raise ApiError("wrong_site",
                               f"parcel {seal!r} is at {parcel['site_code']!r} "
                               f"but delivery names {site['code']!r}", 409,
                               {"seal": seal, "parcel_site": parcel["site_code"],
                                "requested_site": site["code"]})
        if conn.execute("SELECT 1 FROM deliveries WHERE receipt=?",
                       (receipt,)).fetchone():
            raise ApiError("receipt_exists",
                           f"receipt {receipt!r} already used", 409,
                           {"receipt": receipt})
        existing_delivery = conn.execute(
            "SELECT receipt FROM deliveries WHERE parcel_id=?",
            (parcel["id"],)).fetchone()
        if existing_delivery is not None:
            raise ApiError("parcel_already_delivered",
                           f"parcel {seal!r} was already delivered under receipt "
                           f"{existing_delivery['receipt']!r}", 409,
                           {"seal": seal, "receipt": existing_delivery["receipt"]})
        if parcel["status"] == PARCEL_CONSUMED:
            raise ApiError("parcel_used_in_repack",
                           f"parcel {seal!r} was consumed by a repack and cannot "
                           "be delivered", 409, {"seal": seal})
        if parcel["status"] != PARCEL_IN_STOCK:
            raise ApiError("parcel_not_in_stock",
                           f"parcel {seal!r} is {parcel['status']}", 409,
                           {"seal": seal, "status": parcel["status"]})
        blocked = matched_active_recalls(conn, parcel["id"])
        if blocked:
            raise ApiError("parcel_sealed",
                           f"parcel {seal!r} is held by active recall(s) "
                           f"{[r['code'] for r in blocked]}; delivery is blocked",
                           409, {"seal": seal,
                                 "recalls": [r["code"] for r in blocked]})
        _stocktake.ensure_not_loss_frozen(conn, parcel["id"], "delivery")
        op_id = body.get("op_id")
        cur = conn.execute(
            "INSERT INTO deliveries(receipt, parcel_id, site_id, customer, "
            "op_id, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (receipt, parcel["id"], parcel["site_id"], customer,
             op_id if isinstance(op_id, str) else None, at),
        )
        delivery_id = cur.lastrowid
        conn.execute("UPDATE parcels SET status=?, delivered_at=? WHERE id=?",
                     (PARCEL_DELIVERED, at, parcel["id"]))
        _stocktake.end_open_stay(conn, parcel["id"], at, "delivered")
        _event(conn, at, "coldroom_delivery",
               {"receipt": receipt, "seal": seal, "customer": customer,
                "site": parcel["site_code"], "delivery_id": delivery_id})
        reconciliation = reconcile_todos(conn, at)
        delivery_row = require_delivery(conn, receipt)
        payload = delivery_view(conn, delivery_row)
        payload["reconciliation"] = reconciliation
        return 201, payload

    return write_op(conn, body, "coldroom.delivery.create", "deliveries", work)


def confirm_todo(conn, todo_ref, body):
    """Confirm a todo was sent.  Idempotent per todo id with frozen reply."""
    body = _body(body)
    by = _code(body, ("confirmed_by", "by", "operator", "officer"),
               required=False)
    note = _code(body, ("note", "memo"), required=False)

    todo = require_todo(conn, todo_ref)
    if todo["status"] == TODO_CONFIRMED:
        if todo["response_json"]:
            return 200, json.loads(todo["response_json"])
        conf = conn.execute("SELECT * FROM notification_confirmations "
                            "WHERE todo_id=? ORDER BY id DESC LIMIT 1",
                            (todo["id"],)).fetchone()
        return 200, {"confirmation": confirmation_view(conn, conf) if conf
                      else None, "todo": todo_view(conn, todo)}
    if todo["status"] == TODO_INVALIDATED:
        current = conn.execute(
            "SELECT * FROM notification_todos WHERE recall_id=? AND delivery_id=? "
            "AND status='open' ORDER BY id DESC LIMIT 1",
            (todo["recall_id"], todo["delivery_id"])).fetchone()
        raise ApiError(
            "todo_invalidated",
            f"todo {todo['code']!r} is no longer needed and cannot be confirmed; "
            "use the current open todo id", 409,
            {"todo": todo["code"], "status": TODO_INVALIDATED,
             "invalidate_reason": todo["invalidate_reason"],
             "current_todo": ({"id": current["id"], "code": current["code"],
                               "kind": current["kind"]} if current else None)})

    # Open todo: serialise the confirm with a final reconciliation so a stale
    # open row can be caught here rather than confirmed against moved state.
    conn.execute("BEGIN IMMEDIATE")
    try:
        at = dbm.next_clock(conn)
        reconcile_todos(conn, at)
        todo = conn.execute("SELECT * FROM notification_todos WHERE id=?",
                            (todo["id"],)).fetchone()
        if todo["status"] != TODO_OPEN:
            conn.execute("COMMIT")  # persist the reconciliation it just did
            raise ApiError(
                "todo_invalidated",
                f"todo {todo['code']!r} became unnecessary before confirmation",
                409, {"todo": todo["code"], "status": todo["status"],
                      "invalidate_reason": todo["invalidate_reason"]})
        cur = conn.execute(
            "INSERT INTO notification_confirmations(todo_id, recall_id, "
            "delivery_id, kind, confirmed_by, note, confirmed_at, response_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, '{}')",
            (todo["id"], todo["recall_id"], todo["delivery_id"], todo["kind"],
             by, note, at),
        )
        confirmation_id = cur.lastrowid
        conn.execute(
            "UPDATE notification_todos SET status=?, confirmed_at=?, "
            "confirmed_by=?, confirmation_id=? WHERE id=?",
            (TODO_CONFIRMED, at, by, confirmation_id, todo["id"]))
        spawned = reconcile_todos(conn, at)
        conf_row = conn.execute("SELECT * FROM notification_confirmations WHERE id=?",
                               (confirmation_id,)).fetchone()
        todo_row = conn.execute("SELECT * FROM notification_todos WHERE id=?",
                                 (todo["id"],)).fetchone()
        payload = {
            "confirmation": confirmation_view(conn, conf_row),
            "todo": todo_view(conn, todo_row),
            "spawned_todos": [_todo_brief(conn, tid)
                              for tid in spawned["created"]],
            "invalidated_todos": spawned["invalidated"],
        }
        frozen = _canonical_json(payload)
        conn.execute("UPDATE notification_confirmations SET response_json=? "
                     "WHERE id=?", (frozen, confirmation_id))
        conn.execute("UPDATE notification_todos SET response_json=? WHERE id=?",
                    (frozen, todo["id"]))
        conn.execute("COMMIT")
        return 200, payload
    except ApiError:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def _todo_brief(conn, todo_id: int) -> dict:
    row = conn.execute("SELECT * FROM notification_todos WHERE id=?",
                       (todo_id,)).fetchone()
    return {"id": row["id"], "code": row["code"], "kind": row["kind"],
            "status": row["status"]}


# ---------------------------------------------------------------------------
# queries
# ---------------------------------------------------------------------------

def list_batches(conn):
    with read_snapshot(conn):
        rows = conn.execute("SELECT * FROM supply_batches ORDER BY code").fetchall()
        return {"items": [batch_view(conn, row) for row in rows]}


def list_parcels(conn, query: Optional[dict] = None):
    query = query or {}
    with read_snapshot(conn):
        rows = conn.execute(
            "SELECT p.*, s.code AS site_code, s.name AS site_name, "
            "s.cold_room AS site_cold_room FROM parcels p "
            "JOIN stations s ON s.id=p.site_id ORDER BY p.id").fetchall()
        memo: dict = {}
        items = []
        for row in rows:
            view = parcel_view(conn, row, memo=memo)
            if query.get("site") and view["site"] != query["site"]:
                continue
            if query.get("status") and view["status"] != query["status"]:
                continue
            if query.get("kind") and view["kind"] != query["kind"]:
                continue
            if query.get("seal") and query["seal"] not in view["seal"]:
                continue
            if query.get("batch") and query["batch"] not in view["source_batches"]:
                continue
            if query.get("sealed") in ("1", "true", "yes") and not view["sealed"]:
                continue
            items.append(view)
        return {"items": items}


def get_parcel(conn, seal):
    with read_snapshot(conn):
        row = require_seal(conn, seal)
        view = parcel_view(conn, row, with_chain=True)
        view["slips"] = [slip_view(conn, r["slip_id"]) for r in conn.execute(
            "SELECT DISTINCT s.id AS slip_id FROM repack_slips s "
            "JOIN repack_allocations a ON a.slip_id=s.id "
            "WHERE a.input_parcel_id=? OR a.output_parcel_id=? ORDER BY s.id",
            (row["id"], row["id"])).fetchall()]
        return view


def get_parcel_chain(conn, seal):
    with read_snapshot(conn):
        row = require_seal(conn, seal)
        batches = sorted(source_batches(conn, row["id"]))
        return {"seal": seal, "weight": row["weight"], "status": row["status"],
                "source_batches": batches,
                "edges": chain_edges(conn, row["id"]),
                "verification": (
                    "edges reference slip code + revision; fetch "
                    "GET /coldroom/repacks/{code} for the full submitted matrix "
                    "of every revision")}


def list_repacks(conn):
    with read_snapshot(conn):
        rows = conn.execute("SELECT id FROM repack_slips ORDER BY id").fetchall()
        return {"items": [slip_view(conn, row["id"]) for row in rows]}


def get_repack(conn, code):
    with read_snapshot(conn):
        return slip_view(conn, code)


def list_recalls(conn):
    with read_snapshot(conn):
        rows = conn.execute("SELECT id FROM recalls ORDER BY id").fetchall()
        return {"items": [recall_view(conn, row["id"]) for row in rows]}


def get_recall(conn, code):
    with read_snapshot(conn):
        return recall_view(conn, code)


def list_deliveries(conn, query: Optional[dict] = None):
    query = query or {}
    with read_snapshot(conn):
        rows = conn.execute(
            "SELECT d.*, p.seal AS parcel_seal, p.weight AS parcel_weight, "
            "p.status AS parcel_status, p.id AS parcel_id, s.code AS site_code "
            "FROM deliveries d JOIN parcels p ON p.id=d.parcel_id "
            "JOIN stations s ON s.id=d.site_id ORDER BY d.id").fetchall()
        items = []
        for row in rows:
            view = delivery_view(conn, row)
            if query.get("customer") and query["customer"] not in view["customer"]:
                continue
            if query.get("receipt") and query["receipt"] not in view["receipt"]:
                continue
            if query.get("seal") and query["seal"] not in view["seal"]:
                continue
            if query.get("recall"):
                if not any(rs["recall"] == query["recall"]
                           and rs["current_hit"] for rs in view["recalls"]):
                    continue
            items.append(view)
        return {"items": items}


def get_delivery(conn, receipt):
    with read_snapshot(conn):
        row = require_delivery(conn, receipt)
        return delivery_view(conn, row)


def list_todos(conn, query: Optional[dict] = None):
    query = query or {}
    with read_snapshot(conn):
        sql = "SELECT * FROM notification_todos WHERE 1=1"
        args = []
        if query.get("status"):
            sql += " AND status=?"
            args.append(query["status"])
        if query.get("kind"):
            sql += " AND kind=?"
            args.append(query["kind"])
        if query.get("recall"):
            r = require_recall(conn, query["recall"])
            sql += " AND recall_id=?"
            args.append(r["id"])
        if query.get("receipt"):
            d = require_delivery(conn, query["receipt"])
            sql += " AND delivery_id=?"
            args.append(d["id"])
        sql += " ORDER BY id"
        rows = conn.execute(sql, args).fetchall()
        return {"items": [todo_view(conn, row) for row in rows]}


def get_todo(conn, ref):
    with read_snapshot(conn):
        return todo_view(conn, require_todo(conn, ref))


def list_confirmations(conn):
    with read_snapshot(conn):
        rows = conn.execute(
            "SELECT * FROM notification_confirmations ORDER BY id").fetchall()
        return {"items": [confirmation_view(conn, row) for row in rows]}


def coldroom_events(conn, query: Optional[dict] = None):
    query = query or {}
    with read_snapshot(conn):
        try:
            limit = int(query.get("limit", "200") or "200")
        except (TypeError, ValueError):
            limit = 200
        limit = max(1, min(limit, 1000))
        rows = conn.execute(
            "SELECT * FROM events WHERE kind LIKE 'coldroom_%' ORDER BY id DESC "
            "LIMIT ?", (limit,)).fetchall()
        items = []
        for row in reversed(rows):
            try:
                detail = json.loads(row["detail_json"])
            except (json.JSONDecodeError, TypeError):
                detail = row["detail_json"]
            items.append({"id": row["id"], "at": row["at"], "kind": row["kind"],
                          "detail": detail})
        return {"items": items}
