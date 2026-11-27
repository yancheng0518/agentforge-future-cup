"""Single-event-loop DAG selection and run-scoped write reservations."""

from collections import Counter
from dataclasses import dataclass
from functools import cache


STRATEGY_VERSION = "dag-priority@1"


def profile_key(profile):
    return profile["id"], profile["version"], profile["sha256"]


@dataclass(frozen=True)
class Reservation:
    generation: str
    run_id: str
    wave: int
    task_id: str
    writes: frozenset[str]
    profile: tuple | None


class AutonomousScheduler:
    def __init__(self, generation):
        self.generation = generation
        self.reservations = set()

    def reserve(self, run, graph, wave, profile_tokens):
        """Pick and occupy the whole wave without yielding to another run."""
        run_id = run["id"]
        if any(item.run_id == run_id for item in self.reservations):
            raise RuntimeError("A preceding DAG wave still holds reservations")
        pending, decisions = score_tasks(graph, wave)
        ready = [task for task in pending if decisions[task["id"]]["ready"]]
        ready.sort(key=lambda task: (-decisions[task["id"]]["score"], task["first_ready_wave"],
                                     decisions[task["id"]]["graph_order"]))
        counts = Counter(item.profile for item in self.reservations if item.profile is not None)
        profiles = run.get("profile_snapshot", [])
        chosen, reserved, occupied = [], [], set()
        for task in ready:
            decision = decisions[task["id"]]
            eligible, options, selected = choose_profile(task, profiles, counts, profile_tokens)
            writes = frozenset(path.casefold() for path in task["write_paths"])
            decision["profiles"] = options
            if not eligible:
                decision.update(outcome="deferred", reason="profile_mismatch")
            elif writes & occupied:
                decision.update(outcome="deferred", reason="write_conflict", overlapping_paths=sorted(writes & occupied))
            elif len(chosen) == run["budget"]["max_parallel"]:
                decision.update(outcome="deferred", reason="wave_limit")
            else:
                if selected is not None:
                    task.update(profile_id=selected[0], profile_version=selected[1], profile_sha256=selected[2])
                    counts[selected] += 1
                decision.update(outcome="selected", selected_profile_id=selected[0] if selected else None)
                reserved.append(Reservation(self.generation, run_id, wave, task["id"], writes, selected))
                chosen.append(task)
                occupied.update(writes)
        self.reservations.update(reserved)
        return chosen, reserved, list(decisions.values())

    def release(self, reservations):
        self.reservations.difference_update(reservations)

    def release_run(self, run_id):
        self.release([item for item in self.reservations if item.run_id == run_id])


def choose_profile(task, profiles, counts, profile_tokens):
    required = set(task.get("required_capabilities", ()))
    bound = task.get("profile_id")
    if not required and bound is None:
        return True, [], None
    options, eligible = [], []
    for profile in profiles:
        if bound is not None and bound != profile["id"]:
            continue
        key = profile_key(profile)
        missing = sorted(required - set(profile["capabilities"]))
        qualifies = profile["enabled"] and not missing
        detail = {"id": key[0], "version": key[1], "sha256": key[2], "eligible": qualifies,
                  "in_flight_tasks": counts[key], "missing_capabilities": missing, "enabled": profile["enabled"]}
        if profile_tokens is not None:
            detail["in_flight_reserved_tokens"] = profile_tokens.get(key, 0)
        options.append(detail)
        if qualifies:
            eligible.append(key)
    selected = min(eligible, key=lambda key: (counts[key], profile_tokens.get(key, 0) if profile_tokens is not None else 0,
                                              key[0]), default=None)
    return selected is not None, options, selected


def score_tasks(graph, wave):
    statuses = {task["id"]: task["status"] for task in graph}
    pending = {task["id"]: task for task in graph if task["status"] == "pending"}

    @cache
    def viable(task_id):
        return all(statuses.get(dep) == "succeeded" or dep in pending and viable(dep)
                   for dep in pending[task_id]["depends_on"])

    successors = {task_id: [] for task_id in pending}
    for task_id, task in pending.items():
        if viable(task_id):
            for dep in task["depends_on"]:
                if dep in successors:
                    successors[dep].append(task_id)

    @cache
    def remaining_edges(task_id):
        return max((1 + remaining_edges(child) for child in successors[task_id]), default=0)

    decisions = {}
    for index, task in enumerate(graph):
        task_id = task["id"]
        if task_id not in pending:
            continue
        waiting = [dep for dep in task["depends_on"] if statuses.get(dep) != "succeeded"]
        decision = decisions[task_id] = {"task_id": task_id, "ready": not waiting,
                                         "dependencies": task["depends_on"], "graph_order": index}
        if waiting:
            reason = "dependency_pending" if viable(task_id) else "dependency_unsuccessful"
            decision.update(outcome="deferred", reason=reason, waiting_on=waiting)
            continue
        first_wave = task.setdefault("first_ready_wave", wave)
        age, edges, priority = wave - first_wave, remaining_edges(task_id), task.get("priority", 0)
        decision.update(priority=priority, critical_path_edges=edges, ready_wait_waves=age,
                        first_ready_wave=first_wave, score=3 * priority + 2 * edges + age)
    return list(pending.values()), decisions
