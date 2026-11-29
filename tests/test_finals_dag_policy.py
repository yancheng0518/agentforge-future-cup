"""AF-D2 historical scheduler acceptance with no network or Docker."""

import asyncio
import json
from pathlib import Path
import sqlite3

import pytest

from test_autonomous_api import BUNDLE, client_for, make_app
from test_autonomous_engine import FakeModel, FakeSandbox, action, finish_run, make_engine, task
from agentforge.autonomous import AutonomousEngine
from agentforge.finishing_budget import FinishingBudgetReached
from agentforge.runtime import RuntimeErrorSafe


FIXTURE = Path(__file__).resolve().parents[1] / "benchmarks" / "autonomous" / "finals_dag_cases.json"
CASES = {case["id"]: case for case in json.loads(FIXTURE.read_text(encoding="utf-8"))["cases"]}


@pytest.fixture(autouse=True)
def historical_run_records(monkeypatch):
    persist = AutonomousEngine._persist_new_run

    def persist_historical(engine, run):
        # AF-D2 expectations use records written before mode metadata existed.
        run.pop("execution_policy", None)
        run.pop("collaboration_mode", None)
        return persist(engine, run)

    monkeypatch.setattr(AutonomousEngine, "_persist_new_run", persist_historical)


def assignments(run):
    return [
        {**task(row["id"], row["write_paths"], row["depends_on"]),
         **{field: row[field] for field in ("priority", "required_capabilities") if field in row}}
        for row in run["tasks"]
    ]


def controller_script(run, waves, *, finish=True):
    return [action("dispatch", tasks=assignments(run)), *([action("continue")] * (waves - 1)),
            *([action("verify"), action("finish")] if finish else [action("stop")])]


def dispatch_records(events):
    return [event["data"] for event in events if event["type"] == "dispatch"]


def decisions_by_id(dispatch):
    return {decision["task_id"]: decision for decision in dispatch["decisions"]}


@pytest.mark.parametrize("case_id", ["critical_path", "ready_age", "stable_ties", "write_conflict"])
def test_fixed_dag_through_dynamic_bundle_api(tmp_path, case_id):
    case = CASES[case_id]
    source = case["runs"][0]
    expected = case["expected"]["policy"]

    async def scenario():
        app, engine = make_app(tmp_path)
        engine.model = FakeModel(controller_script(source, len(expected["waves"])))
        engine.sandbox = FakeSandbox()
        durations = {row["id"]: row["duration_ms"] for row in source["tasks"]}

        async def work(_, assignment, __):
            await asyncio.sleep(durations[assignment["id"]] / 1000)
            return {"summary": "Local fixed-duration substitute", "files": {}}

        engine.model.work = work
        async with app.router.lifespan_context(app), client_for(app) as client:
            submitted = await client.post("/api/autonomous/runs", json={"bundle": BUNDLE,
                                          "budget": {"max_parallel": source["max_parallel"]}})
            assert submitted.status_code == 201, submitted.text
            run_id = submitted.json()["id"]
            await asyncio.wait_for(engine.tasks[run_id], 5)
            response = await client.get(f"/api/autonomous/runs/{run_id}")
            detail = response.json()
            assert response.status_code == 200 and detail["run"]["status"] == "succeeded"
            assert {"execution_policy", "collaboration_mode"}.isdisjoint(detail["run"])
            assert detail["run"]["completed_dag_waves"] == len(expected["waves"])
            waves = dispatch_records(detail["events"])
            assert [[task["id"] for task in wave["tasks"]] for wave in waves] == [row[-1] for row in expected["waves"]]
            assert [wave["wave"] for wave in waves] == list(range(1, len(waves) + 1))
            assert all(wave["schema_version"] == 1 and wave["run_id"] == run_id
                       and wave["strategy_version"] == "dag-priority@1" for wave in waves)
            for row in expected["decisions"]:
                decision = decisions_by_id(waves[row["wave"] - 1])[row["task"]]
                assert {name: decision[name] for name in row["fields"]} == row["fields"]
            by_result = {event["node_id"]: event for event in detail["events"] if event["type"] == "task_result"}
            by_dispatch = {event["data"]["wave"]: event for event in detail["events"] if event["type"] == "dispatch"}
            for event in by_result.values():
                result = event["data"]
                dispatch = by_dispatch[result["wave"]]
                assert dispatch["id"] < event["id"]
                assert dispatch["timestamp"] <= result["started_at"] <= result["worker_finished_at"] <= result["finished_at"]
            if case_id == "write_conflict":
                a, b, c, d = (by_result[node]["data"] for node in "ABCD")
                assert max(a["started_at"], c["started_at"]) <= min(a["worker_finished_at"], c["worker_finished_at"])
                assert max(a["finished_at"], c["finished_at"]) <= b["started_at"]
                assert max(a["finished_at"], b["finished_at"]) <= d["started_at"]
            assert not engine.scheduler.reservations and engine.admission.active == 0
            engine.runtime._post.assert_not_called()
            engine.runtime._command.assert_not_called()

    asyncio.run(scenario())


