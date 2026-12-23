"""Run lifecycle, validation, and asynchronous SQLite writes."""
from __future__ import annotations

import atexit
import copy
import json
import math
import numbers
import os
import queue
import sys
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, overload
from urllib.parse import urlsplit

from ._store import Store
from ._sync import RemoteSyncer

Metric = int | float


@dataclass(slots=True)
class _Log:
  step: int
  values: dict[str, Metric]
  logged_at: float


@dataclass(slots=True)
class _Finish:
  exit_code: int


@overload
def _text(value: Any, label: str, *, optional: Literal[False] = False) -> str: ...


@overload
def _text(value: Any, label: str, *, optional: Literal[True]) -> str | None: ...


def _text(value: Any, label: str, *, optional: bool = False) -> str | None:
  if value is None and optional:
    return None
  if not isinstance(value, str):
    raise TypeError(f"{label} must be a string" + (" or None" if optional else ""))
  value = value.strip()
  if not value:
    raise ValueError(f"{label} must not be empty")
  if "\x00" in value:
    raise ValueError(f"{label} must not contain a null character")
  return value


def _config(value: Any) -> dict[str, Any]:
  if value is None:
    return {}
  if not isinstance(value, Mapping):
    raise TypeError("config must be a mapping or None")
  try:
    encoded = json.dumps(dict(value), allow_nan=False, sort_keys=True)
  except (TypeError, ValueError) as e:
    raise TypeError(f"config must contain only finite JSON-serializable values: {e}") from e
  result = json.loads(encoded)
  if not isinstance(result, dict):  # Defensive: Mapping was already checked.
    raise TypeError("config must be a mapping")
  return result


def _tags(values: Any) -> list[str]:
  if values is None:
    return []
  if isinstance(values, (str, bytes)):
    raise TypeError("tags must be an iterable of strings, not a string")
  try:
    items = list(values)
  except TypeError as e:
    raise TypeError("tags must be an iterable of strings or None") from e
  result: list[str] = []
  for value in items:
    tag = _text(value, "each tag")
    if tag not in result:
      result.append(tag)
  return result


def _metrics(values: Any) -> dict[str, Metric]:
  if not isinstance(values, Mapping):
    raise TypeError("log data must be a mapping of metric names to numbers")
  result: dict[str, Metric] = {}
  for raw_name, raw_value in values.items():
    if not isinstance(raw_name, str):
      raise TypeError("metric names must be strings")
    name = raw_name
    if not name.strip():
      raise ValueError("metric names must not be empty")
    if "\x00" in name:
      raise ValueError("metric names must not contain a null character")
    if isinstance(raw_value, bool) or not isinstance(raw_value, numbers.Real):
      raise TypeError(f"metric {name!r} must be a real numeric scalar, not {type(raw_value).__name__}")
    try:
      value = float(raw_value)
    except (OverflowError, TypeError, ValueError) as e:
      raise ValueError(f"metric {name!r} cannot be represented as a finite float") from e
    if not math.isfinite(value):
      raise ValueError(f"metric {name!r} must be finite")
    result[name] = value
  return result


def _notes(value: Any) -> str:
  if value is None:
    return ""
  if not isinstance(value, str):
    raise TypeError("notes must be a string or None")
  return value


def _remote(value: str | None) -> str | None:
  value = value if value is not None else os.environ.get("WATERDROPBLOB_REMOTE")
  if value is None or value == "off" or not value.strip():
    return None
  value = value.strip().rstrip("/")
  parsed = urlsplit(value)
  if parsed.scheme not in {"http", "https"} or not parsed.netloc:
    raise ValueError("remote must be an http(s) URL or 'off'")
  if parsed.username or parsed.password:
    raise ValueError("remote credentials must use WATERDROPBLOB_WRITE_TOKEN, not the URL")
  return value


