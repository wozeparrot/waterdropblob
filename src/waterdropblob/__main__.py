"""Command-line interface for the local Waterdropblob dashboard."""
from __future__ import annotations

import argparse
import sys
import threading
import webbrowser
from pathlib import Path

from ._server import create_server
from ._store import Store


def build_parser() -> argparse.ArgumentParser:
  parser = argparse.ArgumentParser(prog="waterdropblob", description="ultralight local experiment tracking")
  commands = parser.add_subparsers(dest="command", required=True)
  ui = commands.add_parser("ui", help="launch the local read-only dashboard")
  ui.add_argument("--dir", type=Path, default=None, help="directory containing waterdropblob.sqlite3")
  ui.add_argument("--host", default="127.0.0.1", choices=("127.0.0.1", "localhost"))
  ui.add_argument("--port", type=int, default=8000)
  ui.add_argument("--poll-interval", type=float, default=0.5, help=argparse.SUPPRESS)
  ui.add_argument("--no-open", action="store_true", help="do not open a web browser")
  return parser


def main(argv: list[str] | None = None) -> int:
  args = build_parser().parse_args(argv)
  if not 0 <= args.port <= 65535:
    print("waterdropblob: --port must be between 0 and 65535", file=sys.stderr)
    return 2
  if args.poll_interval <= 0:
    print("waterdropblob: --poll-interval must be positive", file=sys.stderr)
    return 2
  store = Store(args.dir)
  try:
    server = create_server(store, args.host, args.port, poll_interval=args.poll_interval)
  except OSError as exc:
    store.close()
    print(f"waterdropblob: {exc}", file=sys.stderr)
    return 1
  port = server.server_address[1]
  url = f"http://{args.host}:{port}/"
  print(f"Database: {store.path}", flush=True)
  print(f"Waterdropblob dashboard: {url}", flush=True)
  if not args.no_open:
    timer = threading.Timer(0.1, lambda: webbrowser.open(url))
    timer.daemon = True
    timer.start()
  server.observer.start()
  try:
    server.serve_forever(poll_interval=0.25)
  except KeyboardInterrupt:
    pass
  finally:
    # Do not wait for in-flight chart queries or daemon threads on Ctrl+C.
    # The CLI is read-only, and interpreter/OS teardown closes their sockets
    # and SQLite connection. Waiting here can require a second interrupt.
    server.server_close()
    server.observer.stop()
  return 0


if __name__ == "__main__":
  raise SystemExit(main())
