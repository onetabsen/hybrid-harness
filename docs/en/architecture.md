# Architecture and trust boundaries

[Hybrid Harness](../../README.md) / Architecture · [Task contracts](tasks.md) · [Operations](operations.md)

## Follow one task

A project client submits a graph to the local dispatcher. The dispatcher captures a Git base commit. Unsaved editor changes stay outside that snapshot. For the shop example the five rule tasks can run in parallel. The summary task sees their accepted changes only after every dependency succeeds.

```mermaid
flowchart TD
    Start["Task and committed inputs"] --> Q["Queued"]
    Q -->|Dependencies accepted| Run["Claim a generation and lease paths"]
    Run --> Gen["Get a structured proposal"]
    Gen --> V["Save response and validate"]
    V --> R{"Review the exact patch"}
    R -->|Approved| Done["Accepted"]
    R -->|Revision available| Q
    R -->|Escalated| Hold["Blocked"]
    Gen -->|Uncertain charge| Cost["Reconcile before retry"]
    Done --> End["Dependent work or candidate export"]
```

1. **Submission.** The [contracts](../../src/hybrid_harness/contracts.py) validate the request. The [store](../../src/hybrid_harness/orchestration/store.py) tracks dependencies, idempotency, ownership and leases. A bad graph fails as a unit. Conflicting paths across runs in one project wait for release.
2. **Dispatch.** A short transaction claims a generation. The [dispatcher](../../src/hybrid_harness/dispatch.py) prepares committed inputs plus accepted predecessors. Network waits occur outside the transaction. Live work also checks consent and reserves funds.
3. **Validation.** Save the response before checking it. The [workspace layer](../../src/hybrid_harness/workspace/) verifies exact paths and applies structured edits in a temporary Git worktree. [Validation](../../src/hybrid_harness/validation/) runs approved profiles. A billable response can still fail acceptance.
4. **Review.** `review_pending` exposes the evidence. A decision binds to the task's base commit and patch digest. A changed proposal requires a fresh decision. Expired generations cannot overwrite their replacements.
5. **Integration.** The [integrator](../../src/hybrid_harness/integration.py) rechecks inputs and accepted work before emitting the patch and manifest. Export and merge are separate decisions. The default branch remains untouched.
6. **Recovery.** Saved proposals can continue through local validation after restart. A corrupt artifact blocks the affected branch. Independent branches can continue. For a possibly paid call without confirmed usage, follow [reconciliation](operations.md#recover-a-run).

## Limits and observability in 0.1.3

| Limit | Meaning |
| --- | --- |
| 30 tasks | Maximum size of one graph. |
| 30 dispatcher slots by default | Shared capacity across runs. Configure with `serve --workers N`. |
| Up to 5 workers per ordinary submission | The service takes the smaller of five and available configured dispatcher capacity for the run limit. |
| 4 Git slots and 2 validation slots by default | Independently configurable with `--git-workers` and `--test-workers`. |
| 2 revisions | After the second correction, unresolved work needs a decision. |

`active` counts occupied attempts. `mock_peak` and `http_peak` measure different paths. The load fixture synchronizes a group of synthetic workers to test scheduling. It cannot establish provider throughput. The monitor cannot infer the amount or cost of work done in a separate Codex session.

## Private state

Each absolute `HYBRID_HOME` has a single dispatcher and ledger. Registered project roots must be distinct and cannot overlap the state directory. On Windows the default is `%LOCALAPPDATA%\HybridHarness`. On Linux it is `$XDG_STATE_HOME/hybrid-harness` or `$HOME/.local/state/hybrid-harness`. Use an owner-only local directory with mode 0700 on Linux.

| Path under the state directory | Contents |
| --- | --- |
| `state.sqlite3` and its WAL files | Registrations, task graph, attempts, receipts, budgets, event cursors and monitor records |
| `state.sqlite3.artifacts` | Larger content addressed by digest and scoped to a project |
| `data/` | Private Git stores and temporary worktrees |
| `projects/` | Reports, candidates, private tests, monitor snapshots and integration backups |
| `ipc-v1/` | Local endpoint, process lock and authentication keys |
| `wasm/` | Locally compiled interpreter cache |
| `live.toml` | Optional owner policy loaded only on explicit request |

## What remains trusted

- The CLI and project clients use different authenticated loopback channels. MCP gets one project's tools. A process with unrestricted access to the owner's files can bypass that separation. Use separate OS accounts for mutually untrusted operators.
- A Git worktree separates file changes. The dispatcher does not launch arbitrary repository build commands. Restricted Python checks use a verified WASI runtime with limits on memory, execution and output.
- Treat task text, repository files, model output and review comments as untrusted. Check data grants before network use and independently inspect the patch before applying it.
- The monitor, reports, policy, backups and local Git objects can contain sensitive project data. Keep them out of source control. See [security guidance](../../SECURITY.md).
