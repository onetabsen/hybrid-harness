"""Provider usage normalization shared by HTTP handling and the ledger."""

from collections.abc import Mapping
from typing import TypeGuard

from hybrid_harness.errors import HarnessError

MAX_TOKEN_COUNT = 2_147_483_647


def _counter(value: object) -> TypeGuard[int]:
    return type(value) is int and 0 <= value <= MAX_TOKEN_COUNT


def normalize_usage(usage: object) -> dict:
    if not isinstance(usage, Mapping):
        raise HarnessError("usage_missing", "The response has no usable token counters.")
    prompt = usage.get("prompt_tokens")
    completion = usage.get("completion_tokens")
    if not _counter(prompt) or not _counter(completion):
        raise HarnessError("usage_missing", "The response has no usable token counters.")
    if "total_tokens" in usage:
        total = usage["total_tokens"]
        if not _counter(total) or total != prompt + completion:
            raise HarnessError("usage_invalid", "The response has inconsistent token totals.")
    hit = usage.get("prompt_cache_hit_tokens")
    miss = usage.get("prompt_cache_miss_tokens")
    estimated = usage.get("pricing_estimated") is True
    if not _counter(hit) or not _counter(miss) or hit + miss != prompt:
        estimated = True
    if estimated:
        hit, miss = 0, prompt
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "prompt_cache_hit_tokens": hit,
        "prompt_cache_miss_tokens": miss,
        "pricing_estimated": estimated,
    }