def test_failed_dependency_removes_entire_blocked_branch_from_critical_path(tmp_path):
    engine, run, model, _ = make_engine(tmp_path, [
        action("dispatch", tasks=[{**task("Failure"), "priority": 2}, task("Independent"),
                                  task("Joint", deps=["Failure", "Independent"]), task("Deep", deps=["Joint"])]),
        action("continue"),
        action("dispatch", tasks=[task("Invalid", deps=["Failure"])]),
        action("continue"), action("cancel", task_ids=["Joint", "Deep"]), action("stop"),
    ], {"Failure": RuntimeErrorSafe("Synthetic worker failure")}, budget={"max_parallel": 1})
    final = finish_run(engine, run)
    events = engine.store.events(run["id"])
    second = decisions_by_id(dispatch_records(events)[1])
    assert second["Independent"]["critical_path_edges"] == 0
    assert second["Joint"]["reason"] == second["Deep"]["reason"] == "dependency_unsuccessful"
    assert any("failed or cancelled" in event["message"] for event in events if event["type"] == "decision_rejected")
    assert any(event["type"] == "schedule_decision" for event in events)
    assert {row["id"]: row["status"] for row in final["task_graph"]} == {
        "Failure": "failed", "Independent": "succeeded", "Joint": "cancelled", "Deep": "cancelled",
    }
    assert model.work_ids == ["Failure", "Independent"]


def test_profile_mismatch_and_empty_decisions_do_not_grow_wait(tmp_path):
    engine, run, model, _ = make_engine(tmp_path, [
        action("dispatch", tasks=[{**task("Blocked"), "priority": 2, "required_capabilities": ["python"]}]),
        action("continue"), action("dispatch", tasks=[task("Unprofiled")]),
        action("continue"), action("cancel", task_ids=["Blocked"]), action("stop"),
    ])
    finish_run(engine, run)
    observed = [(event["type"], event["data"]["wave"], decisions_by_id(event["data"])["Blocked"])
                for event in engine.store.events(run["id"]) if event["type"] in {"dispatch", "schedule_decision"}]
    assert [(kind, wave, decision["ready_wait_waves"], decision["reason"]) for kind, wave, decision in observed] == [
        ("schedule_decision", 1, 0, "profile_mismatch"), ("schedule_decision", 1, 0, "profile_mismatch"),
        ("dispatch", 1, 0, "profile_mismatch"), ("schedule_decision", 2, 1, "profile_mismatch"),
    ]
    assert model.work_ids == ["Unprofiled"]


def test_explicit_binding_is_hard_and_token_load_breaks_equal_task_counts(tmp_path):
    profiles = [
        {"id": name, "version": 1, "sha256": name[0] * 64,
         "enabled": True, "capabilities": ["python"]}
        for name in ("a-primary", "b-secondary")
    ]
    profiles.append({"id": "broken", "version": 1, "sha256": "c" * 64,
                     "enabled": True, "capabilities": ["Python"]})
    tasks = [
        {**task("Bound"), "priority": 2, "required_capabilities": ["python"], "profile_id": "broken"},
        {**task("Eligible"), "required_capabilities": ["python"]},
    ]
    engine, run, model, _ = make_engine(tmp_path, [action("dispatch", tasks=tasks),
                                     action("cancel", task_ids=["Bound"]), action("stop")])
    engine.store.update_run(run["id"], profile_snapshot=profiles)
    model.profile_reserved_tokens = lambda: {("a-primary", 1, "a" * 64): 100}
    finish_run(engine, run)
    dispatch = dispatch_records(engine.store.events(run["id"]))[0]
    by_id = decisions_by_id(dispatch)
    assert dispatch["token_load_scope"] == "profile"
    assert by_id["Bound"]["reason"] == "profile_mismatch"
    assert by_id["Bound"]["profiles"][0]["missing_capabilities"] == ["python"]
    assert by_id["Eligible"]["selected_profile_id"] == "b-secondary"
    assert {row["id"]: row["in_flight_reserved_tokens"] for row in by_id["Eligible"]["profiles"]} == {
        "a-primary": 100, "b-secondary": 0, "broken": 0,
    }
    assert model.work_ids == ["Eligible"]


