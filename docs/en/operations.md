# Operator guide

[Hybrid Harness](../../README.md) / Operations · [Trust boundaries](architecture.md) · [Security](../../SECURITY.md)

## Inspect a running service

Run `hybridctl doctor` to check installed versions, the state directory, disk space and dispatcher health. `SERVICE_UNAVAILABLE` is expected before starting the service. Start `hybridctl serve` and wait for `ready`. The process runs in the foreground. One-shot commands write JSON, errors go to stderr, and `status --watch` is a text dashboard.

```text
hybridctl call --project PROJECT_ID capabilities
hybridctl status --project PROJECT_ID --watch
hybridctl status --run RUN_ID --json
hybridctl cost --run RUN_ID
hybridctl report --run RUN_ID
hybridctl monitor --run RUN_ID
```

Exit the watch with Ctrl+C. Read the local HTML at the returned path. An offline snapshot can be stale. Use `status` to check the current run. For paged results, pass `--cursor` with the previous `next_cursor` and select a `--limit` from 1 to 100. `hybridctl stop` affects every project served from that state directory.

## Authorize a paid provider

Skip this section for the mock demos. The packaged application can enable one live project per dispatcher. Other projects stay in mock mode. The original Relay prototype has separate permissions, accounting and credentials.

1. With the mock dispatcher running, register your project and review the exact committed files. Preview with `hybridctl submit --project PROJECT_ID --file TASK_PATH --dry-run`. Inspect the goal, acceptance text, paths and actual file contents. A filter cannot determine whether you have permission to share the data.
2. Record `base_commit` and each `input_sha256`. A dependent task can show `DEPENDENCY_PENDING`. Once its predecessors have been accepted, use `hybridctl context --task TASK_ID` to inspect the effective input and feedback digests. A different input needs new consent.
3. Inspect unfinished work, then stop the service. Previously authorized work can resume on a live restart. Copy [the disabled policy template](../../templates/owner.example.toml) directly into your private state directory as `live.toml`. Keep the key separate.
4. Review the four policy sections below. The example has expired and deliberately lacks working grants and rates. Do not copy its limits as a recommendation.
5. Provide `DEEPSEEK_API_KEY` only to the dispatcher process using a trusted secret manager or the [interactive launch instructions](../operations.md#включение-прямого-api-пакета). Start `hybridctl serve --live-config ABSOLUTE_POLICY_PATH`. Startup contacts the provider for model verification. `hybridctl doctor --api` repeats this external check.
6. Confirm the project and mode using `capabilities`. Start with one approved synthetic task. Removing `--dry-run` from `submit` can now incur a charge. Check the result and ledger before raising concurrency.

| Policy section | Owner decisions |
| --- | --- |
| `approval` | Exact project and base commit, expiry with time zone, permitted input digests and read paths. Start with revisions disabled. Reviewer feedback needs a separate digest when sent externally. |
| `provider` | Exact model, worker cap, byte ceiling and a reliable upper bound on prompt overhead. Keep live mode off if you cannot justify that bound. |
| `tariff` | Account currency, matching model, date, version, source and confirmed decimal rates per million tokens for cache hits, misses and output. |
| `limits` | Daily, run and task caps in millionths of that currency, attempt cap and network retry cap. |

The ledger reserves conservatively before dispatch. It uses reported usage to estimate charges and tracks confirmed amounts separately. A value of 1000000 micros equals one currency unit. Daily budgets use Moscow time. Unsettled reservations survive a day change. Separate dispatchers, external Codex sessions, the Relay prototype and unrelated API calls fall outside this ledger.

## Recover a run

| Symptom | Action |
| --- | --- |
| Lost chat, terminal or wait timeout | Reconnect using the original environment and run ID. Read `status` and `get_events` before resubmitting. |
| Service unavailable | Confirm both terminals use the same OS user, installation, absolute state path and local network namespace. Start the dispatcher and wait for `ready`. |
| Dispatcher crashed | Start plain `serve` against the original state. Check local results, outstanding approvals and costs before enabling live work again. |
| `review_pending` | Inspect `review-packet --run RUN_ID` and follow the [review guide](tasks.md). A passing test alone does not approve an ordinary task. |
| `needs_context` | Review the additional read grant. Use a new idempotency key and preview `hybridctl retry --run RUN_ID --file TASK_PATH --dry-run`. |
| Changed Git HEAD | Preview `hybridctl refresh --run RUN_ID --dry-run`. Plan again if a read file changed. Old approvals cannot authorize a different patch. |
| `usage_unknown` or ambiguous disconnect | Keep the reservation. Verify the exact attempt against provider records. Do not resend while the cost remains unknown. |
| HTTP 401 or 402 | Check account credentials or balance privately. Inspect pending attempts before restarting. |
| HTTP 429 | Respect the provider cooldown. Check capacity and remaining budget before increasing load. |
| `BLOCKED` on Python execution | Verify the profile and run `hybridctl doctor --prepare-sandbox` in the environment with WASI support. |
| Storage pressure | Inspect `hybridctl cleanup --project PROJECT_ID --dry-run`. The default retention interval is 86400 seconds. Only remove verified temporary trees. |

For `retry`, `refresh` and `cleanup`, review the preview before repeating the same command with `--apply` instead of `--dry-run`. To resume eligible tasks after resolving a blocker, use `hybridctl resume --run RUN_ID`. Cancel with `hybridctl cancel --task TASK_ID --reason "Stopped by owner"`. Cancellation preserves recorded charges.

After the provider confirms a specific cost, reconcile that exact attempt. Replace all capitalized placeholders, including the account currency. Use zero only if the provider confirms a zero charge.

```text
hybridctl cost --project PROJECT_ID --day YYYY-MM-DD
hybridctl reconcile --project PROJECT_ID --attempt ATTEMPT_ID --actual-micros N --currency CURRENCY --apply
hybridctl cost --run RUN_ID
```

## Upgrades and rollback

1. Record the installed version, environment, state location, unresolved charges and active runs. Stop the dispatcher. Keep the old wheel or environment.
2. Back up the entire private state directory, including artifacts and Git data, while the service is stopped. Check the backup and keep it outside all project roots.
3. Install into a separate environment. Test the new version on a copy in mock mode first. A different `HYBRID_HOME` selects a separate store. Pointing to a new directory does not transfer the queue.
4. Compare run counts, decisions, artifacts and outstanding reservations. Check managed client paths before returning to live use.
5. To roll back, stop the new dispatcher and restore the old environment with its matching pre-upgrade backup. Reconcile any provider activity since that snapshot before sending new work. Never start two dispatchers on copies of the same paid queue.

For version-specific migration details see [the release notes](../release.md) and [changelog](../../CHANGELOG.md).
