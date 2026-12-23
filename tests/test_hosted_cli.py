from __future__ import annotations

import json
import os
import queue
import signal
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

import waterdropblob
from waterdropblob._store import Store


SOURCE = str(Path(__file__).resolve().parents[1] / "src")


class HostedCLITests(unittest.TestCase):
  def test_serve_upload_and_single_interrupt(self):
    with tempfile.TemporaryDirectory() as temp:
      root = Path(temp)
      env = os.environ.copy()
      env["PYTHONPATH"] = SOURCE
      env["WATERDROPBLOB_WRITE_TOKEN"] = "cli-secret"
      server = subprocess.Popen(
        [sys.executable, "-m", "waterdropblob", "serve", "--dir", str(root / "hosted"), "--host", "127.0.0.1", "--port", "0"],
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
      )
      try:
        assert server.stdout is not None
        lines: queue.Queue[str] = queue.Queue()

        def read_startup():
          assert server.stdout is not None
          for _ in range(3):
            lines.put(server.stdout.readline())

        reader = threading.Thread(target=read_startup, daemon=True)
        reader.start()
        database = lines.get(timeout=10).strip().split(": ", 1)[1]
        dashboard = lines.get(timeout=10).strip().split(": ", 1)[1]
        uploads = lines.get(timeout=10).strip()
        self.assertIn("Bearer write token required", uploads)
        with urllib.request.urlopen(dashboard + "api/v1/health", timeout=5) as response:
          self.assertEqual(json.load(response), {"ok": True})

        run = waterdropblob.init(id="cli-run", project="public", dir=root / "local")
        run.log({"loss": 1.0}, step=0)
        run.log({"loss": 0.5}, step=1)
        run.finish()
        upload = subprocess.run(
          [sys.executable, "-m", "waterdropblob", "upload", "cli-run", "--remote", dashboard, "--dir", str(root / "local")],
          env=env,
          text=True,
          capture_output=True,
          timeout=20,
          check=False,
        )
        self.assertEqual(upload.returncode, 0, upload.stderr)
        self.assertIn("cli-run", upload.stdout)
        self.assertNotIn("cli-secret", upload.stdout + upload.stderr)
        with Store(Path(database).parent) as store:
          remote = store.get_run("cli-run")
          self.assertEqual(remote["status"], "finished")
          self.assertEqual(remote["last_step"], 1)
          self.assertEqual(remote["latest"]["loss"]["value"], 0.5)

        server.send_signal(signal.SIGINT)
        stdout, stderr = server.communicate(timeout=5)
        self.assertEqual(server.returncode, 0, msg=f"stdout:\n{stdout}\nstderr:\n{stderr}")
      finally:
        if server.poll() is None:
          server.kill()
          server.communicate(timeout=5)


if __name__ == "__main__":
  unittest.main()
