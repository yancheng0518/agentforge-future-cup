"""Build the 69-unit evaluation matrix and bind it to a new runtime preflight."""

from __future__ import annotations

import argparse
import ast
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
import re


HERE = Path(__file__).resolve().parent
FIXTURE_DIR = HERE / "fixtures"
FIXED = ("fast-follow-up", "independent-quote", "uneven-inventory")
DECOMPOSITION = ("coupled-arithmetic", "invoice-chain", "independent-quote", "shared-interface")
REPAIRS = ("boundary-subtract", "cli-category-rule", "shared-priority-regression")
EXPECTED = {"identity": 1, "pilot": 4, "rolling": 24, "decomposition": 24, "repair": 6,
            "pressure": 3, "product": 5, "release": 2}
ROLLING_ARMS = ("wave", "rolling")
WORK_ARMS = ("single", "fixed-serial", "dynamic")
FREEZE_FIELDS = {
    "runtime_candidate", "source_manifest_sha256", "engine_version", "model", "docker", "budget_by_phase",
    "transport_rules", "environment", "qa_preflight_sha256", "private_suite_bindings_sha256",
}
SHA256 = re.compile(r"[a-f0-9]{64}")


def read_json(path):
    return json.loads(path.read_bytes())


def check(conditions, message):
    if not conditions:
        raise ValueError(message)


def digest_json(value):
    return sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def slots():
    plan = []

    def append(phase, block, task, arm, **fields):
        identity = "-".join((phase, str(block), task, arm))
        plan.append({"ordinal": len(plan) + 1, "id": identity, "phase": phase,
                     "block": block, "fixture": task, "arm": arm, **fields})

    append("identity", 1, "identity-probe", "official", measured_unit="http")
    for repetition, arms in enumerate((ROLLING_ARMS, ROLLING_ARMS[::-1]), 1):
        for position, arm in enumerate(arms, 1):
            append("pilot", repetition, FIXED[0], arm, position=position, eligible_for_default_claim=False)
    for repetition in range(1, 5):
        for offset, task in enumerate(FIXED):
            arms = ROLLING_ARMS if (repetition + offset) % 2 else ROLLING_ARMS[::-1]
            for position, arm in enumerate(arms, 1):
                append("rolling", repetition, task, arm, position=position)
    order_indices = ((0, 1, 2), (1, 2, 0), (2, 0, 1), (0, 2, 1),
                     (1, 0, 2), (2, 1, 0), (0, 1, 2), (1, 2, 0))
    for block, order in enumerate(order_indices):
        repetition, task_index = divmod(block, len(DECOMPOSITION))
        for position, index in enumerate(order, 1):
            append("decomposition", repetition + 1, DECOMPOSITION[task_index], WORK_ARMS[index], position=position)
    for index, task in enumerate(REPAIRS, 1):
        arms = ("fixed", "adaptive") if index % 2 else ("adaptive", "fixed")
        for position, arm in enumerate(arms, 1):
            append("repair", index, task, arm, position=position, paired_input="same-seeded-candidate", max_repair_rounds=2)
    for width in (1, 2):
        for position in range(1, width + 1):
            append("pressure", width, "coupled-arithmetic", f"project-{position}", simultaneous_group_size=width,
                   batch_tag=f"pressure-{width}")
    for block, task in enumerate(("persistent-ledger", "coupled-arithmetic", "standalone-duration"), 1):
        append("product", block, task, "native", entry="request" if block == 3 else "project-ui")
    append("product", 4, "flask-crud-filter", "web-native", entry="project-ui", base_version=1, saved_version=2)
    append("product", 5, "flask-status-summary", "web-native", entry="project-ui", base_version=2, saved_version=3,
           prerequisite_slot="product-4-flask-crud-filter-web-native")
    append("release", 1, "coupled-arithmetic", "clean-unpack", entry="project-ui", release_candidate_required=True)
    append("release", 2, "flask-crud-filter", "clean-unpack", entry="project-ui", release_candidate_required=True)
    return plan


