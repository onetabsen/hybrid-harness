# First run from source

[Hybrid Harness](../../README.md) / First run · [Next, review a task](tasks.md)

Start in a checkout of this repository. Use Git and 64-bit CPython 3.12 or 3.13 with pip and venv. Pick one platform below. These installation steps need access to the Python package index. For a disconnected machine use the [release kit](../../README.md#try-013-without-a-model-key).

Use a fresh virtual environment and a private state directory outside the clone. The demo creates a separate Git repository in a temporary directory. Run the two terminals as the same OS user, from the same directory. If you already use these paths, choose a fresh pair in both terminals.

## Linux

In terminal 1, install the package, inspect the environment and start the dispatcher.

```sh
set -eu
python3 -m venv "$HOME/.venvs/hh-demo"
. "$HOME/.venvs/hh-demo/bin/activate"
python -m pip install --only-binary=:all: -r requirements.lock
python -m pip install --no-deps .
python -m pip check
export HYBRID_HOME="$HOME/.hh-demo-state"
hybridctl doctor
hybridctl serve
```

Wait for `"status": "ready"` and `"mode": "mock"`. In terminal 2 run the following block.

```sh
set -eu
. "$HOME/.venvs/hh-demo/bin/activate"
export HYBRID_HOME="$HOME/.hh-demo-state"
demo="$(mktemp -d)"
hybridctl demo init --project shop --scenario shop --root "$demo/shop"
hybridctl demo run --project shop --provider mock --workers 5 --wait --timeout 300 > "$demo/run.json"
run="$(python -c 'import json,sys; print(json.load(open(sys.argv[1]))["run_id"])' "$demo/run.json")"
hybridctl status --run "$run"
hybridctl report --run "$run"
hybridctl monitor --run "$run"
hybridctl integrate --run "$run" --dry-run
```

Inspect the returned file list. To export the patch and verify that it applies cleanly, use the same second shell.

```sh
hybridctl integrate --run "$run" --apply > "$demo/candidate.json"
patch="$(python -c 'import json,sys; print(json.load(open(sys.argv[1]))["path"])' "$demo/candidate.json")"
git -C "$demo/shop" apply --stat "$patch"
git -C "$demo/shop" apply --check "$patch"
git -C "$demo/shop" status --porcelain
```

## Windows

In PowerShell terminal 1, use a short path on a local disk. If any installation command fails, stop and fix it before starting the service.

```powershell
$venv = Join-Path $env:LOCALAPPDATA 'HH-Demo'
python -m venv $venv
$py = Join-Path $venv 'Scripts\python.exe'
& $py -m pip install --only-binary=:all: -r requirements.lock
& $py -m pip install --no-deps .
& $py -m pip check
$env:HYBRID_HOME = Join-Path $env:LOCALAPPDATA 'HH-Demo-State'
$ctl = Join-Path $venv 'Scripts\hybridctl.exe'
& $ctl doctor
& $ctl serve
```

Wait for the dispatcher to report `ready` in `mock` mode. In PowerShell terminal 2, keep the same paths.

```powershell
$env:HYBRID_HOME = Join-Path $env:LOCALAPPDATA 'HH-Demo-State'
$ctl = Join-Path $env:LOCALAPPDATA 'HH-Demo\Scripts\hybridctl.exe'
$demo = Join-Path ([IO.Path]::GetTempPath()) ([guid]::NewGuid().ToString())
$repo = Join-Path $demo 'shop'
& $ctl demo init --project shop --scenario shop --root $repo
$result = & $ctl demo run --project shop --provider mock --workers 5 --wait --timeout 300 | ConvertFrom-Json
if ($result.status -ne 'accepted') { throw "Check run $($result.run_id)" }
$run = $result.run_id
$result | Select-Object status, counts, mock_calls, revisions, http_calls
& $ctl report --run $run
& $ctl monitor --run $run
& $ctl integrate --run $run --dry-run
```

After reviewing the file list, export and check the candidate in terminal 2.

```powershell
$candidate = & $ctl integrate --run $run --apply | ConvertFrom-Json
if (!$candidate.path -or $candidate.merged) { throw 'Check candidate output' }
git -C $repo apply --stat $candidate.path
git -C $repo apply --check $candidate.path
git -C $repo status --porcelain
```

## Reading the result

- `counts.accepted` should be 6, `mock_calls` 7, `revisions` 1 and `http_calls` 0. The number of simultaneously active workers can vary.
- Open the local HTML file at the path printed by `monitor`. Find `discount` and compare the two attempts. The first proposed 6. The test required 5.
- `integrate --apply` creates a patch and a manifest in private storage. The receipt says `merged: false`. A clean demo prints nothing for the last two Git commands. Neither command changes the repository.
- The demo approves known fixtures automatically. A [manual submission](tasks.md) waits for an explicit review even after a successful check.

## Other scenarios

From terminal 2 on Linux, while the mock service is running, try a separate 30-task fixture.

```sh
hybridctl demo init --project load --scenario load --root "$demo/load"
hybridctl demo run --project load --provider mock --workers 30 --wait --timeout 300
```

Compare `barrier.target`, `mock_peak` and `http_calls`. The 30-worker run needs 30 dispatcher slots. For a second run use `--workers 5 --idempotency-key load-five`. Skip `demo init` for an existing registration.

The `python` fixture needs the optional WASI packages. Stop the service, install `python -m pip install --only-binary=:all: -r requirements-sandbox.lock` in the same environment, then run `hybridctl doctor --prepare-sandbox`. Wait for `PASS` before restarting. Choose `--scenario python` and one worker. A missing runtime reports `BLOCKED` for execution. The shop and load checks use data only.

## Finish or reconnect

Use `hybridctl stop` in terminal 2 (PowerShell users can run `& $ctl stop`). Saving the state directory and the demo checkout lets you resume with the same `HYBRID_HOME` and `hybridctl status --run RUN_ID`. Reusing an idempotency key can return the original run. Give a deliberate new run a fresh key.

If the client times out, inspect the run first. The dispatcher can keep working after the wait ends. See [recovery](operations.md#recover-a-run) for other failures.
