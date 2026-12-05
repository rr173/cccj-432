"""HTTP API for the cold-chain exemption and reconciliation service.

Standard library only: ``ThreadingHTTPServer`` over SQLite.  Each request gets
its own connection; writes are serialised by SQLite's immediate transactions.
"""

from __future__ import annotations

import json
import re
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlparse

from . import db as dbm
from . import service, transfer, coldroom, stocktake
from .errors import ApiError

ROUTES = []


def route(method: str, pattern: str):
    regex = re.compile("^" + pattern + "$")

    def decorator(func):
        ROUTES.append((method, regex, func))
        return func

    return decorator


@route("GET", "/health")
def health(conn, params):
    return 200, {"status": "ok", "clock": dbm.current_clock(conn)}


@route("POST", "/transport-orders")
def post_order(conn, params):
    return 201, service.create_order(conn, params.body)


@route("GET", "/transport-orders")
def get_orders(conn, params):
    return 200, {"items": service.list_orders(conn)}


@route("POST", "/consignments")
def post_consignment(conn, params):
    return 201, service.create_consignment(conn, params.body)


@route("GET", "/consignments")
def get_consignments(conn, params):
    return 200, {"items": service.list_consignments(conn)}


@route("GET", "/consignments/(?P<code>[^/]+)")
def get_consignment(conn, params):
    return 200, service.consignment_view(conn, params.code)


@route("POST", "/boxes")
def post_box(conn, params):
    return 201, service.create_box(conn, params.body)


@route("POST", "/instruments")
def post_instrument(conn, params):
    return 201, service.create_instrument(conn, params.body)


@route("GET", "/instruments")
def get_instruments(conn, params):
    return 200, {"items": service.list_instruments(conn)}


@route("GET", "/instruments/(?P<code>[^/]+)")
def get_instrument(conn, params):
    return 200, service.instrument_view(conn, params.code)


@route("POST", "/instruments/(?P<code>[^/]+)/readings")
def post_readings(conn, params):
    return 201, service.add_readings(conn, params.code, params.body)


@route("POST", "/instruments/(?P<code>[^/]+)/calibrations")
def post_calibration(conn, params):
    return 201, service.add_calibration(conn, params.code, params.body)


@route("POST", "/consignments/(?P<code>[^/]+)/boxes")
def post_consignment_boxes(conn, params):
    return 200, service.assign_boxes(conn, params.code, params.body)


@route("POST", "/consignments/(?P<code>[^/]+)/handovers")
def post_handover(conn, params):
    return 201, service.add_handover(conn, params.code, params.body)


@route("POST", "/handovers/(?P<id>[^/]+)/witness")
def post_witness(conn, params):
    return 200, service.witness_handover(conn, params.id, params.body)


@route("POST", "/consignments/(?P<code>[^/]+)/coverage-documents")
def post_coverage_document(conn, params):
    return 201, service.add_coverage_document(conn, params.code, params.body)


@route("POST", "/consignments/(?P<code>[^/]+)/verdicts")
def post_verdict(conn, params):
    return 201, service.derive_verdict(conn, params.code)


@route("GET", "/consignments/(?P<code>[^/]+)/verdicts")
def get_consignment_verdicts(conn, params):
    return 200, {"items": service.list_verdicts(conn, params.code)}


@route("GET", "/consignments/(?P<code>[^/]+)/audit")
def get_audit(conn, params):
    return 200, service.consignment_audit(conn, params.code)


@route("GET", "/verdicts")
def get_verdicts(conn, params):
    return 200, {"items": service.list_verdicts(conn)}


@route("GET", "/verdicts/(?P<id>[^/]+)")
def get_verdict(conn, params):
    return 200, service.verdict_view(conn, params.id)


@route("POST", "/verdicts/(?P<id>[^/]+)/approvals")
def post_approval(conn, params):
    return 200, service.approve_verdict(conn, params.id, params.body)