def catalog():
    tasks, faults, inputs = {}, {}, {}
    for path in sorted(FIXTURE_DIR.glob("*.json")):
        content = read_json(path)
        inputs[path.name] = sha256(path.read_bytes()).hexdigest()
        for task in content.get("tasks", [content]):
            check(task["id"] not in tasks, "A fixture ID is duplicated")
            tasks[task["id"]] = task
        for fault in content.get("faults", []):
            check(fault["id"] not in faults, "A failure fixture ID is duplicated")
            faults[fault["id"]] = fault
    for path in sorted(HERE.glob("*.py")):
        inputs[path.name] = sha256(path.read_bytes()).hexdigest()
    return tasks, faults, inputs


def validate_task(task):
    files = task.get("base_files", {})
    for name, code in files.items():
        ast.parse(code, filename=name)
    sections = [task, *task.get("rounds", [])]
    for section in sections:
        for field in ("base_acceptance", "public_acceptance"):
            if field in section:
                ast.parse(section[field], filename=task["id"] + ":" + field)
    # Graph order is already topological, and each worker has a disjoint frozen output.
    seen, written = set(), set()
    for node in task.get("graph", []):
        targets = set(node["write_paths"])
        check(node["id"] not in seen and set(node["depends_on"]) <= seen, "Invalid dependency order")
        check(targets and not targets.intersection(written) and targets <= set(files), "Invalid worker write scope")
        check(set(node["read_paths"]) <= set(files), "A worker read path lacks an input source")
        check(node["objective_ids"] and node["acceptance_refs"], "Missing public task obligations")
        seen.add(node["id"])
        written.update(targets)


def matrix():
    plan = slots()
    tasks, faults, inputs = catalog()
    for task in tasks.values():
        validate_task(task)
    for fault in faults.values():
        task = tasks[fault["base_task"]]
        check(set(fault["candidate_patch"]) <= set(task["base_files"]), "A seeded candidate modifies undeclared files")
        for name, code in fault["candidate_patch"].items():
            ast.parse(code, filename=name)
    check(dict(Counter(row["phase"] for row in plan)) == EXPECTED, "Phase counts diverged from 69-unit plan")
    check(len({row["id"] for row in plan}) == 69, "The evaluated identity is duplicated")
    valid = set(tasks) | set(faults) | {"identity-probe"}
    valid.update(round_["id"] for task in tasks.values() for round_ in task.get("rounds", []))
    check(all(row["fixture"] in valid for row in plan), "A trial has no declared public input")
    rolling_first = Counter(row["arm"] for row in plan if row["phase"] == "rolling" and row["position"] == 1)
    check(rolling_first == {"wave": 6, "rolling": 6}, "Rolling order is unbalanced")
    return {"schema": "agentforge-rebaseline-matrix-v1", "counts": EXPECTED, "planned_units": 69,
            "classification": {"identity_requests": 1, "calibration_runs": 4,
                               "formal_evaluation_runs": 62, "clean_package_runs": 2},
            "slots": plan, "public_inputs_sha256": inputs, "requires_freeze": sorted(FREEZE_FIELDS)}


def bind(plan, context):
    check(FREEZE_FIELDS <= context.keys(), "Runtime and independent preflight bindings are incomplete")
    for field in ("runtime_candidate", "source_manifest_sha256", "qa_preflight_sha256", "private_suite_bindings_sha256"):
        check(isinstance(context[field], str) and SHA256.fullmatch(context[field]), f"Invalid binding: {field}")
    check(context["model"]["origin"] == "https://api.deepseek.com" and context["model"]["requested_model"] == "deepseek-flash",
          "Expected the official DeepSeek configuration")
    check(set(context["budget_by_phase"]) == set(EXPECTED), "Per-phase budgets have incomplete scope")
    for phase, limits in context["budget_by_phase"].items():
        fields = ("max_requests_per_unit", "max_tokens_per_unit", "max_wall_s_per_unit")
        check(all(type(limits.get(field)) is int and limits[field] > 0 for field in fields), "Invalid frozen budget: " + phase)
    check(context["budget_by_phase"]["identity"]["max_requests_per_unit"] == 1, "Identity probe must remain one request")
    return {**plan, "runtime_context": {field: context[field] for field in sorted(FREEZE_FIELDS)},
            "matrix_sha256": digest_json(plan), "execution_authorized": False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime-context", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    document = matrix()
    if args.runtime_context:
        document = bind(document, read_json(args.runtime_context))
    body = json.dumps(document, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        with args.output.open("x", encoding="utf-8", newline="\n") as stream:
            stream.write(body)
    else:
        print(body, end="")


if __name__ == "__main__":
    main()
