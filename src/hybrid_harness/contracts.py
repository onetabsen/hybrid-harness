"""Version 1 of the wire contracts, shared by CLI, service and MCP.

Tools receive *only* the described fields. Project identity comes from the
authenticated connection, never from a model-supplied argument.
"""

import hashlib
import json
import re
from collections.abc import Mapping
from typing import Any

from jsonschema import Draft202012Validator

from .errors import HarnessError

Obj = dict[str, Any]
MAX_WIRE = 512 * 1024
ID_RE = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$"
SHA_RE = r"^(?:[a-f0-9]{40}|[a-f0-9]{64})$"


def text(size: int, minimum: int = 1) -> Obj:
    return {"type": "string", "minLength": minimum, "maxLength": size}


def enum(*values: str) -> Obj:
    return {"type": "string", "enum": list(values)}


def obj(fields: Obj, optional: tuple[str, ...] = ()) -> Obj:
    return {
        "type": "object",
        "properties": fields,
        "required": [name for name in fields if name not in optional],
        "additionalProperties": False,
    }


def array(item: Obj, size: int = 30, minimum: int = 0, *, unique: bool = True) -> Obj:
    return {"type": "array", "items": item, "minItems": minimum, "maxItems": size, "uniqueItems": unique}


def integer(minimum: int, maximum: int) -> Obj:
    return {"type": "integer", "minimum": minimum, "maximum": maximum}


ID = {**text(64), "pattern": ID_RE}
SHA = {"type": "string", "pattern": SHA_RE}
DIGEST = {"type": "string", "pattern": "^[a-f0-9]{64}$"}
VERSION = {"type": "integer", "const": 1}
PATH = text(240)
_OPERAND = integer(-(2**31), 2**31 - 1)
FUNCTION_PROFILE = obj({
    "schema_version": VERSION, "path": PATH,
    "function": {**text(48), "pattern": "^[a-zA-Z][a-zA-Z0-9_]{0,47}$"},
    "cases": array(obj({
        "args": array(_OPERAND, 4, 1, unique=False),
        "expected": {"oneOf": [integer(-(2**63), 2**63 - 1), {"type": "boolean"}]},
    }), 32, 2),
})
TASK = obj({
    "schema_version": VERSION,
    "idempotency_key": ID,
    "task_key": ID,
    "kind": enum("edit", "test", "docs", "analysis"),
    "goal": text(5200),
    "depends_on": array(ID),
    "read_paths": array(PATH, 40),
    "write_paths": array(PATH, 12),
    "acceptance": array(text(700), 12, 1),
    "test_profile": ID,
    "max_output_tokens": integer(32, 8192),
    "risk": enum("low", "medium", "high", "critical", "security"),
})
BATCH = obj({"schema_version": VERSION, "idempotency_key": ID, "tasks": array(TASK, 30, 1)})
PLAN_REQUEST = obj({
    "schema_version": VERSION, "idempotency_key": ID, "goal": text(5200),
    "acceptance": array(text(700), 12, 1), "read_paths": array(PATH, 40), "write_paths": array(PATH, 12),
    "test_profiles": array(ID, 12, 1), "risk": TASK["properties"]["risk"],
})
CHANGE = {"oneOf": [
    obj({"operation": enum("create"), "path": PATH, "content": text(65536, 0)}),
    obj({"operation": enum("update"), "path": PATH, "base_sha256": DIGEST, "content": text(65536, 0)}),
    obj({"operation": enum("replace"), "path": PATH, "base_sha256": DIGEST, "old": text(8192), "new": text(8192, 0)}),
]}
RESULT = obj({
    "schema_version": VERSION,
    "outcome": enum("proposed", "blocked", "needs_context"),
    "summary": text(1500),
    "changes": array(CHANGE, 12),
    "assumptions": array(text(600), 12),
    "risks": array(text(600), 12),
    "missing": array(text(400), 12, 1),
}, ("missing",))
RESULT["allOf"] = [{
    "if": {"properties": {"outcome": {"const": "proposed"}}},
    "then": {"not": {"required": ["missing"]}},
    "else": {"required": ["missing"], "properties": {"changes": {"maxItems": 0}}},
}]
FINDINGS = array(obj({
    "file": PATH, "severity": enum("info", "low", "medium", "high", "critical"),
    "evidence": text(720), "condition": text(720),
}), 8)
REVIEW = obj({
    "base_commit": SHA, "patch_sha256": DIGEST,
    "verdict": enum("approve", "revise", "escalate"), "findings": FINDINGS,
})
REVIEW["allOf"] = [{
    "if": {"properties": {"verdict": {"const": "revise"}}},
    "then": {"properties": {"findings": {"minItems": 1}}},
}]
READ = obj({"task_id": ID, "attempt_id": ID, "offset": integer(0, 2**31 - 1), "limit": integer(1, 32768)},
           ("attempt_id", "offset", "limit"))