def test_cross_project_live_reservation_selects_less_loaded_frozen_profile(tmp_path):
    async def scenario():
        case = CASES["profile_load"]
        app, engine = make_app(tmp_path)
        # The project entry freezes an implementation snapshot before starting its worker.
        source = tmp_path / "backend" / "agentforge" / "fixture.py"
        source.parent.mkdir(parents=True)
        source.write_text("# isolated snapshot input\n", encoding="utf-8")
        engine.sandbox = FakeSandbox()
        scripts = {}
        held = {name: asyncio.Event() for name in ("Hold", "Choose")}
        release = {name: asyncio.Event() for name in held}
        model = FakeModel([])

        async def decide(run, _):
            return scripts[run["project_id"]].pop(0)

        async def prepare(run_id):
            # Freeze simple text without invoking the separate model intake phase.
            engine.store.update_run(run_id, bundle=BUNDLE, intake={"status": "ready"})
            return True

        async def work(run, assigned, _):
            task_id = assigned["id"]
            events = engine.store.events(run["id"])
            last = dispatch_records(events)[-1]
            assert task_id in [entry["id"] for entry in last["tasks"]]
            assert any(step["id"] == task_id for step in engine.store.steps(run["id"]))
            assert any(item.run_id == run["id"] and item.task_id == task_id for item in engine.scheduler.reservations)
            if task_id in held:
                held[task_id].set()
                await asyncio.wait_for(release[task_id].wait(), 5)
            return {"summary": "Fixed result", "files": {}}

        model.decide, model.work = decide, work
        engine.model = model
        engine._prepare_requirement = prepare
        async with app.router.lifespan_context(app), client_for(app) as client:
            profiles = []
            for spec in case["profiles"]:
                result = await client.post("/api/projects/profiles", json={
                    "name": spec["id"], "prompt": "Local fixture profile", "capabilities": spec["capabilities"],
                })
                assert result.status_code == 201, result.text
                profiles.append(result.json())
            stable = sorted(profiles, key=lambda profile: profile["id"])
            role_ids = {"profile-a": stable[0]["id"], "profile-z": stable[1]["id"]}
            projects = []
            for spec, waves in zip(case["runs"], [1, 2]):
                result = await client.post("/api/projects/import", json={"name": spec["id"], "files": BUNDLE["files"]})
                assert result.status_code == 201
                project = result.json()
                scripts[project["id"]] = controller_script(spec, waves, finish=False)
                projects.append(project)

            async def post(project):
                result = await client.post(f"/api/projects/{project['id']}/runs", json={
                    "base_revision_id": project["head_revision_id"], "requirement": "Fixed profile load fixture",
                    "idempotency_key": f"fixed-profile-{project['id']}", "budget": {"max_parallel": 1},
                    "profile_refs": [{"id": profile["id"], "version": profile["version"]} for profile in reversed(stable)],
                })
                assert result.status_code == 201, result.text
                return result.json()["id"]

            first = await post(projects[0])
            assert engine.store.run(first)["status"] != "failed", engine.store.run(first)["summary"]
            await asyncio.wait_for(held["Hold"].wait(), 5)
            second = await post(projects[1])
            await asyncio.wait_for(held["Choose"].wait(), 5)
            assert len(engine.scheduler.reservations) == engine.admission.active == 2
            release["Hold"].set()
            await asyncio.wait_for(engine.tasks[first], 5)
            release["Choose"].set()
            await asyncio.wait_for(engine.tasks[second], 5)
            observed = {name: dispatch_records(engine.store.events(run_id))
                        for name, run_id in zip(["first", "second"], [first, second])}
            for row in case["expected"]["policy"]["decisions"]:
                detail = observed[row["run"]][row["wave"] - 1]
                assert detail["token_load_scope"] == "run_only"
                decision = decisions_by_id(detail)[row["task"]]
                assert decision["selected_profile_id"] == role_ids[row["fields"]["selected_profile_id"]]
                assert {profile["id"]: profile["in_flight_tasks"] for profile in decision["profiles"]} == {
                    role_ids[profile]: count for profile, count in row["fields"]["profile_loads"].items()
                }
                assert all("in_flight_reserved_tokens" not in profile for profile in decision["profiles"])
            final = engine.store.run(second)
            assert final["status"] == "needs_human"
            assert final["task_graph"][0]["profile_sha256"] == stable[1]["sha256"]
            assert not engine.scheduler.reservations and engine.admission.active == 0
            engine.runtime._post.assert_not_called()
            engine.runtime._command.assert_not_called()

    asyncio.run(scenario())


