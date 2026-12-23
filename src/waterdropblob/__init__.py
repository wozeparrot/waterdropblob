"""Waterdropblob: tiny, local-first experiment tracking."""
from __future__ import annotations

import threading
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from ._run import Run
from ._sync import SyncError

__version__ = "0.1.0"
__all__ = ["Run", "SyncError", "finish", "init", "log"]

_active_lock = threading.RLock()
_active_run: Run | None = None


def _run_closed(run: Run) -> None:
  global _active_run
  with _active_lock:
    if _active_run is run:
      _active_run = None


def init(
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
) -> Run:
  """Create a local run and make it the module's active run."""
  global _active_run
  with _active_lock:
    if _active_run is not None and not _active_run.finished:
      raise RuntimeError("a waterdropblob run is already active; finish it before calling init() again")
    run = Run(
      project=project,
      name=name,
      group=group,
      config=config,
      dir=dir,
      tags=tags,
      notes=notes,
      id=id,
      resume=resume,
      remote=remote,
      sync_timeout=sync_timeout,
      on_close=_run_closed,
    )
    _active_run = run
    return run


def _active() -> Run:
  with _active_lock:
    run = _active_run
  if run is None or run.finished:
    raise RuntimeError("no active waterdropblob run; call waterdropblob.init() first")
  return run


def log(data: Mapping[str, Any], step: int | None = None) -> None:
  """Log metrics to the active run."""
  _active().log(data, step=step)


def finish(exit_code: int = 0) -> None:
  """Finish the active run; do nothing if no run is active."""
  with _active_lock:
    run = _active_run
  if run is not None:
    run.finish(exit_code=exit_code)
