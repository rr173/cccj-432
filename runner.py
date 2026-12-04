"""Run the service: ``python3 -I runner.py [--db PATH] [--port N]``.

The runner puts the project directory on ``sys.path`` explicitly so it works
under isolated mode (``-I``), where the script's own directory would otherwise
be dropped.
"""

import argparse
import os
import sys

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

from coldchain.server import make_server  # noqa: E402


def main(argv=None):
    parser = argparse.ArgumentParser(description="Cold-chain exemption service")
    parser.add_argument("--db", default=os.path.join(PROJECT_DIR, "data", "coldchain.sqlite3"),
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
