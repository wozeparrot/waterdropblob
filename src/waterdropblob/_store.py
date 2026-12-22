"""SQLite persistence for local and hosted Waterdropblob runs."""
from __future__ import annotations

import copy
import json
import os
import sqlite3
import threading
import time
from pathlib import Path
from collections import OrderedDict
from typing import Any

Json = dict[str, Any]
_SCHEMA_VERSION = 1
_DATABASE_NAME = "waterdropblob.sqlite3"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
  id TEXT PRIMARY KEY,
  project TEXT NOT NULL,
  name TEXT NOT NULL,
  group_name TEXT,
  config_json TEXT NOT NULL,
  tags_json TEXT NOT NULL,
  notes TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('running', 'finished', 'failed')),
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL,
  finished_at REAL,
  last_step INTEGER NOT NULL DEFAULT -1,
  revision INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS metrics (
  run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
  name TEXT NOT NULL,
  step INTEGER NOT NULL,
  value REAL NOT NULL,
  logged_at REAL NOT NULL,
  revision INTEGER NOT NULL,
  PRIMARY KEY (run_id, name, step)
);

CREATE INDEX IF NOT EXISTS runs_project_updated
  ON runs(project, updated_at DESC);
CREATE INDEX IF NOT EXISTS runs_group_updated
  ON runs(project, group_name, updated_at DESC);
CREATE INDEX IF NOT EXISTS metrics_run_revision
  ON metrics(run_id, revision);
