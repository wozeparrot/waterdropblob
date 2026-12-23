"""Stdlib-only local HTTP and server-sent-events dashboard server."""
from __future__ import annotations

import json
import mimetypes
import queue
import secrets
import sys
import threading
from collections import deque
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast
from urllib.parse import parse_qs, unquote, urlsplit

from ._store import RevisionConflict, Store

Json = dict[str, Any]


@dataclass(frozen=True)
class HubEvent:
  revision: int
  name: str
  data: Json


class EventHub:
  """Small in-process fanout hub with bounded replay and slow-client resets."""

  def __init__(self, *, replay_size: int = 256, subscriber_size: int = 64):
    self._revision = 0
    self._events: deque[HubEvent] = deque(maxlen=replay_size)
    self._subscribers: set[queue.Queue[HubEvent]] = set()
    self._subscriber_size = subscriber_size
    self._lock = threading.Lock()

  @property
  def revision(self) -> int:
    with self._lock:
      return self._revision

  def publish(self, name: str, data: Json) -> HubEvent:
    with self._lock:
      self._revision += 1
      event = HubEvent(self._revision, name, {"revision": self._revision, **data})
      self._events.append(event)
      for subscriber in self._subscribers:
        self._offer(subscriber, event)
      return event

  def _offer(self, subscriber: queue.Queue[HubEvent], event: HubEvent) -> None:
    try:
      subscriber.put_nowait(event)
      return
    except queue.Full:
      pass
    try:
      while True:
        subscriber.get_nowait()
    except queue.Empty:
      pass
    subscriber.put_nowait(HubEvent(self._revision, "reset", {"revision": self._revision}))

  def subscribe(self, after: int) -> tuple[list[HubEvent], queue.Queue[HubEvent]]:
    subscriber: queue.Queue[HubEvent] = queue.Queue(maxsize=self._subscriber_size)
    with self._lock:
      after = min(max(after, 0), self._revision)
      available = [event for event in self._events if event.revision > after]
      missing = self._revision - after
      backlog = available if missing <= len(available) else [HubEvent(self._revision, "reset", {"revision": self._revision})]
      self._subscribers.add(subscriber)
      return backlog, subscriber

  def unsubscribe(self, subscriber: queue.Queue[HubEvent]) -> None:
    with self._lock:
      self._subscribers.discard(subscriber)


class Observer:
  """Poll SQLite for external writer changes and publish run-list snapshots."""

  def __init__(self, store: Store, *, poll_interval: float = 0.5):
    self.store = store
    self.hub = EventHub()
    self.poll_interval = max(0.05, poll_interval)
    self._runs = store.list_runs()
    self._lock = threading.Lock()
    self._stop = threading.Event()
    self._thread: threading.Thread | None = None
    self.last_error = ""

  def snapshot(self) -> Json:
    with self._lock:
      return {"revision": self.hub.revision, "runs": self._runs, "database": str(self.store.path)}

  def poll_once(self) -> bool:
    runs = self.store.list_runs()
    with self._lock:
      if runs == self._runs:
        return False
      self._runs = runs
      self.hub.publish("runs", {"runs": runs})
      self.last_error = ""
      return True

  def start(self) -> None:
    with self._lock:
      if self._thread is not None:
        return
      self._stop.clear()
      self._thread = threading.Thread(target=self._run, name="waterdropblob-observer", daemon=True)
      self._thread.start()

  def _run(self) -> None:
    while not self._stop.wait(self.poll_interval):
      try:
        self.poll_once()
      except Exception as exc:  # Keep observing across transient SQLite states.
        self.last_error = f"{type(exc).__name__}: {exc}"
        print(f"waterdropblob observer: {self.last_error}", file=sys.stderr)

  def stop(self) -> None:
    """Signal the daemon observer without waiting for an in-flight query."""
    self._stop.set()

  def close(self) -> None:
    self.stop()
    thread = self._thread
    if thread is not None:
      thread.join(timeout=2)
      self._thread = None


