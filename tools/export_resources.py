"""Generate and validate the release schemas and the wheel's offline resources."""

import argparse
import json
import sys
import tomllib
from pathlib import Path

from jsonschema import Draft202012Validator

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from hybrid_harness import contracts, demo  # noqa: E402


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    errors = []

    def store(name, content):
        path = ROOT / name
        if args.check:
            if not path.exists() or path.read_bytes() != content:
                errors.append(str(name))
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)

    def json_bytes(data):
        return (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode()

    def export(name, data):
        store(name, data)
        store(Path("src/hybrid_harness/resources") / name, data)

    for name, schema in contracts.SCHEMAS.items():
        Draft202012Validator.check_schema(schema)
        export(f"schemas/{name}.v1.json", json_bytes({
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "title": f"Hybrid Harness {name} v1", **schema,
        }))
    for schema in contracts.TOOLS.values():
        Draft202012Validator.check_schema(schema)
    export("schemas/tools.v1.json", json_bytes(contracts.TOOLS))
    for scenario in ("shop", "load", "python"):
        example = demo.plan(scenario, f"example-{scenario}-v1")
        contracts.validate("batch", example)
        export(f"examples/{scenario}.json", json_bytes(example))
    single = (ROOT / "examples/discount.json").read_bytes()
    contracts.validate("task", contracts.decode(single))
    export("examples/discount.json", single)
    sample = contracts.decode(single)
    plan = {key: sample[key] for key in ("schema_version", "goal", "acceptance", "risk", "read_paths", "write_paths")}
    plan.update(idempotency_key="demo-planning-v1", test_profiles=[sample["test_profile"]])
    contracts.validate("plan-request", plan)
    export("examples/plan-request.json", json_bytes(plan))
    function_profile = {
        "schema_version": 1, "path": "calc.py", "function": "clamp",
        "cases": [{"args": args, "expected": result} for args, result in [
            ([-5, -3, 2], -3), ([0, -3, 2], 0), ([4, -3, 2], 2), ([0, 0, 0], 0),
            ([0, 1, -1], False), ([7, 7, 9], 7), ([9, 7, 9], 9),
        ]],
    }
    contracts.validate("function-profile", function_profile)
    export("examples/function-profile.json", json_bytes(function_profile))
    for path in (ROOT / "templates").rglob("*"):
        if path.is_file() and path.suffix in {".toml", ".md"}:
            body = path.read_bytes()
            if path.suffix == ".toml":
                tomllib.loads(body.decode())
            store(Path("src/hybrid_harness/resources") / path.relative_to(ROOT), body)
    if errors:
        raise SystemExit("Resource drift: " + ", ".join(errors))


if __name__ == "__main__":
    main()