"""


def _json(value: Any) -> str:
  return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _validate_integer(value: object, message: str, *, minimum: int = 1) -> None:
  if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
    raise ValueError(message)


class Store:
  """A small thread-safe SQLite store.

  One Store may be shared by the writer and HTTP observer. SQLite still provides
  isolation between independent Store instances and processes through WAL.
  """

  def __init__(self, directory: str | os.PathLike[str] | None = None):
    if directory is None:
      directory = os.environ.get("WATERDROPBLOB_DIR")
    if directory:
      root = Path(directory).expanduser()
    else:
      state_home = Path(os.environ.get("XDG_STATE_HOME") or "~/.local/state").expanduser()
      root = state_home / "waterdropblob"
    self.root = root.resolve()
    self.path = self.root / _DATABASE_NAME
    self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
    # sqlite3 respects the process umask; pre-create to keep experiment data private.
    descriptor = os.open(self.path, os.O_CREAT | os.O_APPEND, 0o600)
    os.close(descriptor)
    self._lock = threading.RLock()
    self._history_cache: OrderedDict[tuple[str, str, int, int], Json] = OrderedDict()
    self._connection = sqlite3.connect(self.path, timeout=5.0, check_same_thread=False)
    try:
      self._connection.row_factory = sqlite3.Row
      self._connection.execute("PRAGMA foreign_keys = ON")
      self._connection.execute("PRAGMA busy_timeout = 5000")
      # Changing journal mode can fail immediately when several processes open a
      # new database together, even with busy_timeout set. Retry that startup
      # transition with a separate, bounded deadline.
      deadline = time.monotonic() + 10.0
      while True:
        try:
          self._connection.execute("PRAGMA journal_mode = WAL").fetchone()
          break
        except sqlite3.OperationalError as e:
          message = str(e).lower()
          remaining = deadline - time.monotonic()
          if ("locked" not in message and "busy" not in message) or remaining <= 0:
            raise
          time.sleep(min(0.05, remaining))
      self._connection.execute("PRAGMA synchronous = NORMAL")
      self._migrate()
    except BaseException:
      self._connection.close()
      raise

  def _migrate(self) -> None:
    with self._lock:
      version = int(self._connection.execute("PRAGMA user_version").fetchone()[0])
      if version == _SCHEMA_VERSION:
        return
      if version != 0:
        raise sqlite3.DatabaseError(f"unsupported Waterdropblob schema version {version}")
      self._connection.executescript(f"BEGIN IMMEDIATE;\n{_SCHEMA}\nPRAGMA user_version = {_SCHEMA_VERSION};\nCOMMIT;")

  def close(self) -> None:
    with self._lock:
      self._connection.close()

  def __enter__(self) -> Store:
    return self

  def __exit__(self, *_: object) -> None:
    self.close()

  @staticmethod
  def _summary(row: sqlite3.Row) -> Json:
    return {
      "id": row["id"],
      "project": row["project"],
      "name": row["name"],
      "group": row["group_name"],
      "status": row["status"],
      "created_at": row["created_at"],
      "updated_at": row["updated_at"],
      "finished_at": row["finished_at"],
      "last_step": row["last_step"],
      "revision": row["revision"],
      "metric_count": row["metric_count"],
      "sample_count": row["sample_count"],
      "tags": json.loads(row["tags_json"]),
    }

  _RUN_SELECT = """
    SELECT r.*,
      (SELECT COUNT(DISTINCT m.name) FROM metrics m WHERE m.run_id = r.id) AS metric_count,
      (SELECT COUNT(*) FROM metrics m WHERE m.run_id = r.id) AS sample_count
    FROM runs r
  """

  def create_run(
    self,
    *,
    run_id: str,
    project: str,
    name: str,
    group: str | None,
    config: dict[str, Any],
    tags: list[str],
    notes: str,
    created_at: float,
  ) -> Json:
    with self._lock, self._connection:
      self._connection.execute(
        """
        INSERT INTO runs (
          id, project, name, group_name, config_json, tags_json, notes,
          status, created_at, updated_at, finished_at, last_step, revision
        ) VALUES (?, ?, ?, ?, ?, ?, ?, 'running', ?, ?, NULL, -1, 1)
        """,
        (run_id, project, name, group, _json(config), _json(tags), notes, created_at, created_at),
      )
    return self.get_run(run_id)

  def _run_row(self, run_id: str) -> sqlite3.Row:
    row = self._connection.execute(f"{self._RUN_SELECT} WHERE r.id = ?", (run_id,)).fetchone()
    if row is None:
      raise KeyError(f"unknown run {run_id!r}")
    return row

  def get_run(self, run_id: str, include_details: bool = True) -> Json:
    with self._lock:
      row = self._run_row(run_id)
      result = self._summary(row)
      if not include_details:
        return result
      result.update({"config": json.loads(row["config_json"]), "notes": row["notes"]})
      latest_rows = self._connection.execute(
        """
        SELECT m.name, m.value, m.step, m.logged_at
        FROM metrics m
        JOIN (
          SELECT name, MAX(step) AS step FROM metrics WHERE run_id = ? GROUP BY name
        ) AS newest ON newest.name = m.name AND newest.step = m.step
        WHERE m.run_id = ?
        ORDER BY m.name
        """,
        (run_id, run_id),
      ).fetchall()
      result["latest"] = {
        item["name"]: {"value": item["value"], "step": item["step"], "logged_at": item["logged_at"]}
        for item in latest_rows
      }
      result["metrics"] = [item["name"] for item in latest_rows]
      return result

  def list_runs(self) -> list[Json]:
    with self._lock:
      rows = self._connection.execute(f"{self._RUN_SELECT} ORDER BY r.updated_at DESC, r.id").fetchall()
      return [self._summary(row) for row in rows]

  def write(
    self,
    run_id: str,
    entries: list[tuple[int, dict[str, int | float], float]],
    finish: bool = False,
    exit_code: int = 0,
    finished_at: float | None = None,
  ) -> None:
    """Atomically append log entries and optionally finish a run.

    A revision is shared by every metric in one log entry. Export never checkpoints
    through the middle of a revision, including when its row limit is reached.
    """
    if not entries and not finish:
      return
    # Validate the complete batch before opening the write transaction.
    for step, _values, _logged_at in entries:
      _validate_integer(step, "metric steps must be non-negative integers", minimum=0)
    with self._lock:
      try:
        self._connection.execute("BEGIN IMMEDIATE")
        row = self._connection.execute("SELECT status, revision, updated_at, last_step FROM runs WHERE id = ?", (run_id,)).fetchone()
        if row is None:
          raise KeyError(f"unknown run {run_id!r}")
        if row["status"] != "running":
          if finish and not entries:
            self._connection.commit()
            return
          raise RuntimeError(f"run {run_id!r} is {row['status']}")
        revision = int(row["revision"])
        last_step = int(row["last_step"])
        updated_at = float(row["updated_at"])
        for step, values, logged_at in entries:
          revision += 1
          last_step = max(last_step, step)
          updated_at = max(updated_at, float(logged_at))
          self._connection.executemany(
            """
            INSERT INTO metrics (run_id, name, step, value, logged_at, revision)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(run_id, name, step) DO UPDATE SET
              value = excluded.value,
              logged_at = excluded.logged_at,
              revision = excluded.revision
            """,
            [(run_id, name, step, float(value), float(logged_at), revision) for name, value in values.items()],
          )
        if finish:
          revision += 1
          ended = time.time() if finished_at is None else float(finished_at)
          updated_at = max(updated_at, ended)
          status = "finished" if exit_code == 0 else "failed"
          self._connection.execute(
            "UPDATE runs SET status = ?, finished_at = ? WHERE id = ?",
            (status, ended, run_id),
          )
        self._connection.execute(
          "UPDATE runs SET revision = ?, updated_at = ?, last_step = ? WHERE id = ?",
          (revision, updated_at, last_step, run_id),
        )
        self._connection.commit()
        for key in tuple(self._history_cache):
          if key[0] == run_id:
            del self._history_cache[key]
      except BaseException:
        self._connection.rollback()
        raise

  def history(self, run_id: str, metric: str, max_points: int = 1000) -> Json:
    _validate_integer(max_points, "max_points must be a positive integer")
    with self._lock:
      run = self._connection.execute("SELECT revision FROM runs WHERE id = ?", (run_id,)).fetchone()
      if run is None:
        raise KeyError(f"unknown run {run_id!r}")
      key = (run_id, metric, int(run["revision"]), max_points)
      cached = self._history_cache.get(key)
      if cached is not None:
        self._history_cache.move_to_end(key)
        return copy.deepcopy(cached)

      total = int(
        self._connection.execute("SELECT COUNT(*) FROM metrics WHERE run_id = ? AND name = ?", (run_id, metric)).fetchone()[0]
      )
      if total == 0:
        rows = []
      elif total <= max_points:
        rows = self._connection.execute(
          "SELECT step, value, logged_at, revision FROM metrics WHERE run_id = ? AND name = ? ORDER BY step",
          (run_id, metric),
        ).fetchall()
      elif max_points == 1:
        rows = self._connection.execute(
          "SELECT step, value, logged_at, revision FROM metrics WHERE run_id = ? AND name = ? ORDER BY step DESC LIMIT 1",
          (run_id, metric),
        ).fetchall()
      else:
        # Sample directly through the (run_id, name, step) index. Avoid a
        # window-function sort over the entire metric just to discard most rows.
        first = self._connection.execute(
          "SELECT step, value, logged_at, revision FROM metrics WHERE run_id = ? AND name = ? ORDER BY step LIMIT 1",
          (run_id, metric),
        ).fetchone()
        latest = self._connection.execute(
          "SELECT step, value, logged_at, revision FROM metrics WHERE run_id = ? AND name = ? ORDER BY step DESC LIMIT 1",
          (run_id, metric),
        ).fetchone()
        assert first is not None and latest is not None  # total > max_points > 1.
        stride = max(1, (latest["step"] - first["step"] + max_points) // max_points)
        rows = [first]
        rows.extend(
          self._connection.execute(
            """
            SELECT step, value, logged_at, revision FROM metrics
            WHERE run_id = ? AND name = ? AND step > ? AND step < ?
              AND (step - ?) % ? = 0
            ORDER BY step LIMIT ?
            """,
            (run_id, metric, first["step"], latest["step"], first["step"], stride, max_points - 2),
          ).fetchall()
        )
        rows.append(latest)
      points = [
        {"step": row["step"], "value": row["value"], "logged_at": row["logged_at"], "revision": row["revision"]}
        for row in rows
      ]
      result = {
        "run_id": run_id,
        "metric": metric,
        "points": points,
        "total": total,
        "downsampled": total > max_points,
      }
      self._history_cache[key] = copy.deepcopy(result)
      self._history_cache.move_to_end(key)
      while len(self._history_cache) > 32:
        self._history_cache.popitem(last=False)
      return result

  def chart_data(
    self,
    run_ids: list[str],
    max_points: int = 1000,
    known_revisions: dict[str, int] | None = None,
    metrics: list[str] | None = None,
  ) -> Json:
    """Return run details and only histories the client has not already cached."""
    _validate_integer(max_points, "max_points must be a positive integer")
    known = known_revisions or {}
    selected_metrics = set(metrics or [])
    with self._lock:
      runs = [self.get_run(run_id) for run_id in run_ids]
      histories: dict[str, dict[str, Json]] = {}
      for run in runs:
        run_id = str(run["id"])
        if known.get(run_id) == int(run["revision"]):
          continue
        for metric in run["metrics"]:
          if selected_metrics and metric not in selected_metrics:
            continue
          histories.setdefault(run_id, {})[metric] = self.history(run_id, metric, max_points=max_points)
      return {"runs": runs, "histories": histories}

  def export_batch(self, run_id: str, after_revision: int = 0, limit: int = 1000) -> Json:
    _validate_integer(after_revision, "after_revision must be a non-negative integer", minimum=0)
    _validate_integer(limit, "limit must be a positive integer")
    with self._lock:
      run = self.get_run(run_id)
      target_revision = int(run["revision"])
      rows = self._connection.execute(
        """
        SELECT name, step, value, logged_at, revision FROM metrics
        WHERE run_id = ? AND revision > ? AND revision <= ?
        ORDER BY revision, name, step LIMIT ?
        """,
        (run_id, after_revision, target_revision, limit + 1),
      ).fetchall()
      has_overflow = len(rows) > limit
      if has_overflow:
        rows = rows[:limit]
        boundary = int(rows[-1]["revision"])
        # A checkpoint may follow, but never split, one atomic log revision.
        remainder = self._connection.execute(
          """
          SELECT name, step, value, logged_at, revision FROM metrics
          WHERE run_id = ? AND revision = ?
          ORDER BY name, step
          """,
          (run_id, boundary),
        ).fetchall()
        seen = {(row["name"], row["step"]) for row in rows if row["revision"] == boundary}
        rows.extend(row for row in remainder if (row["name"], row["step"]) not in seen)
        more = self._connection.execute(
          "SELECT 1 FROM metrics WHERE run_id = ? AND revision > ? AND revision <= ? LIMIT 1",
          (run_id, boundary, target_revision),
        ).fetchone()
        has_more = more is not None
        next_revision = target_revision if not has_more else boundary
      else:
        # The run snapshot carries metadata-only revisions such as finish too.
        next_revision = target_revision
        has_more = False
      metrics = [
        {"name": row["name"], "step": row["step"], "value": row["value"], "logged_at": row["logged_at"], "revision": row["revision"]}
        for row in rows
      ]
      return {
        "run": run,
        "metrics": metrics,
        "after_revision": after_revision,
        "next_revision": next_revision,
        "has_more": has_more,
      }
