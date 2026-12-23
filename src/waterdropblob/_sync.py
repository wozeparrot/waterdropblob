"""Continuous local-to-remote synchronization using SQLite as the outbox."""
from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from ._store import Store

Json = dict[str, Any]
_FATAL_HTTP_STATUSES = {400, 401, 403, 404, 409, 413, 415, 422}


class SyncError(Exception):
  """A remote synchronization attempt failed."""


class _FatalRemoteError(SyncError):
  pass


class _TransientRemoteError(SyncError):
  pass


def _base_url(remote_url: str) -> str:
  parsed = urllib.parse.urlsplit(remote_url)
  if parsed.scheme not in {"http", "https"} or not parsed.netloc:
    raise ValueError("remote URL must be an absolute http(s) URL")
  if parsed.username or parsed.password:
    raise ValueError("remote URL must not contain credentials")
  if parsed.query or parsed.fragment:
    raise ValueError("remote URL must not contain a query string or fragment")
  return remote_url.rstrip("/")


def _post_batch(remote_url: str, run_id: str, token: str, batch: Json, timeout: float) -> Json:
  url = f"{remote_url}/api/v1/runs/{urllib.parse.quote(run_id, safe='')}/batches"
  body = json.dumps(batch, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
  request = urllib.request.Request(
    url,
    data=body,
    method="POST",
    headers={
      "Authorization": f"Bearer {token}",
      "Content-Type": "application/json; charset=utf-8",
      "Accept": "application/json",
    },
  )
  try:
    with urllib.request.urlopen(request, timeout=timeout) as response:
      payload = json.loads(response.read() or b"{}")
  except urllib.error.HTTPError as e:
    detail = ""
    try:
      raw = e.read(4096)
      parsed = json.loads(raw or b"{}")
      detail = str(parsed.get("error") or raw.decode("utf-8", errors="replace"))
    except (ValueError, UnicodeError):
      detail = str(e)
    error_type = _FatalRemoteError if e.code in _FATAL_HTTP_STATUSES else _TransientRemoteError
    try:
      raise error_type(f"remote returned HTTP {e.code}: {detail}") from e
    finally:
      e.close()
  except (urllib.error.URLError, TimeoutError, OSError) as e:
    raise _TransientRemoteError(f"remote is unavailable: {e}") from e
  if not isinstance(payload, dict) or payload.get("ok") is not True:
    raise _TransientRemoteError("remote returned an invalid acknowledgement")
  return payload


class RemoteSyncer:
  """Synchronize one run while leaving the training thread independent of HTTP."""

  def __init__(self, store_root: str | Path, run_id: str, remote_url: str, token: str, request_timeout: float = 15):
    self.store_root = Path(store_root)
    self.run_id = run_id
    self.remote_url = _base_url(remote_url)
    self.token = token
    self.request_timeout = float(request_timeout)
    self._condition = threading.Condition()
    self._stop = threading.Event()
    self._thread: threading.Thread | None = None
    self._store: Store | None = None
    self._ack = 0
    self._last_error = ""
    self._fatal: SyncError | None = None

  @property
  def last_ack_revision(self) -> int:
    with self._condition:
      return self._ack

  @property
  def last_error(self) -> str:
    with self._condition:
      return self._last_error

  def start(self) -> None:
    with self._condition:
      if self._thread is not None:
        return
      self._store = Store(self.store_root)
      try:
        state = self._store.get_sync_state(self.run_id, self.remote_url)
        self._ack = int(state["last_ack_revision"])
        local_revision = int(self._store.get_run(self.run_id)["revision"])
        if self._ack > local_revision:
          raise SyncError(f"sync checkpoint for run {self.run_id} is ahead of local revision {local_revision}: {self._ack}")
        self._thread = threading.Thread(target=self._run, name=f"waterdropblob-sync-{self.run_id[:8]}", daemon=True)
        self._thread.start()
      except BaseException:
        self._store.close()
        self._store = None
        self._thread = None
        raise

  def notify(self) -> None:
    with self._condition:
      self._condition.notify_all()

  def _wait(self, seconds: float) -> None:
    with self._condition:
      if not self._stop.is_set():
        self._condition.wait(seconds)

  def _save_error(self) -> None:
    if self._store is None:
      return
    try:
      self._store.set_sync_error(self.run_id, self.remote_url, self._last_error)
    except Exception:
      # The worker must still be able to finish during interpreter teardown.
      pass

  def _sync_available(self) -> bool:
    if self._store is None:
      return False
    run = self._store.get_run(self.run_id)
    if self._ack >= int(run["revision"]):
      return False
    batch = self._store.export_batch(self.run_id, after_revision=self._ack, limit=500)
    _post_batch(self.remote_url, self.run_id, self.token, batch, self.request_timeout)
    next_revision = int(batch["next_revision"])
    if next_revision <= self._ack:
      raise _FatalRemoteError(f"local export made no progress at revision {self._ack}")
    self._store.set_sync_state(self.run_id, self.remote_url, next_revision, time.time(), "")
    with self._condition:
      self._ack = next_revision
      self._last_error = ""
      self._condition.notify_all()
    return True

  def _run(self) -> None:
    backoff = 0.5
    try:
      while not self._stop.is_set():
        try:
          if self._sync_available():
            backoff = 0.5
            continue
          self._wait(0.5)
        except _FatalRemoteError as e:
          with self._condition:
            self._fatal = e
            self._last_error = str(e)
            self._condition.notify_all()
          self._save_error()
          return
        except _TransientRemoteError as e:
          with self._condition:
            self._last_error = str(e)
            self._condition.notify_all()
          self._save_error()
          self._wait(backoff)
          backoff = min(30.0, backoff * 2)
        except Exception as e:
          with self._condition:
            self._fatal = SyncError(f"sync worker failed: {type(e).__name__}: {e}")
            self._last_error = str(self._fatal)
            self._condition.notify_all()
          self._save_error()
          return
    finally:
      if self._store is not None:
        self._store.close()
      with self._condition:
        self._condition.notify_all()

  def finish(self, timeout: float = 30) -> int:
    self.start()
    if self._store is None:
      raise SyncError("sync worker could not open the local database")
    final_revision = int(self._store.get_run(self.run_id)["revision"])
    self.notify()
    deadline = time.monotonic() + max(0.0, timeout)
    with self._condition:
      while self._ack < final_revision and self._fatal is None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
          break
        self._condition.wait(remaining)
      fatal = self._fatal
      ack = self._ack
    self.close()
    if fatal is not None:
      raise SyncError(f"sync for run {self.run_id} failed at revision {ack}/{final_revision}: {fatal}") from fatal
    if ack < final_revision:
      raise SyncError(f"sync for run {self.run_id} timed out at revision {ack}/{final_revision} after {timeout:g}s")
    return ack

  def close(self) -> None:
    self._stop.set()
    self.notify()
    thread = self._thread
    if thread is not None and thread is not threading.current_thread():
      thread.join(timeout=2)
    self._thread = None


def upload_run(store: Store, run_id: str, remote_url: str, token: str, timeout: float = 30) -> Json:
  """Upload every committed revision of one run, safely repeatable."""
  base = _base_url(remote_url)
  cursor = 0
  samples = 0
  while True:
    batch = store.export_batch(run_id, after_revision=cursor, limit=500)
    _post_batch(base, run_id, token, batch, timeout)
    samples += len(batch["metrics"])
    next_revision = int(batch["next_revision"])
    if not batch["has_more"]:
      return {"run_id": run_id, "samples": samples, "revision": next_revision}
    if next_revision <= cursor:
      raise SyncError(f"local export made no progress at revision {cursor}")
    cursor = next_revision
