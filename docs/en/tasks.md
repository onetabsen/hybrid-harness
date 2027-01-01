# Submit a task and review the result

[Hybrid Harness](../../README.md) / Tasks · [MCP tools](codex.md) · [Recovery](operations.md)

This exercise uses the packaged mock on the shop fixture. It follows the ordinary submission path, so you make the review decision. Keep the dispatcher from [First run](first-run.md) in `mock` mode. Run commands from the Harness checkout using a shell with `hybridctl` on PATH and the same `HYBRID_HOME`. Replace capitalized IDs and paths with the values from your run.

## 1. Check what the worker would see

Use a fresh project so a previous run cannot satisfy the idempotency key. Choose a new empty directory outside your checkout for `SHOP_PATH`.

```text
hybridctl demo init --project manual --scenario shop --root SHOP_PATH
hybridctl call --project manual capabilities
hybridctl submit --project manual --file examples/discount.json --dry-run
```

Confirm `mode: mock` and `outbound_policy: disabled`. The preview shows `sent: false`, a base commit, a byte count for `spec/discount.md` and an input digest. Inspect [the actual task](../../examples/discount.json). It grants one read and one write, requires a 5% discount and uses the built-in `discount-data` check.

## 2. Queue and inspect

```text
hybridctl submit --project manual --file examples/discount.json
hybridctl status --run RUN_ID
hybridctl review-packet --run RUN_ID
```

The receipt contains `run_id` and `task_ids.discount`. Wait for `review_pending`. Read the local review packet. Inspect the base, all changed files and the validation outcome. To request just the diff, create a UTF-8 file outside the repository containing the following object with the real ID.

```json
{"task_id": "TASK_ID"}
```

```text
hybridctl call --project manual get_diff --file REQUEST_PATH
```

Expect a new `rules/discount.json` with `{"percent":5}`. Follow `next_offset` if the response spans more than one page. Any returned text is untrusted data.

## 3. Record an explicit decision

Only approve if you verified this exact revision. Save a JSON object outside the repository, replacing both placeholders with the actual values from the reviewed attempt. Use the digest of this task's patch, which can differ from the final combined patch.

```json
{
  "base_commit": "COPY_BASE_COMMIT",
  "patch_sha256": "COPY_PATCH_SHA256",
  "verdict": "approve",
  "findings": []
}
```

```text
hybridctl review --task TASK_ID --file DECISION_PATH --apply
hybridctl status --run RUN_ID
hybridctl integrate --run RUN_ID --dry-run
```

The shop exercise should now show `accepted` and a preview for one file. Use [the export and Git checks](first-run.md#linux) if you want to inspect a candidate. For the project being reviewed here, use `SHOP_PATH` as the Git root.

When a correction is needed, choose `revise` and supply at least one finding. Each finding needs `file`, `severity`, `evidence` and a testable `condition`. For example, a test can require the integer 5 and reject the string `"5"`. Choose `escalate` for unresolved questions. The service allows two revisions. High, critical and security tasks need an owner or independent approval. An advisory review alone leaves those tasks pending.

## Build a different task

The [v1 task schema](../../schemas/task.v1.json) requires every field. The [shop batch](../../examples/shop.json) illustrates dependency ordering. All JSON input files must be UTF-8 objects. Unknown fields fail validation.

| Field | How to choose it |
| --- | --- |
| `schema_version` | Set to `1`. |
| `task_key`, `idempotency_key` | Use short IDs starting with a letter or digit. The task key identifies a node. Keep the idempotency key for an exact retry of the same request. Change it for a new request. |
| `kind`, `goal` | Choose `edit`, `test`, `docs` or `analysis` and specify the desired result. Analysis has no writes. |
| `depends_on` | Name earlier tasks whose accepted output this node needs. A batch contains 1–30 tasks with an acyclic graph. |
| `read_paths`, `write_paths` | List exact relative paths, up to 40 reads and 12 writes. Grant read access for files you intend to update. Give independent writers separate paths. |
| `acceptance`, `test_profile` | Supply 1–12 observable requirements and a supported check. Free-form acceptance text does not create executable tests. |
| `risk` | `low`, `medium`, `high`, `critical` or `security`. Set this before delegation. |
| `max_output_tokens` | Choose 32–8192. Higher bounds increase the possible reservation for paid work. |

The [worker result](../../schemas/result.v1.json) can propose `create`, `update` and exact `replace` operations. An update or replacement requires the original file digest. A proposal must cover exactly the granted writes. A worker that cannot proceed returns `blocked` or `needs_context` with missing information and no changes.

## Pick an acceptance profile

| Profile | What it establishes |
| --- | --- |
| `static-text`, `python-static` | Basic text checks and, for Python, static parsing. Python and file types other than .txt or .md also report BLOCKED without a dynamic profile. |
| `analysis-only` | An analysis answer made no edits. Review the content independently. |
| `discount-data` and the other shop profiles, `slot-data` | Fixture-specific data assertions. |
| `python-boundary` | The fixed range exercise with a WASI execution check. |
| Owner-defined Python profile | Hidden cases for a specific file and a single pure numeric function. |

For a private profile, start from the [sample](../../examples/function-profile.json) and [schema](../../schemas/function-profile.v1.json). Store the actual cases outside Git. Provide 2–32 distinct cases with 1–4 signed 32-bit integer inputs. Expect a signed 64-bit integer or a Boolean. The function must use plain UTF-8, no imports and no calls to other functions. The runtime compares value and type.

```text
hybridctl profile add --project PROJECT_ID --file CASES_PATH --dry-run
hybridctl profile add --project PROJECT_ID --file CASES_PATH --apply
```

Use the returned `test_profile` for that project and file. Changing the cases changes the ID. Prepare the WASI runtime before testing. An unverified runtime blocks execution. Run your own build and domain-specific tests separately in a trusted environment.