PAGE = {"cursor": integer(0, 2**31 - 1), "limit": integer(1, 100)}
STATUS = obj({"run_id": ID, "state": ID, **PAGE}, ("run_id", "state", *PAGE))
TOOLS = {
    "capabilities": obj({}),
    "submit_task": TASK,
    "submit_batch": BATCH,
    "get_status": STATUS,
    "list_workers": STATUS,
    "get_events": obj({"run_id": ID, "cursor": integer(0, 2**53 - 1), "limit": integer(1, 100),
                       "timeout": integer(0, 15)}, ("run_id", "cursor", "limit", "timeout")),
    "get_result": READ,
    "get_diff": READ,
    "run_tests": obj({"task_id": ID, "test_profile": ID}),
    "record_review": obj({"task_id": ID, "decision": REVIEW, "idempotency_key": ID}, ("idempotency_key",)),
    "request_revision": obj({"task_id": ID, "base_commit": SHA, "patch_sha256": DIGEST,
                             "findings": {**FINDINGS, "minItems": 1}, "idempotency_key": ID}),
    "cancel_task": obj({"task_id": ID, "reason": text(320)}),
    "get_cost": obj({"run_id": ID, "task_id": ID, "day": {"type": "string", "pattern": r"^\d{4}-\d{2}-\d{2}$"},
                     **PAGE}, ("run_id", "task_id", "day", *PAGE)),
}
SCHEMAS = {"task": TASK, "batch": BATCH, "result": RESULT, "review": REVIEW, "plan-request": PLAN_REQUEST,
           "function-profile": FUNCTION_PROFILE}
VALIDATORS = {key: Draft202012Validator(schema) for key, schema in (SCHEMAS | TOOLS).items()}


def encode(data: Any) -> bytes:
    try:
        return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    except (ValueError, TypeError, RecursionError, UnicodeError):
        raise HarnessError("INVALID_JSON", "Expected a finite UTF-8 JSON value") from None


def digest(data: Any) -> str:
    return hashlib.sha256(encode(data)).hexdigest()


def decode(raw: bytes | str, limit: int = MAX_WIRE) -> Any:
    def strict_dict(items: list) -> Obj:
        out: Obj = {}
        for key, value in items:
            if key in out:
                raise ValueError
            out[key] = value
        return out

    try:
        raw = raw if isinstance(raw, bytes) else raw.encode()
        if len(raw) > limit:
            raise HarnessError("TOO_LARGE", "JSON exceeds the request limit")
        value = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=strict_dict)
        encode(value)  # Reject unpaired surrogates, NaN and infinity.
        return value
    except (ValueError, TypeError, UnicodeError, RecursionError):
        raise HarnessError("INVALID_JSON", "Malformed JSON or repeated member") from None


def validate(name: str, data: Any) -> Obj:
    def has_float(value):
        if isinstance(value, dict):
            return any(has_float(v) for v in value.values())
        if isinstance(value, list):
            return any(has_float(v) for v in value)
        return isinstance(value, float)

    if name not in VALIDATORS:
        raise HarnessError("UNKNOWN_TOOL", "Unknown operation")
    if len(encode(data)) > MAX_WIRE:
        raise HarnessError("TOO_LARGE", "Request exceeds the size limit")
    if not isinstance(data, dict) or not VALIDATORS[name].is_valid(data) or has_float(data):
        # Do not echo any rejected values or attacker-supplied field names.
        raise HarnessError("INVALID_ARGUMENT", f"Payload does not match the {name} v1 schema")
    return data


def identifier(value: Any) -> str:
    if not isinstance(value, str) or not re.fullmatch(ID_RE, value):
        raise HarnessError("INVALID_ID", "Expected an ASCII identifier of 1–64 characters")
    return value


def as_batch(data: Mapping) -> Obj:
    if "tasks" in data:
        return validate("batch", data)
    task = validate("task", data)
    return {"schema_version": 1, "idempotency_key": task["idempotency_key"], "tasks": [task]}