class WaterdropHTTPServer(ThreadingHTTPServer):
  daemon_threads = True
  allow_reuse_address = True

  def __init__(
    self,
    server_address: tuple[str, int],
    handler: type[BaseHTTPRequestHandler],
    *,
    observer: Observer,
    allow_remote: bool = False,
    write_token: str | None = None,
  ):
    self.observer = observer
    self.allow_remote = allow_remote
    self.write_token = write_token
    super().__init__(server_address, handler)


def _json_bytes(value: Any) -> bytes:
  return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")


def _sse_bytes(event: HubEvent) -> bytes:
  return f"id: {event.revision}\nevent: {event.name}\n".encode("ascii") + b"data: " + _json_bytes(event.data) + b"\n\n"


def make_handler(static_dir: Path) -> type[BaseHTTPRequestHandler]:
  static_root = static_dir.resolve()

  class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    @property
    def app(self) -> WaterdropHTTPServer:
      return cast(WaterdropHTTPServer, self.server)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - stdlib override
      return  # Keep the local UI quiet.

    def _public_request_allowed(self) -> bool:
      return self.app.allow_remote or (self._host_allowed() and self._origin_allowed())

    def _host_allowed(self) -> bool:
      return self.headers.get("Host", "") in {f"127.0.0.1:{self.app.server_port}", f"localhost:{self.app.server_port}"}

    def _origin_allowed(self) -> bool:
      origin = self.headers.get("Origin")
      if not origin:
        return True
      return origin in {f"http://127.0.0.1:{self.app.server_port}", f"http://localhost:{self.app.server_port}"}

    def _send(self, status: int, body: bytes, content_type: str) -> None:
      self.send_response(status)
      self.send_header("Content-Type", content_type)
      self.send_header("Content-Length", str(len(body)))
      self.send_header("Cache-Control", "no-store")
      self.send_header("X-Content-Type-Options", "nosniff")
      self.send_header("X-Frame-Options", "DENY")
      self.send_header("Referrer-Policy", "no-referrer")
      self.end_headers()
      self.wfile.write(body)

    def _json(self, value: Any, status: int = 200) -> None:
      self._send(status, _json_bytes(value), "application/json; charset=utf-8")

    def _static(self, name: str) -> None:
      path = (static_root / name).resolve()
      if not path.is_relative_to(static_root) or not path.is_file():
        self._send(404, b"not found\n", "text/plain; charset=utf-8")
        return
      content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
      if content_type.startswith("text/") or path.suffix in {".js", ".css", ".html"}:
        content_type += "; charset=utf-8"
      self._send(200, path.read_bytes(), content_type)

    def _events(self, query: dict[str, list[str]]) -> None:
      try:
        after = int(query.get("after", ["0"])[0])
        if after < 0:
          raise ValueError
      except ValueError:
        self._json({"error": "after must be a non-negative integer"}, 400)
        return
      backlog, subscriber = self.app.observer.hub.subscribe(after)
      try:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.close_connection = True
        self.wfile.write(b": connected\n\n")
        self.wfile.flush()
        for event in backlog:
          self.wfile.write(_sse_bytes(event))
          self.wfile.flush()
        while True:
          try:
            event = subscriber.get(timeout=15)
          except queue.Empty:
            self.wfile.write(b": keepalive\n\n")
            self.wfile.flush()
            continue
          self.wfile.write(_sse_bytes(event))
          self.wfile.flush()
      except (BrokenPipeError, ConnectionResetError, OSError):
        pass
      finally:
        self.app.observer.hub.unsubscribe(subscriber)

    def do_GET(self) -> None:
      parsed = urlsplit(self.path)
      query = parse_qs(parsed.query, keep_blank_values=True)
      if not self._public_request_allowed():
        self._send(403, b"forbidden\n", "text/plain; charset=utf-8")
        return
      if parsed.path == "/":
        self._static("index.html")
        return
      if parsed.path == "/api/v1/health":
        self._json({"ok": True})
        return
      if parsed.path == "/api/v1/snapshot":
        self._json(self.app.observer.snapshot())
        return
      if parsed.path == "/api/v1/run":
        run_id = query.get("id", [""])[0]
        try:
          self._json(self.app.observer.store.get_run(run_id))
        except KeyError:
          self._json({"error": "unknown run"}, 404)
        return
      if parsed.path == "/api/v1/charts":
        raw_ids = query.get("runs", [""])[0]
        run_ids = [run_id for run_id in raw_ids.split(",") if run_id]
        try:
          max_points = int(query.get("max_points", ["1000"])[0])
          if not 2 <= max_points <= 10_000:
            raise ValueError
          raw_known = json.loads(query.get("known", ["{}"])[0])
          if not isinstance(raw_known, dict):
            raise ValueError
          known: dict[str, int] = {}
          for run_id, revision in raw_known.items():
            if not isinstance(run_id, str) or isinstance(revision, bool) or not isinstance(revision, int) or revision < 0:
              raise ValueError
            known[run_id] = revision
        except (ValueError, json.JSONDecodeError):
          self._json({"error": "runs/max_points/known are invalid"}, 400)
          return
        try:
          self._json(
            self.app.observer.store.chart_data(
              run_ids,
              max_points=max_points,
              known_revisions=known,
              metrics=query.get("metric", []) or None,
            )
          )
        except KeyError:
          self._json({"error": "unknown run"}, 404)
        return
      if parsed.path == "/api/v1/history":
        run_id = query.get("run", [""])[0]
        metric = query.get("metric", [""])[0]
        try:
          max_points = int(query.get("max_points", ["1000"])[0])
          if not 2 <= max_points <= 10_000:
            raise ValueError
        except ValueError:
          self._json({"error": "max_points must be an integer between 2 and 10000"}, 400)
          return
        try:
          self._json(self.app.observer.store.history(run_id, metric, max_points=max_points))
        except KeyError:
          self._json({"error": "unknown run or metric"}, 404)
        return
      if parsed.path == "/api/v1/events":
        self._events(query)
        return
      if parsed.path.startswith("/static/"):
        self._static(unquote(parsed.path[len("/static/") :]))
        return
      self._send(404, b"not found\n", "text/plain; charset=utf-8")

    def do_POST(self) -> None:
      parsed = urlsplit(self.path)
      parts = parsed.path.split("/")
      if not self._public_request_allowed():
        self._send(403, b"forbidden\n", "text/plain; charset=utf-8")
        return
      if len(parts) != 6 or parts[1] != "api" or parts[2] != "v1" or parts[3] != "runs" or parts[5] != "batches" or not self.app.write_token:
        self._json({"error": "this dashboard is read-only"}, 405)
        return
      run_id = unquote(parts[4])
      authorization = self.headers.get("Authorization", "")
      if not authorization:
        self._json({"error": "a bearer token is required"}, 401)
        return
      if not secrets.compare_digest(authorization, f"Bearer {self.app.write_token}"):
        self._json({"error": "invalid write token"}, 403)
        return
      if self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower() != "application/json":
        self._json({"error": "Content-Type must be application/json"}, 415)
        return
      try:
        length = int(self.headers.get("Content-Length", "-1"))
        if length < 0:
          self._json({"error": "Content-Length is required"}, 411)
          return
        if length > 32 * 1024 * 1024:
          self._json({"error": "request body is too large"}, 413)
          return
        raw = self.rfile.read(length)
        if len(raw) != length:
          raise ValueError("incomplete request body")
        payload = json.loads(raw.decode("utf-8"))
        if not isinstance(payload, dict) or not isinstance(payload.get("run"), dict) or payload["run"].get("id") != run_id:
          raise ValueError("run id in URL and payload must match")
        result = self.app.observer.store.import_batch(run_id, payload)
      except RevisionConflict as e:
        self._json({"error": str(e)}, 409)
        return
      except (ValueError, KeyError, UnicodeDecodeError, json.JSONDecodeError) as e:
        self._json({"error": str(e)}, 400)
        return
      self._json(result)

  return Handler


def create_server(
  store: Store,
  host: str = "127.0.0.1",
  port: int = 8000,
  poll_interval: float = 0.5,
  allow_remote: bool = False,
  write_token: str | None = None,
) -> WaterdropHTTPServer:
  observer = Observer(store, poll_interval=poll_interval)
  static_dir = Path(__file__).with_name("_static")
  return WaterdropHTTPServer(
    (host, port),
    make_handler(static_dir),
    observer=observer,
    allow_remote=allow_remote,
    write_token=write_token,
  )