@pytest.mark.parametrize("after_commit", [False, True])
def test_dispatch_receipt_fault_prevents_all_workers_and_releases_every_scope(tmp_path, monkeypatch, after_commit):
    plan = action("dispatch", tasks=[task("A", ["alpha.py"]), task("B", ["beta.py"])])
    engine, run, model, sandbox = make_engine(tmp_path, [plan])
    original_insert = engine.store._insert_event
    original_commit = engine.store.commit_run_evidence
    observed = []

    def insert(db, run_id, type, message, node_id=None, data=None):
        if type == "dispatch":
            saved = db.execute("SELECT COUNT(*) FROM steps WHERE run_id=?", (run_id,)).fetchone()[0]
            observed.append((saved, len(engine.scheduler.reservations), len(model.work_ids)))
            if not after_commit:
                raise sqlite3.OperationalError("forced failure before receipt write")
        return original_insert(db, run_id, type, message, node_id, data)

    def commit(run_id, patch):
        initial = len(observed)
        original_commit(run_id, patch)
        if after_commit and len(observed) != initial:
            raise sqlite3.OperationalError("forced failure after receipt commit")

    monkeypatch.setattr(engine.store, "_insert_event", insert)
    monkeypatch.setattr(engine.store, "commit_run_evidence", commit)
    final = finish_run(engine, run)
    events = engine.store.events(run["id"])
    assert observed == [(2, 2, 0)]
    assert final["status"] == "failed" and not model.work_ids and not sandbox.applied
    assert not engine.scheduler.reservations
    assert len(dispatch_records(events)) == int(after_commit)
    assert len([event for event in events if event["type"] == "task_interrupted"]) == 2 * int(after_commit)
    assert len(engine.store.steps(run["id"])) == 2 * int(after_commit)
    assert all(step["status"] == "failed" and "started_at" not in step for step in engine.store.steps(run["id"]))
    assert next(event for event in events if event["type"] == "wave_interrupted")["data"]["phase"] == "dispatch_persistence"


def test_worker_self_cancellation_discards_sibling_patch_and_releases_scopes(tmp_path):
    engine, run, model, sandbox = make_engine(tmp_path, [
        action("dispatch", tasks=[task("Return", ["alpha.py"]), task("Cancel", ["beta.py"])])
    ], {"Return": {"summary": "Staged result", "files": {"alpha.py": "changed"}}, "Cancel": asyncio.CancelledError()})
    with pytest.raises(asyncio.CancelledError):
        finish_run(engine, run)
    final = engine.store.run(run["id"])
    interruptions = [event["data"] for event in engine.store.events(run["id"]) if event["type"] == "task_interrupted"]
    assert final["status"] == "blocked" and set(model.work_ids) == {"Return", "Cancel"}
    assert len(interruptions) == 2 and all(row["worker_finished_at"] >= row["started_at"] for row in interruptions)
    assert not sandbox.applied and not engine.scheduler.reservations


def test_budget_reserved_worker_has_explicit_outcome_and_releases_scopes(tmp_path):
    engine, run, _, _ = make_engine(tmp_path, [action("dispatch", tasks=[task("Budget")])],
                                     {"Budget": FinishingBudgetReached("synthetic reserve boundary")})
    finish_run(engine, run)
    result = next(event["data"] for event in engine.store.events(run["id"]) if event["type"] == "task_result")
    assert result["status"] == "failed" and result["reason"] == "budget_reserved"
    assert not engine.scheduler.reservations