@route("POST", "/consignments/(?P<code>[^/]+)/reconciliation-lines")
def post_line(conn, params):
    return 201, service.create_reconciliation_line(conn, params.code, params.body)


@route("GET", "/reconciliation-lines")
def get_lines(conn, params):
    return 200, {"items": service.list_lines(conn, params.query.get("status"))}


@route("GET", "/reconciliation-lines/(?P<id>[^/]+)")
def get_line(conn, params):
    return 200, service.line_view(conn, params.id)


@route("POST", "/reconciliation-lines/(?P<id>[^/]+)/close")
def post_close(conn, params):
    return 200, service.close_reconciliation_line(conn, params.id, params.body)


@route("POST", "/reconciliation-lines/(?P<id>[^/]+)/difference-review")
def post_diff_review(conn, params):
    return 200, service.review_difference(conn, params.id, params.body)


# -- emergency transfer ------------------------------------------------------

@route("POST", "/stations")
def post_station(conn, params):
    return 201, transfer.create_station(conn, params.body)


@route("GET", "/stations")
def get_stations(conn, params):
    return 200, {"items": transfer.list_stations(conn)}


@route("POST", "/trips")
def post_trip(conn, params):
    return 201, transfer.create_trip(conn, params.body)


@route("GET", "/trips")
def get_trips(conn, params):
    return 200, {"items": transfer.list_trips(conn)}


@route("GET", "/trips/(?P<code>[^/]+)")
def get_trip(conn, params):
    return 200, transfer.trip_view(conn, params.code)


@route("POST", "/trips/(?P<code>[^/]+)/stop-accepting")
def post_stop_accepting(conn, params):
    return transfer.stop_accepting(conn, params.code, params.body)


@route("POST", "/boxes/(?P<code>[^/]+)/cold-zone")
def post_cold_zone(conn, params):
    return 200, transfer.set_cold_zone(conn, params.code, params.body)


@route("GET", "/boxes/(?P<code>[^/]+)/transfer")
def get_box_transfer(conn, params):
    return 200, transfer.box_transfer_view(conn, params.code)


@route("POST", "/rescue-orders")
def post_rescue_order(conn, params):
    return transfer.create_rescue_order(conn, params.body)


@route("GET", "/rescue-orders")
def get_rescue_orders(conn, params):
    return 200, {"items": transfer.list_rescue_orders(conn)}


@route("GET", "/rescue-orders/(?P<code>[^/]+)")
def get_rescue_order(conn, params):
    return 200, transfer.rescue_order_view(conn, params.code)


@route("POST", "/rescue-orders/(?P<code>[^/]+)/reroute")
def post_reroute(conn, params):
    return transfer.reroute_order(conn, params.code, params.body)


@route("POST", "/rescue-orders/(?P<code>[^/]+)/boxes/(?P<box>[^/]+)/load")
def post_load_box(conn, params):
    return transfer.load_box(conn, params.code, params.box, params.body)


@route("POST", "/rescue-orders/(?P<code>[^/]+)/boxes/(?P<box>[^/]+)/arrive")
def post_arrive_box(conn, params):
    return transfer.report_arrival(conn, params.code, params.box, params.body)


# -- cold room repacking / recalls / deliveries / notice todos ---------------
#
# The canonical namespace is ``/coldroom/...``; the extra top-level and
# ``/notification-todos`` patterns are aliases for the same handlers.

@route("POST", "/coldroom/batches")
@route("POST", "/supply-batches")
@route("POST", "/batches")
def post_coldroom_batch(conn, params):
    return coldroom.register_batch(conn, params.body)


@route("GET", "/coldroom/batches")
@route("GET", "/supply-batches")
@route("GET", "/batches")
def get_coldroom_batches(conn, params):
    return 200, coldroom.list_batches(conn)


@route("POST", "/coldroom/inbound")
@route("POST", "/coldroom/receipts")
@route("POST", "/inbound")
def post_coldroom_inbound(conn, params):
    return coldroom.register_inbound(conn, params.body)


