"""Command-line interface for local and hosted Waterdropblob dashboards."""
from __future__ import annotations

import argparse
import os
import sys
import threading
import webbrowser
from pathlib import Path
from urllib.parse import urlsplit

from ._server import create_server
from ._store import Store


def build_parser() -> argparse.ArgumentParser:
  parser = argparse.ArgumentParser(prog="waterdropblob", description="ultralight local-first experiment tracking")
  commands = parser.add_subparsers(dest="command", required=True)

  ui = commands.add_parser("ui", help="launch the local read-only dashboard")
  ui.add_argument("--dir", type=Path, default=None, help="directory containing waterdropblob.sqlite3")
  ui.add_argument("--host", default="127.0.0.1", choices=("127.0.0.1", "localhost"))
  ui.add_argument("--port", type=int, default=8000)
  ui.add_argument("--poll-interval", type=float, default=0.5, help=argparse.SUPPRESS)
  ui.add_argument("--no-open", action="store_true", help="do not open a web browser")

  serve = commands.add_parser("serve", help="host the public dashboard and authenticated upload endpoint")
  serve.add_argument("--dir", type=Path, default=None, help="directory containing waterdropblob.sqlite3")
  serve.add_argument("--host", default="0.0.0.0")
  serve.add_argument("--port", type=int, default=8000)
  serve.add_argument("--poll-interval", type=float, default=0.5, help=argparse.SUPPRESS)
  serve.add_argument("--write-token", default=os.environ.get("WATERDROPBLOB_WRITE_TOKEN"), help=argparse.SUPPRESS)

  upload = commands.add_parser("upload", help="backfill a local run to a hosted server")
  upload.add_argument("run_id")
  upload.add_argument("--remote", required=True, help="hosted server URL")
  upload.add_argument("--dir", type=Path, default=None, help="directory containing waterdropblob.sqlite3")
  upload.add_argument("--token", default=os.environ.get("WATERDROPBLOB_WRITE_TOKEN"), help=argparse.SUPPRESS)
  return parser


def _upload(args: argparse.Namespace) -> int:
  remote = urlsplit(args.remote)
  if remote.scheme not in {"http", "https"} or not remote.netloc or remote.username or remote.query or remote.fragment:
    print("waterdropblob: --remote must be an http(s) URL without credentials, query, or fragment", file=sys.stderr)
    return 2
  if not args.token:
    print("waterdropblob: WATERDROPBLOB_WRITE_TOKEN is required for uploads", file=sys.stderr)
    return 2
  from ._sync import upload_run

  store = Store(args.dir)
  try:
    result = upload_run(store, args.run_id, args.remote.rstrip("/"), args.token)
  except Exception as e:
    store.close()
    print(f"waterdropblob: upload failed: {e}", file=sys.stderr)
    return 1
  store.close()
  print(f"Uploaded run {result['run_id']} ({result['samples']} samples, revision {result['revision']})", flush=True)
  return 0


def _run_server(args: argparse.Namespace) -> int:
  if not 0 <= args.port <= 65535:
    print("waterdropblob: --port must be between 0 and 65535", file=sys.stderr)
    return 2
  if args.poll_interval <= 0:
    print("waterdropblob: --poll-interval must be positive", file=sys.stderr)
    return 2
  hosted = args.command == "serve"
  write_token = args.write_token if hosted else None
  if hosted and not write_token:
    print("waterdropblob: WATERDROPBLOB_WRITE_TOKEN is required for serve", file=sys.stderr)
    return 2
  store = Store(args.dir)
  try:
    server = create_server(
      store,
      args.host,
      args.port,
      poll_interval=args.poll_interval,
      allow_remote=hosted,
      write_token=write_token,
    )
  except OSError as e:
    store.close()
    print(f"waterdropblob: {e}", file=sys.stderr)
    return 1
  port = server.server_address[1]
  display_host = "127.0.0.1" if args.host == "0.0.0.0" else args.host
  url = f"http://{display_host}:{port}/"
  print(f"Database: {store.path}", flush=True)
  print(f"Waterdropblob dashboard: {url}", flush=True)
  if hosted:
    print("Uploads: enabled (Bearer write token required)", flush=True)
  elif not args.no_open:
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
    server.server_close()
    server.observer.stop()
  return 0


def main(argv: list[str] | None = None) -> int:
  args = build_parser().parse_args(argv)
  if args.command == "upload":
    return _upload(args)
  return _run_server(args)


if __name__ == "__main__":
  raise SystemExit(main())
