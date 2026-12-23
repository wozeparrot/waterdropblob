# pyright: reportUninitializedInstanceVariable=false
from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import urllib.parse
from email.message import Message
from http import HTTPStatus

from unittest import mock
from waterdropblob._server import EventHub, WaterdropHTTPServer, create_server
from waterdropblob._store import Store


class EventHubTests(unittest.TestCase):
  def test_replay_and_future_cursor(self) -> None:
    hub = EventHub()
    first = hub.publish("runs", {"runs": [{"id": "one"}]})
    backlog, subscriber = hub.subscribe(0)
    self.assertEqual([event.revision for event in backlog], [first.revision])
    hub.unsubscribe(subscriber)
    backlog, subscriber = hub.subscribe(999)
    self.assertEqual(backlog, [])
    hub.unsubscribe(subscriber)


class ServerTests(unittest.TestCase):
  temp: tempfile.TemporaryDirectory[str]
  store: Store
  run_id: str
  server: WaterdropHTTPServer
  thread: threading.Thread
  base: str

  def setUp(self) -> None:
    self.temp = tempfile.TemporaryDirectory()
    self.store = Store(self.temp.name)
    self.run_id = "11111111-1111-4111-8111-111111111111"
    self.store.create_run(
      run_id=self.run_id,
      project="demo",
      name="baseline",
      group="optimizers",
      config={"lr": 0.1},
      tags=["test"],
      notes="integration",
      created_at=time.time(),
    )
    self.store.write(self.run_id, [(0, {"loss": 1.0, "accuracy": 0.25}, time.time())])
    self.server = create_server(self.store, port=0, poll_interval=0.05)
    self.server.observer.start()
    self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
    self.thread.start()
    self.base = f"http://127.0.0.1:{self.server.server_port}"

  def tearDown(self) -> None:
    self.server.shutdown()
    self.thread.join(timeout=2)
    self.server.observer.close()
    self.server.server_close()
    self.store.close()
    self.temp.cleanup()

  def request(self, path: str, *, headers: dict[str, str] | None = None) -> tuple[int, bytes, Message]:
    request = urllib.request.Request(self.base + path, headers=headers or {})
    try:
      with urllib.request.urlopen(request, timeout=3) as response:
        return response.status, response.read(), response.headers
    except urllib.error.HTTPError as exc:
      try:
        return exc.code, exc.read(), exc.headers
      finally:
        exc.close()

  def test_snapshot_is_open_on_loopback(self) -> None:
    status, body, _ = self.request("/api/v1/snapshot")
    self.assertEqual(status, HTTPStatus.OK)
    snapshot = json.loads(body)
    self.assertEqual(snapshot["database"], str(self.store.path))
    self.assertEqual(snapshot["runs"][0]["id"], self.run_id)
    self.assertEqual(snapshot["runs"][0]["group"], "optimizers")
    self.assertEqual(snapshot["runs"][0]["last_step"], 0)

  def test_run_history_and_validation(self) -> None:
    status, body, _ = self.request(f"/api/v1/run?id={self.run_id}")
    self.assertEqual(status, HTTPStatus.OK)
    run = json.loads(body)
    self.assertEqual(run["config"], {"lr": 0.1})
    self.assertEqual(run["latest"]["loss"]["value"], 1.0)
    status, body, _ = self.request(f"/api/v1/history?run={self.run_id}&metric=loss")
    self.assertEqual(status, HTTPStatus.OK)
    history = json.loads(body)
    self.assertEqual(history["points"][0]["value"], 1.0)
    self.assertFalse(history["downsampled"])
    status, _, _ = self.request(f"/api/v1/history?run={self.run_id}&metric=loss&max_points=no")
    self.assertEqual(status, HTTPStatus.BAD_REQUEST)
    status, _, _ = self.request("/api/v1/run?id=missing")
    self.assertEqual(status, HTTPStatus.NOT_FOUND)

  def test_chart_batch_endpoint(self) -> None:
    status, body, _ = self.request(f"/api/v1/charts?runs={self.run_id}&max_points=1000&known=%7B%7D")
    self.assertEqual(status, HTTPStatus.OK)
    payload = json.loads(body)
    self.assertEqual(payload["runs"][0]["id"], self.run_id)
    self.assertEqual(payload["histories"][self.run_id]["loss"]["points"][0]["value"], 1.0)
    status, body, _ = self.request(f"/api/v1/charts?runs={self.run_id}&metric=loss")
    self.assertEqual(status, HTTPStatus.OK)
    self.assertEqual(set(json.loads(body)["histories"][self.run_id]), {"loss"})
    known = urllib.parse.quote(json.dumps({self.run_id: payload["runs"][0]["revision"]}))
    status, body, _ = self.request(f"/api/v1/charts?runs={self.run_id}&known={known}")
    self.assertEqual(status, HTTPStatus.OK)
    self.assertEqual(json.loads(body)["histories"], {})
    status, _, _ = self.request(f"/api/v1/charts?runs={self.run_id}&known=not-json")
    self.assertEqual(status, HTTPStatus.BAD_REQUEST)

  def enable_hosting(self) -> None:
    self.server.shutdown()
    self.thread.join(timeout=2)
    self.server.observer.close()
    self.server.server_close()
    self.server = create_server(self.store, port=0, poll_interval=0.05, allow_remote=True, write_token="secret")
    self.server.observer.start()
    self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
    self.thread.start()
    self.base = f"http://127.0.0.1:{self.server.server_port}"

  def post(self, path: str, payload: object, token: str | None = None, content_type: str = "application/json") -> tuple[int, bytes, Message]:
    headers = {"Content-Type": content_type}
    if token is not None:
      headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(
      self.base + path,
      data=json.dumps(payload).encode(),
      headers=headers,
      method="POST",
    )
    try:
      with urllib.request.urlopen(request, timeout=3) as response:
        return response.status, response.read(), response.headers
    except urllib.error.HTTPError as e:
      try:
        return e.code, e.read(), e.headers
      finally:
        e.close()

  def test_local_post_is_read_only(self) -> None:
    status, _, _ = self.post(f"/api/v1/runs/{self.run_id}/batches", {"run": {"id": self.run_id}}, "secret")
    self.assertEqual(status, HTTPStatus.METHOD_NOT_ALLOWED)

  def test_hosted_upload_auth_and_public_reads(self) -> None:
    self.enable_hosting()
    imported = {"ok": True, "run_id": self.run_id, "received": 0, "revision": 2, "next_revision": 2}
    payload = {"run": {"id": self.run_id}, "metrics": [], "next_revision": 2}
    status, _, _ = self.post(f"/api/v1/runs/{self.run_id}/batches", payload)
    self.assertEqual(status, HTTPStatus.UNAUTHORIZED)
    status, _, _ = self.post(f"/api/v1/runs/{self.run_id}/batches", payload, "wrong")
    self.assertEqual(status, HTTPStatus.FORBIDDEN)
    with mock.patch.object(self.store, "import_batch", return_value=imported) as import_batch:
      status, body, _ = self.post(f"/api/v1/runs/{self.run_id}/batches", payload, "secret")
      self.assertEqual(status, HTTPStatus.OK)
      self.assertEqual(json.loads(body), imported)
      import_batch.assert_called_once_with(self.run_id, payload)
    status, _, _ = self.request("/api/v1/health", headers={"Host": "public.example", "Origin": "https://public.example"})
    self.assertEqual(status, HTTPStatus.OK)

  def test_hosted_upload_validation_and_conflict(self) -> None:
    self.enable_hosting()
    status, _, _ = self.post(f"/api/v1/runs/{self.run_id}/batches", {"run": {"id": self.run_id}}, "secret", "text/plain")
    self.assertEqual(status, HTTPStatus.UNSUPPORTED_MEDIA_TYPE)
    status, _, _ = self.post(f"/api/v1/runs/{self.run_id}/batches", {"run": {"id": "other"}}, "secret")
    self.assertEqual(status, HTTPStatus.BAD_REQUEST)
    from waterdropblob._store import RevisionConflict
    with mock.patch.object(self.store, "import_batch", side_effect=RevisionConflict("revision conflict")):
      status, _, _ = self.post(f"/api/v1/runs/{self.run_id}/batches", {"run": {"id": self.run_id}}, "secret")
      self.assertEqual(status, HTTPStatus.CONFLICT)

  def test_host_origin_and_static_containment(self) -> None:
    status, body, headers = self.request("/")
    self.assertEqual(status, HTTPStatus.OK)
    self.assertIn(b"waterdropblob", body.lower())
    self.assertIsNone(headers.get("Set-Cookie"))
    status, _, _ = self.request("/api/v1/health")
    self.assertEqual(status, HTTPStatus.OK)
    status, _, _ = self.request("/api/v1/health", headers={"Origin": "https://example.com"})
    self.assertEqual(status, HTTPStatus.FORBIDDEN)
    status, _, _ = self.request("/api/v1/health", headers={"Host": "example.com"})
    self.assertEqual(status, HTTPStatus.FORBIDDEN)
    status, _, _ = self.request("/static/%2e%2e/_store.py")
    self.assertIn(status, {HTTPStatus.NOT_FOUND, HTTPStatus.FORBIDDEN})

  def test_live_sse_update(self) -> None:
    path = "/api/v1/events?after=0"
    with urllib.request.urlopen(self.base + path, timeout=4) as response:
      self.assertEqual(response.status, HTTPStatus.OK)
      self.assertIn(b": connected", response.readline())
      response.readline()
      self.store.write(self.run_id, [(1, {"loss": 0.5}, time.time())])
      lines: list[bytes] = []
      deadline = time.monotonic() + 3
      while time.monotonic() < deadline:
        line = response.readline()
        lines.append(line)
        if line.startswith(b"data: ") and b'"runs"' in line:
          payload = json.loads(line[6:])
          self.assertEqual(payload["runs"][0]["last_step"], 1)
          return
      self.fail(f"did not receive runs event: {lines!r}")


if __name__ == "__main__":
  unittest.main()
