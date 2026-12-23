# waterdropblob

A tiny, local-first experiment tracker with a W&B/Trackio-shaped Python API, SQLite storage, and a live Alpine.js dashboard. The Python runtime uses only the standard library.

## Quick start

```python
import waterdropblob as wandb

run = wandb.init(
    project="image-models",
    group="resnet-ablation",
    name="resnet18-lr-1e-3",
    config={"learning_rate": 1e-3, "epochs": 10},
    tags=["baseline"],
    notes="First local run",
)

for step in range(10):
    wandb.log({"train/loss": 1.0 / (step + 1), "train/accuracy": step / 10}, step=step)

run.finish()
```

Launch the dashboard in another terminal:

```console
waterdropblob ui
# or, without installing the command:
python -m waterdropblob ui
```

Open the loopback URL printed at startup. Use `--no-open` to suppress the browser and `--port 0` to choose an available port.

## Python API

The intentionally small public surface is:

```python
init(project="default", name=None, group=None, config=None, dir=None, tags=None, notes=None, id=None, resume=None, remote=None, sync_timeout=30.0) -> Run
log(data, step=None) -> None
finish(exit_code=0) -> None
```

Both module-level calls and `run.log(...)` / `run.finish(...)` work. A run is also a context manager; leaving it because of an exception records a failed status.

- One implicit run is active per process. Finish it before calling `init()` again.
- History accepts mappings of nonempty string names to finite real numeric scalars. Booleans, media objects, NaN, and infinity are rejected rather than silently discarded.
- Configuration accepts finite JSON-serializable values. Tags and notes are metadata.
- Automatic steps start at zero. Explicit steps must be nonnegative and cannot move backward. Reusing the current step updates its values.
- Logging is batched on a background SQLite writer. `finish()` drains the writer, commits the terminal state, and reports deferred errors. It is safe to call more than once.
- Interpreter shutdown makes a best-effort flush; a hard crash can lose the last small batch.

Unsupported W&B/Trackio features are deliberately not accepted as silent no-ops. Network access is used only when `remote` or `WATERDROPBLOB_REMOTE` is explicitly configured.

Startup prints the run ID and local database path, plus the remote URL when sync is enabled. Finishing prints the run ID, status, revision, and remote acknowledgement. Resume preserves the original run metadata and last step:

```python
wandb.init(id="my-run-id", resume="allow", project="image-models")  # Create or reopen.
wandb.init(id="my-run-id", resume="must", project="image-models")   # Must already exist.
```

## Storage

By default, every local project shares one database:

```text
${XDG_STATE_HOME:-~/.local/state}/waterdropblob/waterdropblob.sqlite3
```

Override the directory with `init(dir=...)`, `waterdropblob ui --dir ...`, or `WATERDROPBLOB_DIR`. The explicit argument takes precedence over the environment variable.

Runs have stable UUIDs and monotonically increasing internal revisions. Metric rows are idempotently keyed by `(run_id, metric_name, step)` and stamped with their last-change revision. This makes revision-bounded export and retryable remote upload possible without changing the local API later.

SQLite WAL mode permits the dashboard to observe active runs. Use SQLite's backup mechanism for live backups rather than copying a database while it is being written.

## Continuous remote sync

Set a remote URL and write token before calling `init()`:

```console
export WATERDROPBLOB_REMOTE=https://metrics.example.com
export WATERDROPBLOB_WRITE_TOKEN=your-secret
```

Every local commit remains in SQLite first. A background sync worker exports new revisions to the remote server, so `log()` never performs network I/O. The outbox supports retries, offline logging, backpressure, and idempotent replay. `remote="off"` overrides the environment for a local-only run.

`finish()` drains local writes and waits up to `sync_timeout` seconds (30 by default) for the final remote acknowledgement. A failure raises `waterdropblob.SyncError` with the acknowledged and final revisions; the local run is still safely finished. Resume later to continue from the last acknowledged revision.

Sync checkpoints are stored locally in `sync_state` without the write token. The remote dashboard shows metrics while the run is still active and marks it finished only after the final revision arrives.

## Dashboard

The vendored Alpine.js application provides:

- Project and group filters, full-text run search, status filtering, and filtered select-all/select-none controls.
- One unified chart workspace: every selected run contributes curves to every applicable metric chart, with all metrics visible by default.
- A width-responsive chart grid with a 1–8 column slider (four columns on wide screens by default), a 3:2 aspect ratio, and per-chart fullscreen.
- Synchronized x-axis zoom and reset across every chart, with y-axis refitting and zoom preserved during live updates.
- A fullscreen run inspector for configuration, notes, latest values, and metadata, separate from right-hand chart layout and metric controls.
- Revision-aware batch chart loading with bounded server-side history caching and coalesced live refreshes.
- Browser-local persistence for selected runs, hidden metrics, column count, and drag-reordered metric charts.
- Responsive navigation, reconnecting/offline states, and accessible empty/error states.
- A local DarkQuark theme with no CDN assets, JavaScript build, or Python web framework.

The local `ui` server binds only to loopback, checks Host and Origin headers, and serves a read-only dashboard without login or tokens. It is not an ingestion server.

## Hosting

Run the public dashboard and authenticated ingestion server:

```console
WATERDROPBLOB_WRITE_TOKEN=your-secret waterdropblob serve \
  --dir /var/lib/waterdropblob \
  --host 0.0.0.0 \
  --port 8000
```

Dashboard and read API routes are public. `POST /api/v1/runs/{run_id}/batches` requires `Authorization: Bearer <write-token>`. Missing or invalid tokens are rejected, and local `ui` remains read-only.

Use HTTPS through a reverse proxy for real deployments. Do not expose the write token over public plain HTTP. Tokens are never written to SQLite, run configuration, URLs, or startup logs.

Backfill or repair an existing local run with the same idempotent ingestion path:

```console
WATERDROPBLOB_WRITE_TOKEN=your-secret \
  waterdropblob upload RUN_ID --remote https://metrics.example.com
```

## Nix

The flake packages the CLI and all dashboard assets, and runs the test suite during the build:

```console
nix build .
nix run . -- ui
nix flake check
```

The built command is also available at `result/bin/waterdropblob`. Use the usual UI options, for example `nix run . -- ui --port 0 --no-open`.

### Using it from another flake

Add Waterdropblob as an input, then use its package for the CLI or place it in a Python 3.14 environment for `import waterdropblob`:

```nix
{
  inputs = {
    nixpkgs.url = "github:nixos/nixpkgs/nixpkgs-unstable";
    waterdropblob = {
      url = "path:/home/woze/projects/waterdropblob";
      # For a published repository, use github:OWNER/waterdropblob instead.
      inputs.nixpkgs.follows = "nixpkgs";
    };
  };

  outputs = { nixpkgs, waterdropblob, ... }:
    let
      system = "x86_64-linux";
      pkgs = import nixpkgs { inherit system; };
      wdb = waterdropblob.packages.${system}.default;
      python = pkgs.python314.withPackages (_: [ wdb ]);
    in {
      devShells.${system}.default = pkgs.mkShell {
        packages = [
          wdb    # provides the waterdropblob command
          python # provides python with import waterdropblob available
        ];
      };
    };
}
```

For another `buildPythonPackage`, add the same `wdb` value to its `dependencies`. You can also run it directly without declaring an input:

```console
nix run path:/home/woze/projects/waterdropblob -- ui
```

## Development

```console
PYTHONPATH=src python -m unittest discover -s tests -v
ruff check src tests
basedpyright src
uv build
```

The vendored Alpine.js license is included at `src/waterdropblob/_static/vendor/alpine.LICENSE`.