@route("GET", "/coldroom/parcels")
@route("GET", "/parcels")
def get_coldroom_parcels(conn, params):
    return 200, coldroom.list_parcels(conn, params.query)


@route("GET", "/coldroom/parcels/(?P<code>[^/]+)")
@route("GET", "/parcels/(?P<code>[^/]+)")
def get_coldroom_parcel(conn, params):
    return 200, coldroom.get_parcel(conn, params.code)


@route("GET", "/coldroom/parcels/(?P<code>[^/]+)/chain")
@route("GET", "/parcels/(?P<code>[^/]+)/chain")
def get_coldroom_parcel_chain(conn, params):
    return 200, coldroom.get_parcel_chain(conn, params.code)


@route("POST", "/coldroom/repacks")
@route("POST", "/repacks")
def post_coldroom_repack(conn, params):
    return coldroom.create_repack(conn, params.body)


@route("GET", "/coldroom/repacks")
@route("GET", "/repacks")
def get_coldroom_repacks(conn, params):
    return 200, coldroom.list_repacks(conn)


@route("GET", "/coldroom/repacks/(?P<code>[^/]+)")
@route("GET", "/repacks/(?P<code>[^/]+)")
def get_coldroom_repack(conn, params):
    return 200, coldroom.get_repack(conn, params.code)


@route("POST", "/coldroom/repacks/(?P<code>[^/]+)/corrections")
@route("POST", "/repacks/(?P<code>[^/]+)/corrections")
@route("POST", "/coldroom/repacks/(?P<code>[^/]+)/correct")
@route("POST", "/repacks/(?P<code>[^/]+)/correct")
def post_coldroom_repack_correction(conn, params):
    return coldroom.correct_repack(conn, params.code, params.body)


@route("POST", "/coldroom/recalls")
@route("POST", "/recalls")
def post_coldroom_recall(conn, params):
    return coldroom.create_recall(conn, params.body)


@route("GET", "/coldroom/recalls")
@route("GET", "/recalls")
def get_coldroom_recalls(conn, params):
    return 200, coldroom.list_recalls(conn)


@route("GET", "/coldroom/recalls/(?P<code>[^/]+)")
@route("GET", "/recalls/(?P<code>[^/]+)")
def get_coldroom_recall(conn, params):
    return 200, coldroom.get_recall(conn, params.code)


@route("POST", "/coldroom/recalls/(?P<code>[^/]+)/lift")
@route("POST", "/recalls/(?P<code>[^/]+)/lift")
def post_coldroom_recall_lift(conn, params):
    return coldroom.lift_recall(conn, params.code, params.body)


@route("POST", "/coldroom/deliveries")
@route("POST", "/deliveries")
def post_coldroom_delivery(conn, params):
    return coldroom.create_delivery(conn, params.body)


@route("GET", "/coldroom/deliveries")
@route("GET", "/deliveries")
def get_coldroom_deliveries(conn, params):
    return 200, coldroom.list_deliveries(conn, params.query)


@route("GET", "/coldroom/deliveries/(?P<code>[^/]+)")
@route("GET", "/deliveries/(?P<code>[^/]+)")
def get_coldroom_delivery(conn, params):
    return 200, coldroom.get_delivery(conn, params.code)


@route("GET", "/coldroom/todos")
@route("GET", "/notification-todos")
@route("GET", "/coldroom/notification-todos")
@route("GET", "/todos")
@route("GET", "/coldroom/notifications")
@route("GET", "/notifications")
def get_coldroom_todos(conn, params):
    return 200, coldroom.list_todos(conn, params.query)


@route("GET", "/coldroom/todos/(?P<id>[^/]+)")
@route("GET", "/notification-todos/(?P<id>[^/]+)")
@route("GET", "/coldroom/notification-todos/(?P<id>[^/]+)")
@route("GET", "/todos/(?P<id>[^/]+)")
@route("GET", "/coldroom/notifications/(?P<id>[^/]+)")
@route("GET", "/notifications/(?P<id>[^/]+)")
def get_coldroom_todo(conn, params):
    return 200, coldroom.get_todo(conn, params.id)


