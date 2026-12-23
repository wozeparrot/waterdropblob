from __future__ import annotations

import io
import tempfile
import threading
import unittest
from pathlib import Path
from contextlib import redirect_stderr
from unittest import mock

import waterdropblob
from waterdropblob._store import Store


class RunAPITests(unittest.TestCase):
  def setUp(self):
    self.temp = tempfile.TemporaryDirectory()
    self.root = Path(self.temp.name)

  def tearDown(self):
    waterdropblob.finish()
    self.temp.cleanup()

  def init(self, **kwargs):
    return waterdropblob.init(dir=self.root, **kwargs)

  def test_module_api_persists_group_config_and_metrics(self):
    run = self.init(project="vision", group="baseline", name="first", config={"lr": 0.1}, tags=["a", "a", "b"], notes="hello")
    self.assertEqual(run.project, "vision")
    self.assertEqual(run.group, "baseline")
    self.assertEqual(run.tags, ("a", "b"))
    waterdropblob.log({"loss": 1.0, "accuracy": 0})
    waterdropblob.log({"loss": 0.5}, step=1)
    waterdropblob.finish()
    waterdropblob.finish()  # No active module run is a harmless no-op.

    store = Store(self.root)
    try:
      saved = store.get_run(run.id)
      self.assertEqual(saved["status"], "finished")
      self.assertEqual(saved["group"], "baseline")
      self.assertEqual(saved["config"], {"lr": 0.1})
      self.assertEqual(saved["last_step"], 1)
      self.assertEqual(saved["latest"]["loss"]["value"], 0.5)
      self.assertEqual(store.history(run.id, "loss")["total"], 2)
    finally:
      store.close()

  def test_run_api_explicit_steps_update_and_finish_is_idempotent(self):
    run = self.init()
    run.log({"a": 1})
    run.log({"b": 2}, step=0)
    run.log({"a": 3}, step=2)
    run.log({"a": 4})
    run.finish()
    run.finish()
    with self.assertRaisesRegex(RuntimeError, "finished"):
      run.log({"a": 5}, step=4)

    store = Store(self.root)
    try:
      self.assertEqual(store.get_run(run.id)["last_step"], 3)
      self.assertEqual([point["step"] for point in store.history(run.id, "a")["points"]], [0, 2, 3])
      self.assertEqual(store.history(run.id, "b")["points"][0]["value"], 2)
    finally:
      store.close()

  def test_second_init_requires_finish(self):
    run = self.init()
    with self.assertRaisesRegex(RuntimeError, "already active"):
      self.init()
    run.finish()
    second = self.init(name="second")
    self.assertNotEqual(run.id, second.id)
    second.finish()

  def test_log_without_active_run_fails(self):
    with self.assertRaisesRegex(RuntimeError, "no active"):
      waterdropblob.log({"loss": 1})

  def test_validation_does_not_consume_steps(self):
    run = self.init()
    invalid = [
      ({"x": True}, None, TypeError),
      ({"x": float("nan")}, None, ValueError),
      ({"x": float("inf")}, None, ValueError),
      ({"x": "1"}, None, TypeError),
      ({"": 1}, None, ValueError),
      ({1: 1}, None, TypeError),
      ({"x": 1}, -1, ValueError),
      ({"x": 1}, 1.5, TypeError),
    ]
    for data, step, error in invalid:
      with self.subTest(data=data, step=step):
        with self.assertRaises(error):
          run.log(data, step=step)
    run.log({"ok": 1})
    run.finish()
    store = Store(self.root)
    try:
      self.assertEqual(store.get_run(run.id)["last_step"], 0)
    finally:
      store.close()

  def test_empty_log_advances_step_without_a_sample(self):
    run = self.init()
    run.log({})
    run.log({"x": 1})
    run.finish()
    store = Store(self.root)
    try:
      saved = store.get_run(run.id)
      self.assertEqual(saved["last_step"], 1)
      self.assertEqual(saved["sample_count"], 1)
    finally:
      store.close()

  def test_explicit_step_cannot_move_backwards(self):
    run = self.init()
    run.log({"x": 1}, step=4)
    with self.assertRaisesRegex(ValueError, "backwards"):
      run.log({"x": 2}, step=3)
    run.log({"x": 5})  # The rejected call did not consume a step.
    run.finish()
    store = Store(self.root)
    try:
      self.assertEqual(store.get_run(run.id)["last_step"], 5)
    finally:
      store.close()

  def test_context_manager_marks_failed(self):
    with self.assertRaisesRegex(ValueError, "training"):
      with self.init() as run:
        run.log({"x": 1})
        raise ValueError("training")
    store = Store(self.root)
    try:
      self.assertEqual(store.get_run(run.id)["status"], "failed")
    finally:
      store.close()

  def test_finish_flushes_concurrent_logging(self):
    run = self.init()
    errors = []

    def worker(worker_id):
      try:
        for index in range(20):
          run.log({"worker": worker_id, "index": index})
      except BaseException as e:  # pragma: no cover - assertion reports thread failures
        errors.append(e)

    threads = [threading.Thread(target=worker, args=(index,)) for index in range(8)]
    for thread in threads:
      thread.start()
    for thread in threads:
      thread.join()
    self.assertEqual(errors, [])
    run.finish()
    store = Store(self.root)
    try:
      saved = store.get_run(run.id)
      self.assertEqual(saved["last_step"], 159)
      self.assertEqual(saved["sample_count"], 320)
      self.assertEqual(saved["status"], "finished")
    finally:
      store.close()

  def test_resume_restores_step_and_original_metadata(self):
    original = self.init(id="resume-me", project="original", name="first", group="g", config={"lr": 0.1}, notes="keep")
    original.log({"x": 1}, step=4)
    original.finish()
    with self.assertRaisesRegex(ValueError, "already exists"):
      self.init(id="resume-me")
    resumed = self.init(id="resume-me", resume="allow", project="ignored", name="ignored")
    self.assertTrue(resumed._resumed)
    self.assertEqual(resumed.project, "original")
    self.assertEqual(resumed.name, "first")
    self.assertEqual(resumed.group, "g")
    self.assertEqual(resumed.config, {"lr": 0.1})
    self.assertEqual(resumed.notes, "keep")
    resumed.log({"x": 2})
    resumed.finish()
    store = Store(self.root)
    try:
      saved = store.get_run("resume-me")
      self.assertEqual(saved["last_step"], 5)
      self.assertEqual(store.history("resume-me", "x")["total"], 2)
    finally:
      store.close()
    with self.assertRaisesRegex(KeyError, "unknown run"):
      self.init(id="missing", resume="must")

  def test_startup_and_finish_logging_include_run_id_and_database(self):
    stream = io.StringIO()
    with redirect_stderr(stream):
      run = self.init(project="logging", group="g")
    startup = stream.getvalue()
    self.assertIn(run.id, startup)
    self.assertIn("started", startup)
    self.assertIn("db=", startup)
    self.assertNotIn("token", startup.lower())
    stream = io.StringIO()
    with redirect_stderr(stream):
      run.finish()
    output = stream.getvalue()
    self.assertIn(run.id, output)
    self.assertIn("finished", output)
    self.assertIn("revision=", output)

  def test_remote_requires_write_token(self):
    with mock.patch.dict("os.environ", {"WATERDROPBLOB_REMOTE": "http://localhost", "WATERDROPBLOB_WRITE_TOKEN": ""}):
      with self.assertRaisesRegex(ValueError, "WRITE_TOKEN"):
        self.init()

  def test_writer_error_is_raised_by_finish(self):
    run = self.init()
    run.log({"x": 1})
    with mock.patch.object(run._store, "write", side_effect=OSError("boom")):
      with self.assertRaisesRegex(RuntimeError, "boom"):
        run.finish()
    with self.assertRaisesRegex(RuntimeError, "boom"):
      run.finish()
    self.assertTrue(run.finished)


if __name__ == "__main__":
  unittest.main()
