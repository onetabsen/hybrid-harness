# Hybrid Harness

[По-русски](README.ru.md) · [First run](docs/en/first-run.md) · [Codex and MCP](docs/en/codex.md) · [Operations](docs/en/operations.md) · [Contributing](CONTRIBUTING.md) · [MIT license](LICENSE)

Hybrid Harness is a local task dispatcher for Git projects. Give each task a file list, dependencies and an acceptance check. Workers propose changes in parallel. You can inspect the evidence, ask for a revision and export a single patch **without changing the original checkout**.

Try it on a tiny shop. Five workers prepare rules for discounts, shipping, returns, rewards and stock. The first discount proposal says 6% when the specification says 5%. An independent check catches it. The summary task waits for the correction. You can inspect both attempts in the report.

| Shop demo | Expected result |
| --- | --- |
| Tasks accepted | 6 of 6 |
| Mock calls | 7, including one revision |
| Provider HTTP calls | 0 |
| Integration | A local `candidate.patch` and `candidate.json` on request |

## Try 0.1.3 without a model key

Use Git and 64-bit CPython 3.12 or 3.13 with pip and venv. The fastest offline check uses the [Windows and Linux x64 release](https://github.com/onetabsen/hybrid-harness/releases/tag/v0.1.3). Download `hybrid_harness-0.1.3-offline-x64.zip`, compare its SHA-256 with the release checksum and extract it to a new directory. For Linux use x86-64 with glibc.

Run from that directory. The verification script creates a temporary environment and writes demo results under `dist/evidence/`. It needs no Codex login.

```powershell
# Windows
python -I -B -X utf8 tools/verify_wheel.py --sandbox
```

```sh
# Linux
python3 -I -B -X utf8 tools/verify_wheel.py --sandbox
```

Open `dist/evidence/windows/demo-a-5/MONITOR.html` or `dist/evidence/linux/demo-a-5/MONITOR.html`. Omit `--sandbox` to skip the isolated Python exercise. The data checks still run. Repeating the check replaces the demo evidence.

**Working from a clone?** Follow the [two-terminal walkthrough](docs/en/first-run.md) to install from source, reproduce the shop run and check the patch against Git. The source checkout has no bundled dependency wheels.

## How a task reaches a patch

```mermaid
flowchart TD
    A["Owner CLI or project MCP client"] --> B["SQLite queue and dependency checks"]
    B --> C{"Worker mode"}
    C -->|Mock| D["Synthetic proposal"]
    C -->|Live| E["Check consent and reserve budget"]
    E --> F["DeepSeek API"]
    D --> G["Validate in a Git worktree"]
    F --> G
    G --> H{"Review exact revision"}
    H -->|Revise| B
    H -->|Accept| I["Recheck and export candidate"]
    H -->|Escalate| J["Owner decision"]
```

- **Stay local by default.** `hybridctl serve` starts the mock dispatcher. The mock implements fixtures. Arbitrary coding tasks require an appropriate executor. A live provider needs an explicit owner policy and separate credentials.
- **Resume work.** A foreground dispatcher keeps the queue moving when a client disconnects. Reconnect with the run ID. Uncertain provider charges stay reserved for reconciliation.
- **Review a specific change.** A decision binds to the base commit and patch digest. Integration rechecks accepted work. You decide whether to apply it.
- **Understand the limits.** Version 0.1.3 accepts batches of up to 30 tasks and schedules at most five workers per ordinary submission. The load demo can exercise 30 mock workers. Those figures do not measure simultaneous model calls or Codex sessions.

## Choose a guide

| Goal | English | Русский |
| --- | --- | --- |
| Install, run a demo and inspect the patch | [First run](docs/en/first-run.md) | [Начало работы](README.ru.md) |
| Attach Codex or another MCP client | [Integration and tools](docs/en/codex.md) | [Совместимость](docs/compatibility.md) |
| Write a task, inspect evidence and review it | [Task and review contracts](docs/en/tasks.md) | [CLI и монитор](docs/usage.md) |
| Understand state, isolation and failure handling | [Architecture](docs/en/architecture.md) | [Архитектура](docs/architecture.md) |
| Enable an external provider or recover a run | [Operator guide](docs/en/operations.md) | [Эксплуатация](docs/operations.md) |
| Reproduce checks, build or upgrade | [Development](CONTRIBUTING.md) · [Upgrades](docs/en/operations.md#upgrades-and-rollback) | [Сборка](docs/release.md) · [Проверки](docs/test-matrix.md) |

See [security guidance](SECURITY.md) before connecting a private repository. A worktree separates files. It cannot isolate a process that already has your OS permissions. The dispatcher runs a fixed set of checks and supports a restricted Python profile through WASI. It will not execute arbitrary build scripts from a project.

The older [Hybrid Relay prototype](BRIDGE_RU.md) uses `bridge.py`, `hybrid_relay` and the root `START_*.cmd` scripts. It has its own queue and permissions. Use `hybridctl` and the `hybrid` server for the packaged application.

[Release history](CHANGELOG.md) · [Third-party notices](THIRD_PARTY.md) · [CI workflow](.github/workflows/ci.yml)