@route("POST", "/coldroom/todos/(?P<id>[^/]+)/confirm")
@route("POST", "/notification-todos/(?P<id>[^/]+)/confirm")
@route("POST", "/coldroom/notification-todos/(?P<id>[^/]+)/confirm")
@route("POST", "/todos/(?P<id>[^/]+)/confirm")
@route("POST", "/coldroom/notifications/(?P<id>[^/]+)/confirm")
@route("POST", "/notifications/(?P<id>[^/]+)/confirm")
# REST-ish shorthand: confirming the todo resource itself.
@route("POST", "/coldroom/todos/(?P<id>[^/]+)")
@route("POST", "/notification-todos/(?P<id>[^/]+)")
@route("POST", "/coldroom/notification-todos/(?P<id>[^/]+)")
@route("POST", "/todos/(?P<id>[^/]+)")
def post_coldroom_todo_confirm(conn, params):
    return coldroom.confirm_todo(conn, params.id, params.body)


@route("GET", "/coldroom/confirmations")
@route("GET", "/notification-confirmations")
@route("GET", "/coldroom/notification-records")
def get_coldroom_confirmations(conn, params):
    return 200, coldroom.list_confirmations(conn)


@route("GET", "/coldroom/events")
def get_coldroom_events(conn, params):
    return 200, coldroom.coldroom_events(conn, params.query)


# -- shelf stocktaking / shortage freezes -----------------------------------
#
# Canonical namespace ``/coldroom/stocktake/...`` with short top-level
# aliases (``/shelves``, ``/stocktakes``, ``/freezes``) for convenience.

@route("POST", "/coldroom/shelves")
@route("POST", "/shelves")
def post_shelf(conn, params):
    return stocktake.register_shelf(conn, params.body)


@route("GET", "/coldroom/shelves")
@route("GET", "/shelves")
def get_shelves(conn, params):
    return 200, stocktake.list_shelves(conn, params.query)


@route("GET", "/coldroom/shelves/(?P<code>[^/]+)")
@route("GET", "/shelves/(?P<code>[^/]+)")
def get_shelf(conn, params):
    return 200, stocktake.get_shelf(conn, params.code)


@route("POST", "/coldroom/shelves/place")
@route("POST", "/shelves/place")
@route("POST", "/coldroom/placements")
@route("POST", "/placements")
def post_place(conn, params):
    return stocktake.place_parcel(conn, params.body)


@route("POST", "/coldroom/stocktake/rounds")
@route("POST", "/stocktakes")
def post_round(conn, params):
    return stocktake.open_round(conn, params.body)


@route("GET", "/coldroom/stocktake/rounds")
@route("GET", "/stocktakes")
def get_rounds(conn, params):
    return 200, stocktake.list_rounds(conn, params.query)


@route("GET", "/coldroom/stocktake/rounds/(?P<ref>[^/]+)")
@route("GET", "/stocktakes/(?P<ref>[^/]+)")
def get_round(conn, params):
    return 200, stocktake.get_round(conn, params.ref)


@route("POST", "/coldroom/stocktake/rounds/(?P<ref>[^/]+)/scans")
@route("POST", "/stocktakes/(?P<ref>[^/]+)/scans")
def post_scan(conn, params):
    return stocktake.submit_scan(conn, params.ref, params.body)


@route("POST", "/coldroom/stocktake/rounds/(?P<ref>[^/]+)/close")
@route("POST", "/stocktakes/(?P<ref>[^/]+)/close")
def post_close_round(conn, params):
    return stocktake.close_round(conn, params.ref, params.body)


@route("GET", "/coldroom/stocktake/scans")
@route("GET", "/stocktake-scans")
def get_scans(conn, params):
    return 200, stocktake.list_scans(conn, params.query)


