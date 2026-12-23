from __future__ import annotations

import io
import os
import socket
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr
from unittest import mock

import waterdropblob
from waterdropblob._server import create_server
from waterdropblob._store import Store
from waterdropblob._sync import SyncError


class RemoteSyncTests(unittest.TestCase):
  def setUp(self):
    self.temp = tempfile.TemporaryDirectory()
    self.local_root = self.temp.name + "/local"
    self.remote_root = self.temp.name + "/remote"
    self.remote_store = Store(self.remote_root)
    self.token = "secret-token"
    self.servers = []

  def tearDown(self):
    try:
      waterdropblob.finish()
    except BaseException:
      pass
    for server in self.servers:
      server.shutdown()
      server.observer.close()
      server.server_close()
    self.remote_store.close()
    self.temp.cleanup()

  def start_server(self, port=0) -> str:
    server = create_server(
      self.remote_store,
      host="127.0.0.1",
      port=port,
      allow_remote=True,
      write_token=self.token,
      poll_interval=0.05,
    )
    server.observer.start()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    self.servers.append(server)
    return f"http://127.0.0.1:{server.server_port}"

  def wait_for(self, predicate, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
      try:
        if predicate():
          return
      except KeyError:
        pass  # The initial run metadata may not have arrived yet.
      time.sleep(0.05)
    self.fail("condition was not met before timeout")

  def test_continuous_sync_and_finish_logging(self):
    url = self.start_server()
    stream = io.StringIO()
    with mock.patch.dict(os.environ, {"WATERDROPBLOB_WRITE_TOKEN": self.token}):
      with redirect_stderr(stream):
        run = waterdropblob.init(id="remote-run", project="public", group="live", dir=self.local_root, remote=url, sync_timeout=5)
        run.log({"loss": 1.0}, step=0)
        run.log({"loss": 0.5}, step=1)
        self.wait_for(lambda: self.remote_store.get_run(run.id)["last_step"] == 1)
        self.assertEqual(self.remote_store.get_run(run.id)["status"], "running")
        run.log({"loss": 0.25}, step=2)
        run.finish()
    remote = self.remote_store.get_run(run.id)
    self.assertEqual(remote["status"], "finished")
    self.assertEqual(remote["last_step"], 2)
    self.assertEqual(remote["latest"]["loss"]["value"], 0.25)
    local = Store(self.local_root)
    try:
      state = local.get_sync_state(run.id, url)
      self.assertEqual(state["last_ack_revision"], remote["revision"])
      self.assertEqual(state["last_error"], "")
    finally:
      local.close()
    output = stream.getvalue()
    self.assertIn(run.id, output)
    self.assertIn("syncing to", output)
    self.assertIn("synced revision", output)
    self.assertNotIn(self.token, output)

  def test_offline_finish_can_resume_sync(self):
    with socket.socket() as sock:
      sock.bind(("127.0.0.1", 0))
      port = sock.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    with mock.patch.dict(os.environ, {"WATERDROPBLOB_WRITE_TOKEN": self.token}):
      run = waterdropblob.init(id="offline-run", project="public", dir=self.local_root, remote=url, sync_timeout=0.2)
      run.log({"loss": 1.0}, step=0)
      with self.assertRaises(SyncError):
        run.finish()
      self.assertTrue(run.finished)
      self.start_server(port)
      resumed = waterdropblob.init(id="offline-run", resume="allow", dir=self.local_root, remote=url, sync_timeout=5)
      resumed.log({"loss": 0.5}, step=1)
      resumed.finish()
    remote = self.remote_store.get_run("offline-run")
    self.assertEqual(remote["status"], "finished")
    self.assertEqual(remote["last_step"], 1)
    self.assertEqual(self.remote_store.history("offline-run", "loss")["total"], 2)


if __name__ == "__main__":
  unittest.main()
