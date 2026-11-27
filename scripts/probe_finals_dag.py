"""Check fixed DAG scheduling fixtures with a virtual clock and no product I/O."""

from argparse import ArgumentParser
from collections import Counter
from dataclasses import dataclass, field
from functools import cache
import json
from pathlib import Path


FIXTURE = Path(__file__).resolve().parents[1] / "benchmarks" / "autonomous" / "finals_dag_cases.json"


def load_cases():
    fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
    if fixture["schema_version"] != 1 or fixture["time_unit"] != "virtual_ms":
        raise ValueError("Unsupported DAG fixture format")
    return {case["id"]: case for case in fixture["cases"]}


@dataclass
class Run:
    id: str
    max_parallel: int
    tasks: list[dict]
    successful: set[str] = field(default_factory=set)
    first_ready: dict[str, tuple[int, int]] = field(default_factory=dict)
    completed_waves: int = 0
    active: dict | None = None

    @property
    def wave(self):
        return self.completed_waves + 1


def profile_key(profile):
    return profile["id"], profile["version"], profile["sha256"]


def profile_selection(task, profiles, reservations):
    required = set(task.get("required_capabilities", ()))
    bound = task.get("profile_id")
    if not required and bound is None:
        return None, {}, True
    eligible = [
        profile_key(profile)
        for profile in profiles
        if profile["enabled"] and required <= set(profile["capabilities"])
        and (bound is None or profile["id"] == bound)
    ]
    counts = Counter(reservations.values())
    selected = min(eligible, key=lambda key: (counts[key], key[0]), default=None)
    return selected, {key[0]: counts[key] for key in eligible}, selected is not None


def score_tasks(run, now):
    pending = [task for task in run.tasks if task["id"] not in run.successful]
    successors = {task["id"]: [] for task in pending}
    for task in pending:
        for dependency in task["depends_on"]:
            if dependency in successors:
                successors[dependency].append(task["id"])

    @cache
    def path_edges(task_id):
        return max((1 + path_edges(child) for child in successors[task_id]), default=0)

    decisions = {}
    for index, task in enumerate(run.tasks):
        task_id = task["id"]
        if task_id in run.successful:
            continue
        waiting_on = sorted(set(task["depends_on"]) - run.successful)
        decision = decisions[task_id] = {
            "ready": not waiting_on, "dependencies": task["depends_on"], "graph_order": index,
        }
        if waiting_on:
            decision.update(outcome="deferred", reason="dependency_pending", waiting_on=waiting_on)
            continue
        first_wave, first_ms = run.first_ready.setdefault(task_id, (run.wave, now))
        age = run.wave - first_wave
        priority = task.get("priority", 0)
        edges = path_edges(task_id)
        decision.update(priority=priority, critical_path_edges=edges, first_ready_wave=first_wave,
                        first_ready_ms=first_ms, ready_wait_waves=age, score=3 * priority + 2 * edges + age)
    return pending, decisions


def try_dispatch(run, strategy, now, profiles, reservations):
    pending, decisions = score_tasks(run, now)
    ready = [task for task in pending if decisions[task["id"]]["ready"]]
    if strategy == "policy":
        def policy_order(task):
            fields = decisions[task["id"]]
            return -fields["score"], fields["first_ready_wave"], fields["graph_order"]

        ready.sort(key=policy_order)

    chosen, owned = [], set()
    for task in ready:
        task_id = task["id"]
        decision = decisions[task_id]
        if len(chosen) == run.max_parallel:
            decision.update(outcome="deferred", reason="wave_limit")
            continue
        writes = {path.casefold() for path in task["write_paths"]}
        if writes & owned:
            decision.update(outcome="deferred", reason="write_conflict", overlapping_paths=sorted(writes & owned))
            continue
        profile, loads, eligible = profile_selection(task, profiles, reservations) if strategy == "policy" else (None, {}, True)
        decision["profile_loads"] = loads
        if not eligible:
            decision.update(outcome="deferred", reason="profile_mismatch")
            continue
        if profile is not None:
            reservations[run.id, run.wave, task_id] = profile
        chosen.append(task)
        owned.update(writes)
        decision.update(outcome="selected", selected_profile_id=profile[0] if profile else None,
                        started_ms=now, worker_finished_ms=now + task["duration_ms"],
                        wait_ms=now - decision["first_ready_ms"])

    snapshot = {"run": run.id, "wave": run.wave, "at_ms": now, "decisions": decisions}
    if chosen:
        task_ids = [task["id"] for task in chosen]
        end_ms = now + max(task["duration_ms"] for task in chosen)
        run.active = {"end_ms": end_ms, "tasks": task_ids}
        return snapshot, [run.id, now, end_ms, task_ids]
    return snapshot, None


def simulate(case, strategy):
    if strategy not in {"legacy", "policy"}:
        raise ValueError(f"Unknown strategy: {strategy}")
    runs = [Run(r["id"], r["max_parallel"], r["tasks"]) for r in case["runs"]]
    profiles = case.get("profiles", [])
    now, waves, snapshots, reservations = 0, [], [], {}
    while True:
        for run in runs:
            if run.active is None or run.active["end_ms"] != now:
                continue
            for task_id in run.active["tasks"]:
                run.successful.add(task_id)
                reservations.pop((run.id, run.wave, task_id), None)
            run.completed_waves += 1
            run.active = None

        for run in runs:
            if run.active is not None or len(run.successful) == len(run.tasks):
                continue
            snapshot, wave = try_dispatch(run, strategy, now, profiles, reservations)
            snapshots.append(snapshot)
            if wave is not None:
                waves.append(wave)

        active = [run.active["end_ms"] for run in runs if run.active is not None]
        if not active:
            break
        now = min(active)

    return {"waves": waves, "snapshots": snapshots, "makespan_ms": now,
            "unfinished": {run.id: [task["id"] for task in run.tasks if task["id"] not in run.successful] for run in runs},
            "remaining_profile_reservations": len(reservations)}


def check_expected(case, strategy, result):
    expected = case["expected"][strategy]
    errors = []
    if result["waves"] != expected["waves"]:
        errors.append({"field": "waves", "expected": expected["waves"], "actual": result["waves"]})
    if any(result["unfinished"].values()) or result["remaining_profile_reservations"]:
        errors.append({"field": "cleanup", "unfinished": result["unfinished"],
                       "remaining_profile_reservations": result["remaining_profile_reservations"]})
    for check in expected.get("decisions", []):
        matches = [snapshot["decisions"].get(check["task"], {}) for snapshot in result["snapshots"]
                   if (snapshot["run"], snapshot["wave"]) == (check["run"], check["wave"])]
        if len(matches) != 1 or any(matches[0].get(key) != value for key, value in check["fields"].items()):
            errors.append({"field": "decision", "expected": check, "actual": matches})
    return errors


def main():
    cases = load_cases()
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--case", action="append", choices=list(cases), help="Select case(s); default: all")
    args = parser.parse_args()
    outputs = []
    for case_id in args.case or cases:
        case = cases[case_id]
        for strategy in case["expected"]:
            result = simulate(case, strategy)
            errors = check_expected(case, strategy, result)
            outputs.append({"case": case_id, "strategy": strategy, "passed": not errors, "errors": errors, **result})
    print(json.dumps({"schema_version": 1, "mode": "virtual_clock_graybox", "time_unit": "virtual_ms",
                      "model_requests": 0, "docker_calls": 0, "results": outputs}, indent=2))
    return int(any(not output["passed"] for output in outputs))


if __name__ == "__main__":
    raise SystemExit(main())