class Run:
  """A local experiment run.

  Instances are created by :func:`waterdropblob.init`. Logging is asynchronous;
  :meth:`finish` is the durability boundary and raises any deferred writer error.
  """

  def __init__(
    self,
    *,
    project: str = "default",
    name: str | None = None,
    group: str | None = None,
    config: Mapping[str, Any] | None = None,
    dir: str | Path | None = None,  # noqa: A002 - public W&B-compatible argument
    tags: Iterable[str] | None = None,
    notes: str | None = None,
    id: str | None = None,  # noqa: A002 - public W&B-compatible argument
    resume: str | None = None,
    remote: str | None = None,
    sync_timeout: float = 30.0,
    on_close: Callable[[Run], None] | None = None,
  ):
    if resume not in {None, "allow", "must", "never"}:
      raise ValueError("resume must be 'allow', 'must', 'never', or None")
    if resume is not None and id is None:
      raise ValueError("resume requires an explicit run id")
    self._id = _text(id, "id", optional=True) or uuid.uuid4().hex
    self._project = _text(project, "project")
    self._name = _text(name, "name", optional=True) or f"run-{self._id[:8]}"
    self._group = _text(group, "group", optional=True)
    self._config = _config(config)
    self._tags = _tags(tags)
    self._notes = _notes(notes)
    self._on_close = on_close
    self._remote_url = _remote(remote)
    if not isinstance(sync_timeout, numbers.Real) or isinstance(sync_timeout, bool) or not math.isfinite(sync_timeout) or sync_timeout <= 0:  # pyright: ignore[reportUnnecessaryIsInstance]
      raise ValueError("sync_timeout must be a positive finite number")
    self._sync_timeout = float(sync_timeout)
    token = os.environ.get("WATERDROPBLOB_WRITE_TOKEN", "")
    if self._remote_url and not token:
      raise ValueError("WATERDROPBLOB_WRITE_TOKEN is required when remote sync is enabled")
    self._store = Store(dir)
    self._dir = str(self._store.root)
    self._queue: queue.Queue[_Log | _Finish] = queue.Queue()
    self._lock = threading.RLock()
    self._last_step = -1
    self._finishing = False
    self._finished = False
    self._close_notified = False
    self._finish_done = threading.Event()
    self._writer_stopped = threading.Event()
    self._writer_error: BaseException | None = None
    self._finish_error: BaseException | None = None
    self._final_run: dict[str, Any] | None = None
    self._end_logged = False
    self._resumed = False
    self._syncer: RemoteSyncer | None = None
    try:
      existing = None
      if id is not None:
        try:
          existing = self._store.get_run(self._id)
        except KeyError:
          existing = None
      if existing is not None:
        if resume not in {"allow", "must"}:
          raise ValueError(f"run {self._id!r} already exists; use resume='allow' or resume='must'")
        resumed = self._store.resume_run(self._id, time.time())
        self._project = resumed["project"]
        self._name = resumed["name"]
        self._group = resumed["group"]
        self._config = resumed["config"]
        self._tags = list(resumed["tags"])
        self._notes = resumed["notes"]
        self._last_step = int(resumed["last_step"])
        self._resumed = True
      else:
        if resume == "must":
          raise KeyError(f"cannot resume unknown run {self._id!r}")
        self._store.create_run(
          run_id=self._id,
          project=self._project,
          name=self._name,
          group=self._group,
          config=self._config,
          tags=self._tags,
          notes=self._notes,
          created_at=time.time(),
        )
      self._writer = threading.Thread(target=self._writer_main, name=f"waterdropblob-{self._id[:8]}", daemon=True)
      self._writer.start()
      if self._remote_url:
        self._syncer = RemoteSyncer(self._store.root, self._id, self._remote_url, token)
        self._syncer.start()
    except BaseException:
      self._store.close()
      raise
    atexit.register(self._atexit)
    action = "resumed" if self._resumed else "started"
    print(
      f"waterdropblob: run {self._id} {action} "
      f"(project={self._project!r} name={self._name!r} group={self._group!r} db={self._dir})",
      file=sys.stderr,
    )
    if self._remote_url:
      print(f"waterdropblob: run {self._id} syncing to {self._remote_url}", file=sys.stderr)

  @property
  def id(self) -> str:
    return self._id

  @property
  def project(self) -> str:
    return self._project

  @property
  def name(self) -> str:
    return self._name

  @property
  def group(self) -> str | None:
    return self._group

  @property
  def config(self) -> dict[str, Any]:
    return copy.deepcopy(self._config)

  @property
  def tags(self) -> tuple[str, ...]:
    return tuple(self._tags)

  @property
  def notes(self) -> str:
    return self._notes

  @property
  def dir(self) -> str:
    return self._dir

  @property
  def finished(self) -> bool:
    with self._lock:
      return self._finished

  def __repr__(self) -> str:
    return f"Run(id={self._id!r}, project={self._project!r}, name={self._name!r}, group={self._group!r})"

  def __enter__(self) -> Run:
    return self

  def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
    self.finish(exit_code=0 if exc_type is None else 1)

  def _raise_writer_error(self) -> None:
    error = self._writer_error
    if error is not None:
      raise RuntimeError(f"the SQLite writer for run {self._id} failed: {error}") from error

  def log(self, data: Mapping[str, Any], step: int | None = None) -> None:
    """Queue finite numeric metrics for this run.

    Automatic steps start at zero. Explicit steps must be nonnegative and cannot
    move backwards; logging at the same current step updates its metric values.
    """
    values = _metrics(data)
    if step is not None:
      if isinstance(step, bool) or not isinstance(step, numbers.Integral):
        raise TypeError("step must be a nonnegative integer or None")
      step = int(step)
      if step < 0:
        raise ValueError("step must be nonnegative")
    with self._lock:
      if self._finishing or self._finished:
        raise RuntimeError("cannot log to a finished run")
      self._raise_writer_error()
      if step is None:
        step = self._last_step + 1
      elif step < self._last_step:
        raise ValueError(f"step cannot move backwards (last step is {self._last_step}, got {step})")
      self._last_step = step
      self._queue.put(_Log(step, values, time.time()))

  def _writer_main(self) -> None:
    pending_finish: _Finish | None = None
    try:
      while True:
        first = self._queue.get()
        if isinstance(first, _Finish):
          self._store.write(self._id, [], finish=True, exit_code=first.exit_code, finished_at=time.time())
          self._final_run = self._store.get_run(self._id)
          if self._syncer:
            self._syncer.notify()
          self._finish_done.set()
          return
        entries = [(first.step, first.values, first.logged_at)]
        deadline = time.monotonic() + 0.05
        pending_finish = None
        while len(entries) < 100 and pending_finish is None:
          timeout = deadline - time.monotonic()
          if timeout <= 0:
            break
          try:
            item = self._queue.get(timeout=timeout)
          except queue.Empty:
            break
          if isinstance(item, _Finish):
            pending_finish = item
          else:
            entries.append((item.step, item.values, item.logged_at))
        self._store.write(
          self._id,
          entries,
          finish=pending_finish is not None,
          exit_code=0 if pending_finish is None else pending_finish.exit_code,
          finished_at=time.time() if pending_finish is not None else None,
        )
        if self._syncer:
          self._syncer.notify()
        if pending_finish is not None:
          self._final_run = self._store.get_run(self._id)
          self._finish_done.set()
          return
    except BaseException as e:
      self._writer_error = e
      self._finish_done.set()
    finally:
      self._writer_stopped.set()
      self._store.close()

  def finish(self, exit_code: int = 0) -> None:
    """Flush local writes and, when enabled, synchronize the final revision."""
    if isinstance(exit_code, bool) or not isinstance(exit_code, numbers.Integral):
      raise TypeError("exit_code must be an integer")
    exit_code = int(exit_code)
    with self._lock:
      if not self._finishing:
        self._finishing = True
        self._queue.put(_Finish(exit_code))
    while not self._finish_done.wait(0.05):
      if self._writer_stopped.is_set():
        break
    with self._lock:
      if self._finished:
        if self._finish_error is not None:
          raise self._finish_error
        return
      acknowledged = None
      error: BaseException | None = None
      try:
        self._raise_writer_error()
        if self._syncer:
          acknowledged = self._syncer.finish(self._sync_timeout)
      except BaseException as e:
        error = e
        self._finish_error = e
      finally:
        self._finished = True
        self._log_finished(acknowledged, error)
        self._notify_close()
        atexit.unregister(self._atexit)
      if error is not None:
        raise error

  def _log_finished(self, acknowledged: int | None, error: BaseException | None) -> None:
    if self._end_logged:
      return
    self._end_logged = True
    status = "finished" if self._final_run is None else self._final_run["status"]
    revision = 0 if self._final_run is None else int(self._final_run["revision"])
    print(f"waterdropblob: run {self._id} finished (status={status}, revision={revision})", file=sys.stderr)
    if self._remote_url:
      synced = self._syncer.last_ack_revision if self._syncer else 0
      if error is not None:
        print(f"waterdropblob: run {self._id} sync incomplete: {synced}/{revision} to {self._remote_url} ({error})", file=sys.stderr)
      else:
        print(f"waterdropblob: run {self._id} synced revision {acknowledged} to {self._remote_url}", file=sys.stderr)

  def _notify_close(self) -> None:
    if self._close_notified:
      return
    self._close_notified = True
    if self._syncer:
      self._syncer.close()
    if self._on_close is not None:
      self._on_close(self)

  def _atexit(self) -> None:
    try:
      self.finish()
    except BaseException as e:
      print(f"waterdropblob: could not finish run {self._id}: {e}", file=sys.stderr)
