# pyright: reportUninitializedInstanceVariable=false
from __future__ import annotations
import copy

import os
import sqlite3
import tempfile
import threading
import unittest
import uuid
from pathlib import Path
from typing import Any
from unittest.mock import patch

from waterdropblob._store import RevisionConflict, Store


class StoreTest(unittest.TestCase):
  temporary: tempfile.TemporaryDirectory[str]
  root: Path
  store: Store
  run_id: str
  def setUp(self) -> None:
    self.temporary = tempfile.TemporaryDirectory()
    self.root = Path(self.temporary.name)
    self.store = Store(self.root)
    self.run_id = uuid.uuid4().hex

  def tearDown(self) -> None:
    self.store.close()
    self.temporary.cleanup()

  def create(self, **overrides: Any) -> dict[str, Any]:
    arguments: dict[str, Any] = {
      "run_id": self.run_id,
      "project": "vision",
      "name": "baseline",
      "group": "resnet",
      "config": {"lr": 0.001, "nested": {"epochs": 2}},
      "tags": ["local", "test"],
      "notes": "test run",
      "created_at": 100.0,
    }
    arguments.update(overrides)
    return self.store.create_run(**arguments)

  def test_simultaneous_store_initialization(self) -> None:
    root = self.root / "initialization-race"
    barrier = threading.Barrier(8)
    stores: list[Store | None] = [None] * 8
    errors: list[BaseException] = []

    def open_store(index: int) -> None:
      try:
        barrier.wait(timeout=10)
        stores[index] = Store(root)
      except BaseException as e:
        errors.append(e)

    threads = [threading.Thread(target=open_store, args=(index,)) for index in range(8)]
    for thread in threads:
      thread.start()
    for thread in threads:
      thread.join(timeout=20)
    try:
      self.assertEqual(errors, [])
      self.assertTrue(all(store is not None for store in stores))
      for store in stores:
        assert store is not None
        self.assertEqual(store.list_runs(), [])
    finally:
      for store in stores:
        if store is not None:
          store.close()

  def test_default_and_explicit_paths(self) -> None:
    with tempfile.TemporaryDirectory() as state, patch.dict(os.environ, {"XDG_STATE_HOME": state}, clear=False):
      with patch.dict(os.environ, {"WATERDROPBLOB_DIR": ""}, clear=False):
        with Store() as store:
          self.assertEqual(store.path, Path(state).resolve() / "waterdropblob" / "waterdropblob.sqlite3")
      override = self.root / "elsewhere"
      with patch.dict(os.environ, {"WATERDROPBLOB_DIR": str(override)}, clear=False):
        with Store() as store:
          self.assertEqual(store.root, override.resolve())
          self.assertTrue(store.path.is_file())
    with patch.dict(os.environ, {"XDG_STATE_HOME": "", "WATERDROPBLOB_DIR": "", "HOME": str(self.root)}, clear=False):
      with Store() as store:
        self.assertEqual(store.path, self.root.resolve() / ".local" / "state" / "waterdropblob" / "waterdropblob.sqlite3")

  def test_create_list_and_detail(self) -> None:
    created = self.create()
    self.assertEqual(created["id"], self.run_id)
    self.assertEqual(created["group"], "resnet")
    self.assertEqual(created["status"], "running")
    self.assertEqual(created["revision"], 1)
    self.assertEqual(created["last_step"], -1)
    self.assertEqual(created["config"]["nested"], {"epochs": 2})
    self.assertEqual(created["tags"], ["local", "test"])
    self.assertEqual(created["notes"], "test run")
    self.assertEqual(created["metrics"], [])
    self.assertEqual(created["latest"], {})

    summaries = self.store.list_runs()
    self.assertEqual(len(summaries), 1)
    self.assertEqual(summaries[0]["project"], "vision")
    self.assertNotIn("config", summaries[0])
    self.assertNotIn("notes", summaries[0])
    self.assertEqual(self.store.get_run(self.run_id, include_details=False), summaries[0])
    with self.assertRaises(KeyError):
      self.store.get_run("missing")

  def test_write_upsert_latest_and_finish(self) -> None:
    self.create()
    self.store.write(self.run_id, [(0, {"loss": 2, "accuracy": 0.1}, 101.0)])
    self.store.write(self.run_id, [(1, {"loss": 1}, 102.0)])
    run = self.store.get_run(self.run_id)
    self.assertEqual(run["revision"], 3)
    self.assertEqual(run["last_step"], 1)
    self.assertEqual(run["sample_count"], 3)
    self.assertEqual(run["metric_count"], 2)
    self.assertEqual(run["latest"]["loss"], {"value": 1.0, "step": 1, "logged_at": 102.0})

    self.store.write(self.run_id, [(1, {"loss": 0.75}, 103.0)])
    run = self.store.get_run(self.run_id)
    self.assertEqual(run["revision"], 4)
    self.assertEqual(run["sample_count"], 3)
    self.assertEqual(run["latest"]["loss"]["value"], 0.75)

    self.store.write(self.run_id, [], finish=True, finished_at=104.0)
    run = self.store.get_run(self.run_id)
    self.assertEqual(run["status"], "finished")
    self.assertEqual(run["revision"], 5)
    self.assertEqual(run["finished_at"], 104.0)
    # Store-level finish is idempotent, but additional history is not.
    self.store.write(self.run_id, [], finish=True, finished_at=105.0)
    self.assertEqual(self.store.get_run(self.run_id)["finished_at"], 104.0)
    with self.assertRaises(RuntimeError):
      self.store.write(self.run_id, [(2, {"loss": 0.5}, 106.0)])

  def test_empty_entries_advance_steps_without_samples(self) -> None:
    self.create()
    self.store.write(self.run_id, [(0, {}, 101.0), (1, {"loss": 1}, 102.0), (2, {}, 103.0)])
    run = self.store.get_run(self.run_id)
    self.assertEqual(run["revision"], 4)
    self.assertEqual(run["last_step"], 2)
    self.assertEqual(run["sample_count"], 1)
    self.assertEqual(run["updated_at"], 103.0)

  def test_failed_exit_status(self) -> None:
    self.create()
    self.store.write(self.run_id, [], finish=True, exit_code=2, finished_at=101.0)
    self.assertEqual(self.store.get_run(self.run_id)["status"], "failed")

  def test_persistence_and_wal(self) -> None:
    self.create()
    self.store.write(self.run_id, [(0, {"loss": 1}, 101.0)])
    self.store.close()
    self.store = Store(self.root)
    self.assertEqual(self.store.get_run(self.run_id)["latest"]["loss"]["value"], 1.0)
    connection = sqlite3.connect(self.store.path)
    journal = connection.execute("PRAGMA journal_mode").fetchone()[0]
    connection.close()
    self.assertEqual(journal, "wal")

  def test_history_downsampling_preserves_endpoints(self) -> None:
    self.create()
    self.store.write(self.run_id, [(step, {"loss": 25 - step}, 100.0 + step) for step in range(25)])
    result = self.store.history(self.run_id, "loss", max_points=7)
    self.assertEqual(result["total"], 25)
    self.assertTrue(result["downsampled"])
    self.assertEqual(len(result["points"]), 7)
    self.assertEqual(result["points"][0]["step"], 0)
    self.assertEqual(result["points"][-1]["step"], 24)
    self.assertEqual([point["step"] for point in result["points"]], sorted(point["step"] for point in result["points"]))

    full = self.store.history(self.run_id, "loss", max_points=25)
    self.assertFalse(full["downsampled"])
    self.assertEqual(len(full["points"]), 25)
    one = self.store.history(self.run_id, "loss", max_points=1)
    self.assertEqual([point["step"] for point in one["points"]], [24])
    missing = self.store.history(self.run_id, "unknown")
    self.assertEqual(missing["points"], [])
    self.assertEqual(missing["total"], 0)

  def test_downsampling_stays_capped_at_awkward_sizes(self) -> None:
    self.create()
    self.store.write(self.run_id, [(step, {"loss": step}, 100.0 + step) for step in range(100)])
    for maximum in (2, 3, 7, 50, 51):
      with self.subTest(maximum=maximum):
        result = self.store.history(self.run_id, "loss", max_points=maximum)
        self.assertLessEqual(len(result["points"]), maximum)
        self.assertEqual(result["points"][0]["step"], 0)
        self.assertEqual(result["points"][-1]["step"], 99)
        self.assertEqual([point["step"] for point in result["points"]], sorted(point["step"] for point in result["points"]))

  def test_chart_data_returns_only_stale_histories(self) -> None:
    other_id = "other-run"
    self.create()
    self.create(run_id=other_id, name="other")
    self.store.write(self.run_id, [(0, {"loss": 1, "accuracy": 0.1}, 100.0), (1, {"loss": 0.5, "accuracy": 0.2}, 101.0)])
    self.store.write(other_id, [(0, {"loss": 2}, 100.0)])

    payload = self.store.chart_data([self.run_id, other_id])
    self.assertEqual([run["id"] for run in payload["runs"]], [self.run_id, other_id])
    self.assertEqual(payload["histories"][self.run_id]["loss"]["total"], 2)
    self.assertEqual(payload["histories"][other_id]["loss"]["total"], 1)
    subset = self.store.chart_data([self.run_id], metrics=["loss"])
    self.assertEqual(set(subset["histories"][self.run_id]), {"loss"})
    revisions = {run["id"]: run["revision"] for run in payload["runs"]}
    cached = self.store.chart_data([self.run_id, other_id], known_revisions=revisions)
    self.assertEqual(cached["histories"], {})

    # Cached results cannot be mutated by callers.
    first = self.store.history(self.run_id, "loss")
    first["points"][0]["value"] = 999
    self.assertEqual(self.store.history(self.run_id, "loss")["points"][0]["value"], 1)

    self.store.write(self.run_id, [(2, {"loss": 0.25}, 102.0)])
    changed = self.store.chart_data([self.run_id, other_id], known_revisions=revisions)
    self.assertEqual(set(changed["histories"]), {self.run_id})
    self.assertEqual(changed["histories"][self.run_id]["loss"]["total"], 3)
    self.assertEqual(changed["histories"][self.run_id]["accuracy"]["total"], 2)

  def test_import_roundtrip_idempotency_and_conflicts(self) -> None:
    self.create()
    self.store.write(self.run_id, [(0, {"loss": 1}, 101.0), (1, {"loss": 0.5}, 102.0)], finish=True, finished_at=103.0)
    payload = self.store.export_batch(self.run_id)
    remote_root = self.root / "remote"
    with Store(remote_root) as remote:
      result = remote.import_batch(self.run_id, payload)
      self.assertEqual(result["received"], 2)
      self.assertEqual(result["revision"], payload["run"]["revision"])
      saved = remote.get_run(self.run_id)
      self.assertEqual(saved["project"], "vision")
      self.assertEqual(saved["group"], "resnet")
      self.assertEqual(saved["status"], "finished")
      self.assertEqual(saved["last_step"], 1)
      self.assertEqual(saved["sample_count"], 2)
      self.assertEqual(saved["latest"]["loss"]["value"], 0.5)

      remote.import_batch(self.run_id, payload)
      self.assertEqual(remote.get_run(self.run_id)["sample_count"], 2)

      divergent = copy.deepcopy(payload)
      divergent["run"]["name"] = "different"
      with self.assertRaises(RevisionConflict):
        remote.import_batch(self.run_id, divergent)
      self.assertEqual(remote.get_run(self.run_id)["name"], "baseline")

      divergent = copy.deepcopy(payload)
      divergent["metrics"][0]["value"] = 99
      with self.assertRaises(RevisionConflict):
        remote.import_batch(self.run_id, divergent)
      self.assertEqual(remote.get_run(self.run_id)["latest"]["loss"]["value"], 0.5)

      newer = copy.deepcopy(payload)
      newer["run"]["revision"] += 1
      newer["run"]["name"] = "newer-name"
      newer["next_revision"] = newer["run"]["revision"]
      remote.import_batch(self.run_id, newer)
      self.assertEqual(remote.get_run(self.run_id)["name"], "newer-name")
      remote.import_batch(self.run_id, payload)  # An older retry cannot clobber it.
      self.assertEqual(remote.get_run(self.run_id)["name"], "newer-name")

  def test_import_empty_run_and_validation(self) -> None:
    self.create()
    payload = self.store.export_batch(self.run_id)
    with Store(self.root / "empty-remote") as remote:
      remote.import_batch(self.run_id, payload)
      self.assertEqual(remote.get_run(self.run_id)["sample_count"], 0)
    mismatched = copy.deepcopy(payload)
    mismatched["run"]["id"] = "another-run"
    with self.assertRaises(ValueError):
      self.store.import_batch(self.run_id, mismatched)
    nonfinite = copy.deepcopy(payload)
    nonfinite["metrics"].append({"name": "bad", "step": 0, "value": float("nan"), "logged_at": 101.0, "revision": 1})
    with self.assertRaises(ValueError):
      self.store.import_batch(self.run_id, nonfinite)

  def test_resume_and_sync_checkpoints(self) -> None:
    self.create()
    self.store.write(self.run_id, [(7, {"loss": 1}, 101.0)], finish=True, finished_at=102.0)
    before = self.store.get_run(self.run_id)
    resumed = self.store.resume_run(self.run_id, 200.0)
    self.assertEqual(resumed["status"], "running")
    self.assertIsNone(resumed["finished_at"])
    self.assertEqual(resumed["last_step"], 7)
    self.assertEqual(resumed["revision"], before["revision"] + 1)
    self.assertEqual(resumed["config"], before["config"])
    with self.assertRaises(KeyError):
      self.store.resume_run("missing", 200.0)

    url = "https://metrics.example.com"
    initial = self.store.get_sync_state(self.run_id, url)
    self.assertEqual(initial["last_ack_revision"], 0)
    self.assertEqual(initial["last_error"], "")
    self.store.set_sync_state(self.run_id, url, 4, 123.0)
    self.assertEqual(self.store.get_sync_state(self.run_id, url)["last_ack_revision"], 4)
    self.store.set_sync_error(self.run_id, url, "offline")
    state = self.store.get_sync_state(self.run_id, url)
    self.assertEqual(state["last_ack_revision"], 4)
    self.assertEqual(state["last_error"], "offline")
    self.assertNotEqual(state["last_synced_at"], 123.0)

  def test_version_one_database_migrates_to_version_two(self) -> None:
    root = self.root / "migration"
    store = Store(root)
    store.close()
    connection = sqlite3.connect(root / "waterdropblob.sqlite3")
    connection.execute("PRAGMA user_version = 1")
    connection.execute("DROP TABLE sync_state")
    connection.close()
    with Store(root) as migrated:
      version = migrated._connection.execute("PRAGMA user_version").fetchone()[0]
      self.assertEqual(version, 2)
      self.assertEqual(migrated.get_sync_state("run", "remote")["last_ack_revision"], 0)

  def test_export_never_splits_a_revision(self) -> None:
    self.create()
    self.store.write(
      self.run_id,
      [
        (0, {"a": 1, "b": 2}, 101.0),
        (1, {"a": 3, "b": 4}, 102.0),
        (2, {"a": 5}, 103.0),
      ],
      finish=True,
      finished_at=104.0,
    )
    first = self.store.export_batch(self.run_id, limit=1)
    self.assertEqual(first["after_revision"], 0)
    self.assertEqual(first["next_revision"], 2)
    self.assertTrue(first["has_more"])
    self.assertEqual(len(first["metrics"]), 2)
    self.assertEqual({row["revision"] for row in first["metrics"]}, {2})

    second = self.store.export_batch(self.run_id, after_revision=first["next_revision"], limit=100)
    self.assertFalse(second["has_more"])
    self.assertEqual(second["next_revision"], 5)  # create + three logs + finish
    self.assertEqual(second["run"]["status"], "finished")
    combined = first["metrics"] + second["metrics"]
    self.assertEqual(len(combined), 5)
    self.assertEqual({(row["name"], row["step"]) for row in combined}, {("a", 0), ("b", 0), ("a", 1), ("b", 1), ("a", 2)})
    self.assertEqual(self.store.export_batch(self.run_id, second["next_revision"])["metrics"], [])

  def test_atomic_batch_rolls_back(self) -> None:
    self.create()
    with self.assertRaises(ValueError):
      self.store.write(self.run_id, [(0, {"ok": 1}, 101.0), (-1, {"bad": 2}, 102.0)])
    self.assertEqual(self.store.get_run(self.run_id)["revision"], 1)
    self.assertEqual(self.store.get_run(self.run_id)["sample_count"], 0)

    with self.assertRaises((TypeError, ValueError)):
      bad_entries: Any = [(0, {"ok": 1}, 101.0), (1, {"bad": "no"}, 102.0)]
      self.store.write(self.run_id, bad_entries)
    self.assertEqual(self.store.get_run(self.run_id)["revision"], 1)
    self.assertEqual(self.store.get_run(self.run_id)["sample_count"], 0)

  def test_integer_arguments_are_validated_at_runtime(self) -> None:
    self.create()
    for bad in (1.5, "1", True, None):
      bad_value: Any = bad
      with self.subTest(argument="step", value=bad):
        entries: Any = [(bad, {}, 101.0)]
        with self.assertRaises(ValueError):
          self.store.write(self.run_id, entries)
      with self.subTest(argument="max_points", value=bad):
        with self.assertRaises(ValueError):
          self.store.history(self.run_id, "loss", bad_value)
      with self.subTest(argument="after_revision", value=bad):
        with self.assertRaises(ValueError):
          self.store.export_batch(self.run_id, bad_value)
      with self.subTest(argument="limit", value=bad):
        with self.assertRaises(ValueError):
          self.store.export_batch(self.run_id, limit=bad_value)

  def test_store_is_thread_safe(self) -> None:
    self.create()
    errors: list[BaseException] = []

    def write(offset: int) -> None:
      try:
        for index in range(20):
          self.store.write(self.run_id, [(offset + index, {"value": index}, 100.0 + offset + index)])
      except BaseException as error:
        errors.append(error)

    threads = [threading.Thread(target=write, args=(offset,)) for offset in (0, 100, 200)]
    for thread in threads:
      thread.start()
    for thread in threads:
      thread.join()
    self.assertEqual(errors, [])
    run = self.store.get_run(self.run_id)
    self.assertEqual(run["sample_count"], 60)
    self.assertEqual(run["revision"], 61)

  def test_unknown_future_schema_is_rejected(self) -> None:
    self.store.close()
    connection = sqlite3.connect(self.store.path)
    connection.execute("PRAGMA user_version = 99")
    connection.close()
    with self.assertRaises(sqlite3.DatabaseError):
      Store(self.root)


if __name__ == "__main__":
  unittest.main()
