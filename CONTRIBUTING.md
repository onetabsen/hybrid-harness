# Contributing to Hybrid Harness

[Start here](README.md) · [Architecture](docs/en/architecture.md) · [Security reports](SECURITY.md) · [Сборка и проверки](docs/release.md)

Use a synthetic Git project to reproduce a bug. Describe the smallest input, your OS, Python and Git versions, the expected state and the actual error code. Remove paths, credentials, project names and provider content. Report security issues privately.

## Set up a checkout

Use a fresh virtual environment with CPython 3.12 or 3.13 and Git on PATH. From the repository root, activate that environment. All commands below use the activated Python. The [CI workflow](.github/workflows/ci.yml) runs on Windows and Ubuntu without model credentials.

```sh
python -m pip install --only-binary=:all: -r requirements-dev.lock
python -m pip install --no-deps --no-build-isolation .
python -m pip check
python -I -B tools/export_resources.py --check
python -m ruff check src tests tools
python -m mypy --no-incremental src/hybrid_harness
python -I -B -X utf8 check_bridge.py
python -I -B -X utf8 tools/check_upgrade.py
python -I -B -X utf8 -m pytest -q
```

Reinstall the local package after changing code before checking the installed CLI. `tools/check_codex.py` is an optional integration check with a local Codex CLI and a disposable profile. It uses synthetic inputs and no model turn.

## Where a change belongs

| Area | Source | Useful tests |
| --- | --- | --- |
| Queue, revisions and leases | [Store](src/hybrid_harness/orchestration/) · [Dispatcher](src/hybrid_harness/dispatch.py) | [Core](tests/core/) · [Restart and accounting](tests/faults/) |
| Provider access and reservations | [Providers](src/hybrid_harness/providers/) · [Billing](src/hybrid_harness/billing/) | [Provider tests](tests/providers/) |
| Versioned project tools | [Contracts](src/hybrid_harness/contracts.py) · [Service](src/hybrid_harness/service.py) | [MCP and IPC](tests/mcp/) |
| Candidate construction | [Workspace](src/hybrid_harness/workspace/) · [Validation](src/hybrid_harness/validation/) | [Git tests](tests/workspace/) · [End to end](tests/e2e/) |
| CLI and local HTML | [CLI](src/hybrid_harness/cli/) · [Monitor](src/hybrid_harness/monitor/) | [Monitor tests](tests/monitor/) |

If a contract changes, update the source definition, run `python -I -B tools/export_resources.py`, then review the generated files in `schemas/`, `examples/` and `src/hybrid_harness/resources/`. Edit templates under `templates/` and regenerate the packaged copies. Add a test for a rejected input as well as a positive case.

For documentation changes, try each new example against a clean mock instance and check relative links in both languages. If a new file goes in the repository root, check `MANIFEST.in` and the source archive allowlist in `tools/build_release.py`.

## Build and check an installable package

Use a clean checkout and a fresh `dist/wheelhouse`. Download wheels for the test platform, then build and check locally.

```sh
python -m pip download --only-binary=:all: --dest dist/wheelhouse -r requirements-sandbox.lock
python -I -B tools/build_release.py
python -I -B -X utf8 tools/verify_wheel.py --sandbox
```

The builder normalizes the source archive, builds a wheel from it, inspects package contents and writes checksums. The verifier installs into a disposable environment without using a package index. Inspect `dist/evidence/` locally. The cross-platform release ZIP requires the complete pinned set in [the wheel manifest](tools/wheelhouse-x64.sha256). A single-platform download is insufficient. See [the x64 release procedure](docs/release.md#готовый-zip-для-x64).

## Before a pull request

- Keep the change focused. Explain the behavior before and after the patch and include the commands you actually ran.
- Test the failure path, particularly after restarts, invalid inputs or missing approvals. Call out skipped platforms and optional components.
- Keep CI independent of paid providers. Label mock concurrency, HTTP concurrency and real model sessions separately.
- Check staged files and diffs. Exclude local state, credentials, raw responses, private prompts, reports, HTML captures and machine-specific client settings.

Вопросы и описания изменений можно писать по-русски. Приложите минимальный пример на вымышленных данных, версии среды и результат проверки. Сведения об уязвимостях передавайте приватно.
