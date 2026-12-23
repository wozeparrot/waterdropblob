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
from pathlib import Path
import urllib.parse
import urllib.request

from waterdropblob._store import Store


SOURCE = str(Path(__file__).resolve().parents[1] / "src")


class ProcessIntegrationTests(unittest.TestCase):
  def setUp(self):
    self.temp = tempfile.TemporaryDirectory()
    self.root = Path(self.temp.name)
    self.env = os.environ.copy()
    self.env["PYTHONPATH"] = SOURCE
    self.env["XDG_STATE_HOME"] = str(self.root / "state")
    self.env.pop("WATERDROPBLOB_DIR", None)

  def tearDown(self):
    self.temp.cleanup()

  def child(self, code: str) -> str:
    result = subprocess.run(
      [sys.executable, "-c", code],
      env=self.env,
      text=True,
      capture_output=True,
      timeout=20,
      check=False,
    )
    self.assertEqual(result.returncode, 0, msg=f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}")
    self.assertIn("started", result.stderr)
    self.assertIn("finished", result.stderr)
    return result.stdout.strip()

  def test_xdg_default_and_atexit_flush(self):
    output = self.child(
      "import json, waterdropblob as w\n"
      "run = w.init(project='subprocess', group='exit', config={'ok': True})\n"
      "print(json.dumps({'id': run.id, 'dir': run.dir}), flush=True)\n"
      "[w.log({'loss': 100 - i}) for i in range(100)]\n"
      "# Deliberately rely on the best-effort interpreter-exit finish.\n"
    )
    metadata = json.loads(output.splitlines()[0])
    self.assertEqual(Path(metadata["dir"]), self.root / "state" / "waterdropblob")
    with Store(self.root / "state" / "waterdropblob") as store:
      run = store.get_run(metadata["id"])
      self.assertEqual(run["project"], "subprocess")
      self.assertEqual(run["status"], "finished")
      self.assertEqual(run["last_step"], 99)
      self.assertEqual(run["sample_count"], 100)

  def test_independent_processes_share_one_database(self):
    code = (
      "import waterdropblob as w\n"
      "run = w.init(project='parallel', group='workers')\n"
      "print(run.id, flush=True)\n"
      "[w.log({'value': i}, step=i) for i in range(30)]\n"
      "run.finish()\n"
    )
    processes = [
      subprocess.Popen(
        [sys.executable, "-c", code],
        env=self.env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
      )
      for _ in range(4)
    ]
    try:
      results = [(process, *process.communicate(timeout=25)) for process in processes]
    finally:
      for process in processes:
        if process.poll() is None:
          process.kill()
          process.communicate(timeout=5)
    ids = []
    for process, stdout, stderr in results:
      self.assertEqual(process.returncode, 0, msg=f"stdout:\n{stdout}\nstderr:\n{stderr}")
      self.assertIn("started", stderr)
      self.assertIn("finished", stderr)
      ids.append(stdout.strip())
    with Store(self.root / "state" / "waterdropblob") as store:
      runs = store.list_runs()
      self.assertEqual({run["id"] for run in runs}, set(ids))
      self.assertEqual(len(runs), 4)
      for run in runs:
        self.assertEqual(run["sample_count"], 30)
        self.assertEqual(run["last_step"], 29)
        self.assertEqual(run["status"], "finished")

  def test_cli_ui_starts_and_shuts_down(self):
    process = subprocess.Popen(
      [sys.executable, "-m", "waterdropblob", "ui", "--dir", str(self.root / "cli"), "--port", "0", "--no-open"],
      env=self.env,
      text=True,
      stdout=subprocess.PIPE,
      stderr=subprocess.PIPE,
    )
    try:
      assert process.stdout is not None
      startup_lines: queue.Queue[str] = queue.Queue()

      def read_startup():
        assert process.stdout is not None
        for _ in range(2):
          startup_lines.put(process.stdout.readline())

      reader = threading.Thread(target=read_startup, daemon=True)
      reader.start()
      lines = [startup_lines.get(timeout=10).strip() for _ in range(2)]
      self.assertTrue(lines[0].startswith("Database: "), lines)
      self.assertTrue(lines[1].startswith("Waterdropblob dashboard: "), lines)
      url = lines[1].split(": ", 1)[1]
      parsed = urllib.parse.urlsplit(url)
      self.assertEqual(parsed.query, "")
      health_url = f"{parsed.scheme}://{parsed.netloc}/api/v1/health"
      with urllib.request.urlopen(health_url, timeout=5) as response:
        self.assertEqual(response.status, 200)
        self.assertEqual(json.load(response), {"ok": True})
      with urllib.request.urlopen(f"{parsed.scheme}://{parsed.netloc}/api/v1/events?after=0", timeout=5) as events:
        self.assertIn(b": connected", events.readline())
        process.send_signal(signal.SIGINT)  # One interrupt must be enough with an open SSE stream.
        stdout, stderr = process.communicate(timeout=5)
        self.assertEqual(events.read().strip(), b"")
      self.assertEqual(process.returncode, 0, msg=f"stdout:\n{stdout}\nstderr:\n{stderr}")
      self.assertEqual(stderr, "")
    finally:
      if process.poll() is None:
        process.kill()
        process.communicate(timeout=5)

if __name__ == "__main__":
  unittest.main()
