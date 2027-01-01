# Connect Codex or an MCP client

[Hybrid Harness](../../README.md) / Clients · [Task tutorial](tasks.md) · [Operator guide](operations.md)

The installed `hybridctl` exposes a project-scoped MCP server over standard input and output. A separate foreground dispatcher owns the queue. Closing a chat disconnects its client. Stopping the dispatcher pauses processing for every project in that state directory.

## Add a project

1. Start `hybridctl serve` in the chosen environment. Keep the same OS user and `HYBRID_HOME` throughout.
2. In a separate terminal, open the root of a Git repository with an initial commit. Choose a unique project ID. The commands below use `sample-app`.
3. Register the repository and preview the client configuration. The first command registers the root. The second prints proposed edits.

```text
hybridctl init --project sample-app --root .
hybridctl codex install --project sample-app --profile compact --dry-run
```

Inspect the executable, project ID, local paths and the proposed changes to `.codex/config.toml`, `.codex/agents/` and `AGENTS.md`. Review these paths before committing configuration to a shared repository. When satisfied, run the same install command with `--apply` instead of `--dry-run`.

| Profile | Generated role templates |
| --- | --- |
| `compact` | Architect and reviewer |
| `full` | Architect, backend, interface, security, QA and integrator |

These are local role definitions. Client features and limits determine which roles can run. The installer leaves global settings and trust decisions with you.

## Verify the connection

Open a new Codex session in the project. Inspect `/mcp` and ask the `hybrid` server for `capabilities`. Compare its project ID, mode, permissions and limits with the direct project call.

```text
hybridctl call --project sample-app capabilities
```

For manual configuration, name the server `hybrid`. Choose STDIO and the absolute path to the installed `hybridctl` executable (`hybridctl.exe` on Windows). Pass `mcp`, `--project` and `sample-app` as three separate arguments. Supply the same absolute `HYBRID_HOME` if using a custom location. Keep provider keys out of client configuration. The server reserves stdout for protocol messages.

For a first read-only check, try this request.

> Call hybrid capabilities and get_status. Tell me which project is bound, which provider is active and which files the proposed task would need. Wait for my review before submitting work or calling an external model.

The `hybrid_relay` entry in this source repository belongs to the original prototype. It uses a different queue. Installing the package into a target repository registers `hybrid`.

## Project tools

The [13 input schemas](../../schemas/tools.v1.json) define the accepted arguments. Project identity comes from the authenticated connection. The CLI equivalent is `hybridctl call --project sample-app TOOL --file ARGS_PATH`. Omit the file for empty arguments.

| Tool | Purpose and inputs |
| --- | --- |
| `capabilities` | Get mode, protocol version, limits and enabled tools with an empty object. |
| `submit_task` | Queue one [task](../../schemas/task.v1.json). Save the receipt. |
| `submit_batch` | Queue a [task graph](../../schemas/batch.v1.json). |
| `get_status` | Filter by `run_id` or `state`. Page via `cursor` and `limit`. |
| `list_workers` | Inspect worker activity and waiting reasons with the same filters. |
| `get_events` | Follow `next_cursor`. Optional `timeout` allows up to 15 seconds of long polling. |
| `get_result` | Read result slices by `task_id`, optional `attempt_id`, `offset` and `limit`. |
| `get_diff` | Read verified diff slices. Keep the attempt fixed across pages. |
| `run_tests` | Recheck a `task_id` with the approved `test_profile`. |
| `record_review` | Supply `task_id` and a [decision](../../schemas/review.v1.json). An optional idempotency key supports replay. |
| `request_revision` | Include task ID, exact base, patch hash, findings and an idempotency key. |
| `cancel_task` | Supply task ID and a reason. Recorded charges remain. |
| `get_cost` | Filter by run, task or day and inspect reservations and recorded charges. |

## Optional Codex planning and review

These owner commands use a separate Codex CLI session when applied. Try a preview on a project with the relevant files. The [sample plan](../../examples/plan-request.json) expects the shop fixture. Use absolute input paths if you have changed directories.

```text
hybridctl codex plan --project shop --file examples/plan-request.json --model MODEL --dry-run
hybridctl codex review --project manual --task TASK_ID --model MODEL --dry-run
```

Choose an available model explicitly. Review the proposed input before sending it. To authorize one invocation, replace `--dry-run` with `--apply --approve-sha256 INPUT_SHA256` using the digest from that preview. The client must support the requested isolation and structured output. An external call can use your account allowance even with the dispatcher in mock mode.

Inspect generated plans before `submit --dry-run`. An automated review needs a pending proposal and matching revision. If the required identity and isolation metadata are absent, use the local review packet. Protocol metadata records the client's report, without provider attestation.

## Disconnect

While the dispatcher is running, preview removal with `hybridctl codex uninstall --project sample-app --dry-run`. Check the managed blocks and repeat with `--apply`. Resolve any local edits to managed sections manually. Restart the client and confirm the binding is gone. Queue history remains in the private state directory.
