"""Explicit outbound consent is separate from authentication and from repository config."""

import re
import time
import tomllib
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .billing import BudgetLimits, Ledger, Tariff
from .contracts import Obj, digest, identifier
from .errors import HarnessError
from .files import ensure_regular
from .providers import ContextPolicy, DeepSeekProvider


@dataclass(frozen=True)
class Authorization:
    project_id: str
    base_commit: str
    expires: float
    inputs: frozenset[str]
    allow_revisions: bool

    def check(self, job: Obj, context: dict[str, str], *, local_feedback: bool = False) -> str:
        fingerprint = digest({"task": job["task"], "context": context})
        if (job["project_id"] != self.project_id or self.expires <= time.time()
                or job["base_commit"] != self.base_commit
                or fingerprint not in self.inputs
                or (job.get("revision") and not self.allow_revisions)):
            raise HarnessError("CONSENT_REQUIRED", "No current approval covers this exact task and context")
        if job.get("revision") and not local_feedback:
            feedback = digest({"input_sha256": fingerprint, "revision_feedback": job.get("revision_feedback")})
            if feedback not in self.inputs:
                raise HarnessError("CONSENT_REQUIRED", "The reviewer supplied new outbound data")
        return fingerprint


def configure(path: Path, home: Path, credential: str) -> tuple[Authorization, DeepSeekProvider, Ledger]:
    """Only loaded by an explicitly enabled dispatcher. Paths and credentials never come from MCP."""
    ensure_regular(path)
    if path.resolve().parent != home.resolve():
        raise HarnessError("CONFIG_LOCATION", "Store the owner policy directly inside HYBRID_HOME")
    try:
        if path.stat().st_size > 32768:
            raise ValueError
        data = tomllib.loads(path.read_text(encoding="utf-8"))
        if set(data) != {"approval", "provider", "tariff", "limits"}:
            raise ValueError
        consent, settings = data["approval"], data["provider"]
        if set(consent) != {"project_id", "base_commit", "expires", "inputs", "allowed_paths", "allow_revisions"}:
            raise ValueError
        if set(settings) != {"model", "workers", "max_bytes", "prompt_overhead_tokens"}:
            raise ValueError
        if not isinstance(consent["inputs"], list) or not consent["inputs"] or type(consent["allow_revisions"]) is not bool:
            raise ValueError
        if not all(re.fullmatch(r"[a-f0-9]{64}", item) for item in consent["inputs"]):
            raise ValueError
        if not re.fullmatch(r"(?:[a-f0-9]{40}|[a-f0-9]{64})", consent["base_commit"]):
            raise ValueError
        expires = datetime.fromisoformat(consent["expires"])
        if expires.tzinfo is None or expires.timestamp() <= time.time():
            raise HarnessError("CONSENT_EXPIRED", "A future expiry with a timezone is required")
        approval = Authorization(
            identifier(consent["project_id"]), consent["base_commit"], expires.timestamp(),
            frozenset(consent["inputs"]), consent["allow_revisions"],
        )
        if not {"currency", "daily_micros", "run_micros", "task_micros"} <= data["limits"].keys():
            raise HarnessError("LIMITS_REQUIRED", "Specify daily, run and task budgets explicitly")
        tariff, limits = Tariff(**data["tariff"]), BudgetLimits(**data["limits"])
        if tariff.currency != limits.currency:
            raise HarnessError("currency_mismatch", "The account and budget currencies differ")
        if settings["model"] != tariff.model:
            raise HarnessError("tariff_required", "Confirm a tariff for this exact model")
        policy = ContextPolicy(allowed_paths=consent["allowed_paths"], allowed=True, max_bytes=settings["max_bytes"])
        provider = DeepSeekProvider(credential, policy=policy, model=settings["model"],
                                    prompt_overhead_tokens=settings["prompt_overhead_tokens"],
                                    max_concurrency=settings["workers"])
        return approval, provider, Ledger(tariff, limits)
    except (OSError, KeyError, TypeError, ValueError, OverflowError, AttributeError):
        raise HarnessError("INVALID_CONFIG", "Review the owner policy, tariff and limits") from None
