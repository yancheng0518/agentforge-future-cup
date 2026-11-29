"""Single-event-loop DAG selection and run-scoped write reservations."""

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import cache
from statistics import median

from .storage import encode


STRATEGY_VERSION = "dag-priority@1"


def _workload(task):
    reads = task.get("effective_reads")
    return encode([sorted(task.get("required_capabilities", [])), len(task["write_paths"]),
                   None if reads is None else len(reads)])


def freeze_worker_estimates(runs, model, endpoint):
    """Use only observed successful rolling work on the same configured model."""
    samples = defaultdict(list)
    for run in runs:
        config = run.get("model_config", {})
        if (run.get("execution_policy") != "rolling-v1" or run["status"] != "succeeded"
                or config.get("model") != model or config.get("base_url") != endpoint):
            continue
        for task in run.get("task_graph", []):
            elapsed = task.get("worker_elapsed_ms")
            if task["status"] == "succeeded" and type(elapsed) is int and elapsed > 0:
                samples[_workload(task)].append(elapsed)
    return {key: int(median(values)) for key, values in samples.items() if len(values) >= 3}


def _rolling_ranks(pending, run, at):
    estimates = run.get("rolling_worker_estimates_ms", {})
    durations = {task["id"]: estimates.get(_workload(task)) for _, task in pending}
    if not durations or any(duration is None for duration in durations.values()):
        return {}
    downstream = {identity: [] for identity in durations}
    for _, task in pending:
        for dependency in task["depends_on"]:
            if dependency in downstream:
                downstream[dependency].append(task["id"])

    @cache
    def remaining(identity):
        return durations[identity] + max((remaining(child) for child in downstream[identity]), default=0)

    result = {}
    for _, task in pending:
        if "ready_at" not in task:
            continue
        waiting = max(0, int((at - datetime.fromisoformat(task["ready_at"])).total_seconds() * 1000))
        result[task["id"]] = {"critical_path_ms": remaining(task["id"]), "ready_wait_ms": waiting,
                             "score_ms": remaining(task["id"]) + waiting}
    return result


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
    reads: frozenset[str] | None = frozenset()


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

    def reserve_ready(self, run, graph, dispatch_number, profile_tokens):
        """Occupy compatible ready work while prior dispatches are still active."""
        return self._reserve_ready(run, graph, dispatch_number, profile_tokens, serial=False)

    def reserve_serial(self, run, graph, dispatch_number, profile_tokens):
        """Reserve one task in approved plan order, subject to the same guards."""
        return self._reserve_ready(run, graph, dispatch_number, profile_tokens, serial=True)

    def _reserve_ready(self, run, graph, dispatch_number, profile_tokens, *, serial):
        run_id = run["id"]
        occupied = [reservation for reservation in self.reservations if reservation.run_id == run_id]
        counts = Counter(item.profile for item in self.reservations if item.profile is not None)
        status = {task["id"]: task["status"] for task in graph}
        pending = [(index, task) for index, task in enumerate(graph) if task["status"] == "pending"]
        worker_limit = 1 if serial else run["budget"]["max_parallel"]
        ranks = {}
        if not serial:
            if run.get("rolling_worker_estimates_ms"):
                ranks = _rolling_ranks(pending, run, datetime.now(timezone.utc))
            pending.sort(key=lambda pair: (-ranks.get(pair[1]["id"], {}).get("score_ms", 0), -pair[1]["priority"], pair[0]))
        selected = []
        decisions = [
            {"task_id": task["id"], "graph_order": index, "ready": False,
             "dependencies": task["depends_on"], "priority": task["priority"],
             "outcome": "deferred", "reason": "repair_scope"}
            for index, task in enumerate(graph) if task["status"] == "repair_scope"
        ]
        for index, task in pending:
            waiting = [dependency for dependency in task["depends_on"] if status[dependency] != "succeeded"]
            decision = {"task_id": task["id"], "graph_order": index, "ready": not waiting,
                        "dependencies": task["depends_on"], "priority": task["priority"], "outcome": "deferred"}
            decision.update(ranks.get(task["id"], {}))
            decisions.append(decision)
            if waiting:
                decision.update(reason="dependency_pending", waiting_on=waiting)
                continue
            eligible, options, profile = choose_profile(task, run.get("profile_snapshot", []), counts, profile_tokens)
            decision["profiles"] = options
            writes = frozenset(path.casefold() for path in task["write_paths"])
            scope = task.get("effective_reads")
            reads = None if scope is None else frozenset(path.casefold() for path in scope)
            candidate = Reservation(self.generation, run_id, dispatch_number, task["id"], writes, profile, reads)
            conflict = next((reason for item in occupied if (reason := _conflict(candidate, item))), None)
            if not eligible:
                decision["reason"] = "profile_mismatch"
            elif conflict:
                decision["reason"] = conflict
            elif len(occupied) >= worker_limit:
                decision["reason"] = "worker_limit"
            else:
                if profile is not None:
                    task.update(profile_id=profile[0], profile_version=profile[1], profile_sha256=profile[2])
                    counts[profile] += 1
                decision.update(outcome="selected", selected_profile_id=profile[0] if profile else None)
                selected.append((task, candidate))
                occupied.append(candidate)
        self.reservations.update(reservation for _, reservation in selected)
        return selected, sorted(decisions, key=lambda row: row["graph_order"])

    def release_run(self, run_id):
        self.release([item for item in self.reservations if item.run_id == run_id])


def _conflict(left, right):
    if left.writes & right.writes:
        return "write_conflict"
    if (left.writes and (right.reads is None or left.writes & right.reads)
            or right.writes and (left.reads is None or right.writes & left.reads)):
        return "read_write_conflict"
    return None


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