@route("POST", "/coldroom/stocktake/rounds/(?P<ref>[^/]+)/freezes")
@route("POST", "/stocktakes/(?P<ref>[^/]+)/freezes")
def post_freeze(conn, params):
    return stocktake.confirm_shortage_freeze(conn, params.ref, params.body)


@route("GET", "/coldroom/stocktake/freezes")
@route("GET", "/freezes")
def get_freezes(conn, params):
    return 200, stocktake.list_freezes(conn, params.query)


@route("GET", "/coldroom/stocktake/freezes/(?P<ref>[^/]+)")
@route("GET", "/freezes/(?P<ref>[^/]+)")
def get_freeze(conn, params):
    return 200, stocktake.get_freeze(conn, params.ref)


@route("POST", "/coldroom/stocktake/freezes/(?P<ref>[^/]+)/recover")
@route("POST", "/freezes/(?P<ref>[^/]+)/recover")
def post_recover_freeze(conn, params):
    return stocktake.recover_freeze(conn, params.ref, params.body)


@route("GET", "/coldroom/stocktake/events")
@route("GET", "/stocktake-events")
def get_stocktake_events(conn, params):
    return 200, stocktake.stocktake_events(conn, params.query)


# Hyphenated prefix alias: every canonical /coldroom/... route is also served
# under /cold-room/... with the same handler and path parameters.
for _method, _regex, _func in list(ROUTES):
    _pattern = _regex.pattern
    if _pattern.startswith("^/coldroom/"):
        ROUTES.append((
            _method,
            re.compile("^/cold-room/" + _pattern[len("^/coldroom/"):]),
            _func,
        ))


class Params:
    def __init__(self, body, query, **path):
        self.body = body
        self.query = query
        self.path = path
        for key, value in path.items():
            setattr(self, key, value)


class Handler(BaseHTTPRequestHandler):
    server_version = "ColdChain/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # keep the console quiet in tests
        if self.server.verbose:
            sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def _send(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ApiError("invalid_json", "request body is not valid JSON", 400) from exc

    def _dispatch(self, method):
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        query = {}
        for part in parsed.query.split("&"):
            if not part:
                continue
            key, _, value = part.partition("=")
            query[unquote(key)] = unquote(value)
        try:
            body = self._read_body() if method in ("POST", "PUT", "PATCH") else {}
        except ApiError as exc:
            return self._send(exc.status, {"error": exc.as_dict()})
        for route_method, regex, func in ROUTES:
            if route_method != method:
                continue
            match = regex.match(path)
            if not match:
                continue
            conn = dbm.connect(self.server.db_path)
            try:
                params = Params(body, query, **{
                    key: unquote(value) for key, value in match.groupdict().items()
                })
                status, payload = func(conn, params)
                return self._send(status, payload)
            except ApiError as exc:
                return self._send(exc.status, {"error": exc.as_dict()})
            except dbm.sqlite3.IntegrityError as exc:
                return self._send(409, {"error": {"code": "conflict",
                                                  "message": str(exc)}})
            except Exception as exc:  # pragma: no cover - defensive
                if self.server.verbose:
                    import traceback
                    traceback.print_exc()
                return self._send(500, {"error": {"code": "internal_error",
                                                  "message": str(exc)}})
            finally:
                conn.close()
        return self._send(404, {"error": {"code": "not_found",
                                          "message": f"no route for {method} {path}"}})

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")


def make_server(db_path: str, host: str = "127.0.0.1", port: int = 8080,
                verbose: bool = False) -> ThreadingHTTPServer:
    dbm.init_db(db_path)
    server = ThreadingHTTPServer((host, port), Handler)
    server.db_path = db_path
    server.verbose = verbose
    return server


def main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(description="Cold-chain exemption service")
    parser.add_argument("--db", default="data/coldchain.sqlite3",
                        help="SQLite database path")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)
    server = make_server(args.db, args.host, args.port, args.verbose)
    print(f"listening on http://{args.host}:{args.port} (db: {args.db})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
