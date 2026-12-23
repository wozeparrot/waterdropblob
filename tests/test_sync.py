from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from waterdropblob._store import Store
from waterdropblob._server import create_server
from waterdropblob._sync import RemoteSyncer, SyncError, upload_run


class Remote:
  def __init__(self, failures: int = 0, status: int = 200):
    self.payloads = []
    self.failures = failures
    self.status = status
    self.lock = threading.Lock()
    remote = self

    class Handler(BaseHTTPRequestHandler):
      def log_message(self, *_):
        return

      def do_POST(self):
        if self.headers.get("Authorization") != "Bearer secret":
          self.send_response(401)
          self.end_headers()
          return
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        payload = json.loads(body)
        with remote.lock:
          remote.payloads.append(payload)
          if remote.failures:
            remote.failures -= 1
            status = 500
          else:
            status = remote.status
        if status >= 400:
          data = json.dumps({"error": "rejected"}).encode()
        else:
          data = json.dumps({"ok": True, "next_revision": payload["next_revision"]}).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
    self.thread.start()
    self.url = f"http://127.0.0.1:{self.server.server_port}"

  def close(self):
    self.server.shutdown()
    self.thread.join(timeout=2)
    self.server.server_close()


class SyncTests(unittest.TestCase):
  def setUp(self):
    self.temporary = tempfile.TemporaryDirectory()
    self.root = self.temporary.name
    self.store = Store(self.root)
    self.run_id = uuid.uuid4().hex
    self.store.create_run(
      run_id=self.run_id,
      project="sync",
      name="live",
      group="workers",
      config={"lr": 0.1},
      tags=["test"],
      notes="sync test",
      created_at=100.0,
    )

  def tearDown(self):
    self.store.close()
    self.temporary.cleanup()

  def test_upload_run_batches_and_repeats(self):
    self.store.write(self.run_id, [(step, {"loss": float(step)}, 100.0 + step) for step in range(600)], finish=True)
    remote = Remote()
    try:
      result = upload_run(self.store, self.run_id, remote.url, "secret")
      self.assertEqual(result["samples"], 600)
      self.assertEqual(len(remote.payloads), 2)
      self.assertEqual(remote.payloads[0]["metrics"][0]["step"], 0)
      self.assertEqual(remote.payloads[-1]["run"]["status"], "finished")
      upload_run(self.store, self.run_id, remote.url, "secret")
      self.assertEqual(len(remote.payloads), 4)
    finally:
      remote.close()

  def test_continuous_sync_finish_and_resume_checkpoint(self):
    remote = Remote()
    syncer = RemoteSyncer(self.root, self.run_id, remote.url, "secret")
    try:
      syncer.start()
      self.store.write(self.run_id, [(0, {"loss": 1}, 101.0), (1, {"loss": 0.5}, 102.0)])
      syncer.notify()
      deadline = time.monotonic() + 3
      while syncer.last_ack_revision < self.store.get_run(self.run_id)["revision"] and time.monotonic() < deadline:
        time.sleep(0.02)
      self.store.write(self.run_id, [], finish=True, finished_at=103.0)
      ack = syncer.finish(timeout=3)
      self.assertEqual(ack, self.store.get_run(self.run_id)["revision"])
      self.assertGreaterEqual(len(remote.payloads), 2)
      self.assertEqual(remote.payloads[-1]["run"]["status"], "finished")

      posts = len(remote.payloads)
      resumed = RemoteSyncer(self.root, self.run_id, remote.url, "secret")
      resumed.start()
      self.assertEqual(resumed.finish(timeout=0.1), ack)
      self.assertEqual(len(remote.payloads), posts)
    finally:
      syncer.close()
      remote.close()

  def test_real_hosted_server_roundtrip(self):
    self.store.write(self.run_id, [(step, {"loss": float(step)}, 100.0 + step) for step in range(600)], finish=True, finished_at=800.0)
    with tempfile.TemporaryDirectory() as remote_root:
      remote_store = Store(remote_root)
      server = create_server(remote_store, port=0, allow_remote=True, write_token="secret", poll_interval=0.05)
      server.observer.start()
      thread = threading.Thread(target=server.serve_forever, daemon=True)
      thread.start()
      url = f"http://127.0.0.1:{server.server_port}"
      syncer = RemoteSyncer(self.root, self.run_id, url, "secret")
      try:
        ack = syncer.finish(timeout=5)
        saved = remote_store.get_run(self.run_id)
        self.assertEqual(ack, saved["revision"])
        self.assertEqual(saved["status"], "finished")
        self.assertEqual(saved["group"], "workers")
        self.assertEqual(saved["config"], {"lr": 0.1})
        self.assertEqual(saved["sample_count"], 600)
        self.assertEqual(saved["last_step"], 599)
        self.assertEqual(remote_store.history(self.run_id, "loss")["total"], 600)
      finally:
        syncer.close()
        server.shutdown()
        thread.join(timeout=2)
        server.observer.close()
        server.server_close()
        remote_store.close()

  def test_transient_remote_failure_is_retried(self):
    remote = Remote(failures=2)
    syncer = RemoteSyncer(self.root, self.run_id, remote.url, "secret")
    try:
      self.store.write(self.run_id, [(0, {"loss": 1}, 101.0)], finish=True, finished_at=102.0)
      syncer.start()
      self.assertEqual(syncer.finish(timeout=5), self.store.get_run(self.run_id)["revision"])
      self.assertGreaterEqual(len(remote.payloads), 3)
    finally:
      syncer.close()
      remote.close()

  def test_fatal_remote_error_surfaces_promptly(self):
    remote = Remote(status=401)
    syncer = RemoteSyncer(self.root, self.run_id, remote.url, "secret")
    try:
      self.store.write(self.run_id, [(0, {"loss": 1}, 101.0)], finish=True, finished_at=102.0)
      syncer.start()
      started = time.monotonic()
      with self.assertRaisesRegex(SyncError, "401"):
        syncer.finish(timeout=10)
      self.assertLess(time.monotonic() - started, 4)
      state = self.store.get_sync_state(self.run_id, remote.url)
      self.assertIn("401", state["last_error"])
    finally:
      syncer.close()
      remote.close()


if __name__ == "__main__":
  unittest.main()
