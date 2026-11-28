from agentforge.autonomous_scheduler import AutonomousScheduler, freeze_worker_estimates


def task(identity, reads, depends=(), elapsed=None):
    return {"id": identity, "priority": 0, "status": "pending", "write_paths": [f"{identity}.py"],
            **({"ready_at": "2026-11-28T00:00:00+00:00"} if not depends else {}),
            "effective_reads": reads, "depends_on": list(depends),
            "worker_elapsed_ms": elapsed}


def test_measured_critical_path_only_replaces_declared_order_for_supported_workloads():
    longer = [task("b", ["b.py", "input.py"], elapsed=value) for value in (300, 500, 660)]
    shorter = [task("a", ["a.py"], elapsed=value) for value in (50, 100, 150)]
    run = {"execution_policy": "rolling-v1", "status": "succeeded",
           "model_config": {"model": "deepseek-flash", "base_url": "https://api.deepseek.com"},
           "task_graph": [{**item, "status": "succeeded"} for item in longer + shorter]}
    estimates = freeze_worker_estimates([run], "deepseek-flash", "https://api.deepseek.com")
    assert sorted(estimates.values()) == [100, 500]
    assert freeze_worker_estimates([run], "another-model", "https://api.deepseek.com") == {}

    pending = [task("a", ["a.py"]), task("b", ["b.py", "input.py"]), task("c", ["c.py"], ["a"])]
    active = {"id": "current", "budget": {"max_parallel": 1}, "rolling_worker_estimates_ms": estimates}
    selected, decisions = AutonomousScheduler("current-gen").reserve_ready(active, pending, 1, None)
    assert selected[0][0]["id"] == "b"
    assert [item.get("critical_path_ms") for item in decisions] == [200, 500, None]

    pending[1]["effective_reads"] = None  # No matching historical workload.
    selected, decisions = AutonomousScheduler("next-gen").reserve_ready(active, pending, 1, None)
    assert selected[0][0]["id"] == "a"
    assert all("score_ms" not in item for item in decisions)
