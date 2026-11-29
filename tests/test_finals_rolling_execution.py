"""Independent collaboration cases. Worker responses, image checks and acceptance use substitutes."""

import asyncio
from contextlib import asynccontextmanager, closing
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from unittest.mock import AsyncMock, Mock

import pytest

from test_autonomous_chat_integration import client_for
from test_engine import StubRuntime
from agentforge.app import create_app
from agentforge.autonomous_model import ModelTransportError
from agentforge.autonomous_sandbox import SandboxIntegrityError


ROOT = Path(__file__).resolve().parents[1]
FILES = {
    "alpha.py": "def value():\n    return 0\n",
    "beta.py": "def value():\n    return 0\n",
    "child.py": "def value():\n    return 0\n",
    "join.py": "def value():\n    return 0\n",
    "unrelated.py": "def value():\n    return -1\n",
}
RESULT_FILES = {
    "a": {"alpha.py": "def value():\n    return 10\n"},
    "b": {"beta.py": "def value():\n    return 20\n"},
    "c": {"child.py": "def value():\n    return 30\n"},
    "d": {"join.py": "def value():\n    return 40\n"},
}
SUITE = """import unittest
from bridge import call

class RecordedFixture(unittest.TestCase):
    def test_alpha(self):
        self.assertEqual(call("alpha", "value"), 10)

    def test_frozen_contract(self):
        self.assertEqual(call("join", "value"), 40)

    def test_completed_child(self):
        self.assertEqual(call("child", "value"), 30)

    def test_other_root_result(self):
        self.assertEqual(call("beta", "value"), 20)
"""
WEB_DEPENDENCY = {
    "dependency_id": "d" * 64,
    "image_id": "sha256:" + "a" * 64,
    "lock_sha256": "e" * 64,
    "requirements": ["Flask==3.1.3"],
}
WEB_FILES = {"app.py": "from flask import Flask\napp = Flask(__name__)\n"}
INTELLIGENT = "intelligent_collaboration"
SERIAL_FALLBACK = "serial_fallback"
LIMIT = 5


def task(identity, path, *, dependencies=(), reads=()):
    assignment = {
        "id": identity,
        "title": f"Task {identity}",
        "instructions": f"Update {path} according to the fixture",
        "write_paths": [path],
        "depends_on": list(dependencies),
    }
    if reads is not None:
        assignment["read_paths"] = list(reads)
    return assignment


def fixture_graph(*, declared_reads=True):
    graph = [
        task("a", "alpha.py"),
        task("b", "beta.py"),
        task("c", "child.py", dependencies=("a",)),
        task("d", "join.py", dependencies=("b", "c"), reads=("beta.py", "child.py")),
    ]
    if declared_reads:
        graph[0].update(objective_ids=["implement-alpha"], produces=[{"id": "alpha", "path": "alpha.py"}],
                        acceptance_refs=["test_alpha"])
        graph[2].update(consumes=[{"task_id": "a", "artifact_id": "alpha"}])
    else:
        for assignment in graph:
            assignment.pop("read_paths")
    return graph


def fingerprint(source):
    body = json.dumps(source, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return sha256(body.encode("utf-8")).hexdigest()


def task_results(data_dir, run_id):
    database = (data_dir / "autonomous/agentforge.sqlite3").resolve()
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as connection:
        rows = connection.execute(
            "SELECT id, body FROM events WHERE run_id=? ORDER BY id",
            (run_id,),
        ).fetchall()
    return [(event_id, data) for event_id, body in rows if (data := json.loads(body))["type"] == "task_result"]


def completed_task_ids(data_dir, run_id):
    return {event["node_id"] for _, event in task_results(data_dir, run_id)
            if event["data"]["status"] == "succeeded"}


class ControlledProjectModel:
    """Worker start and completion are observable on either side of the host commit."""

    def __init__(self, tasks, outputs=None):
        self.tasks = tasks
        self.outputs = {**RESULT_FILES, **(outputs or {})}
        self.started = {item["id"]: asyncio.Event() for item in tasks}
        self.release = {item["id"]: asyncio.Event() for item in tasks}
        self.returned = {item["id"]: asyncio.Event() for item in tasks}
        self.cancelled = {item["id"]: asyncio.Event() for item in tasks}
        self.late_returns = set()
        self.context = {}
        self.start_order = []
        self.active = set()
        self.peak_active = 0
        self.before_finish = None
        self.finish_probe_sent = False
        self.semantic_calls = 0
        self.plan_updates = []

    def track_additional_tasks(self, tasks):
        for assignment in tasks:
            for records in (self.started, self.release, self.returned, self.cancelled):
                records[assignment["id"]] = asyncio.Event()

    def config(self, budget):
        return {"simulation": True, "budget_output_limit": budget["max_output_tokens"]}

    async def prepare(self, run, feedback=None):
        return {
            "status": "ready",
            "summary": "Frozen Python assignment",
            "specification": "Update the authorized fixture modules",
            "assumptions": [],
            "files": {},
            "acceptance": SUITE,
        }

    async def review_contract(self, run, proposal):
        return {"passed": True, "summary": "Eligible fixture", "issues": []}

    async def decide(self, run, context):
        graph = run["task_graph"]
        if not graph:
            return {"action": "dispatch", "summary": "Initial fixture DAG", "tasks": deepcopy(self.tasks)}
        if self.plan_updates:
            return self.plan_updates.pop(0)
        completed = {item["id"] for item in graph if item["status"] == "succeeded"}
        if any(item["status"] == "pending" and set(item["depends_on"]) <= completed for item in graph):
            return {"action": "continue", "summary": "Run eligible fixture tasks"}
        if len(completed) != len(graph):
            return {"action": "stop", "summary": "Retain blocked fixture dependencies"}
        if self.finish_probe_sent:
            return {"action": "stop", "summary": "Retain stale verification evidence"}
        if run.get("verified_hash") == context["candidate_hash"]:
            if self.before_finish is not None:
                await self.before_finish(run)
                self.finish_probe_sent = True
            return {"action": "finish", "summary": "Finish verified fixture"}
        return {"action": "verify", "summary": "Verify the merged fixture"}

    async def work(self, run, assigned, context):
        identity = assigned["id"]
        self.context[identity] = deepcopy(context)
        self.start_order.append(identity)
        self.active.add(identity)
        self.peak_active = max(self.peak_active, len(self.active))
        self.started[identity].set()
        try:
            try:
                await self.release[identity].wait()
            except asyncio.CancelledError:
                self.cancelled[identity].set()
                if identity not in self.late_returns:
                    raise
                await self.release[identity].wait()
            output = self.outputs[identity]
            if isinstance(output, Exception):
                raise output
            return {"summary": f"Local fixture Worker {identity}", "files": deepcopy(output)}
        finally:
            self.active.remove(identity)
            self.returned[identity].set()

    async def review_final(self, run, context):
        self.semantic_calls += 1
        return {"passed": True, "summary": "Substitute semantic review", "issues": []}

    async def wait_started(self, identity):
        await asyncio.wait_for(self.started[identity].wait(), LIMIT)


@asynccontextmanager
async def workbench(tmp_path, tasks, *, web=False, outputs=None):
    data_dir = tmp_path / "data"
    app = create_app(ROOT, data_dir, StubRuntime())
    engine = app.state.autonomous_engine
    model = ControlledProjectModel(tasks, outputs)
    engine.model = model
    engine.runtime.settings.update(api_key="QA-SYNTHETIC-NO-OUTBOUND",
                                   model="qa-local-stub", base_url="https://example.invalid")
    if web:
        app.state.web_dependencies.resolve = Mock(return_value=deepcopy(WEB_DEPENDENCY))
    engine.runtime.health = AsyncMock(return_value={"model": {"configured": True},
                                                    "sandbox": {"available": True}})
    engine.runtime._post = Mock(side_effect=AssertionError("No model HTTP in this fixture"))
    async def inspect_image(args, *, timeout):
        expected = engine.runtime._docker_command(
            "image", "inspect", "--format", "{{.Id}}", WEB_DEPENDENCY["image_id"])
        assert web and args == expected and timeout == 15, "Unexpected subprocess or Docker command"
        return 0, WEB_DEPENDENCY["image_id"], ""

    engine.runtime._command = AsyncMock(side_effect=inspect_image)

    async def verify(run_id):
        run = engine.store.run(run_id)
        candidate = await engine.sandbox.read(run_id)
        digest = fingerprint(candidate)
        passed = candidate != FILES
        return {
            "status": "passed" if passed else "failed",
            "exit_code": 0 if passed else 1,
            "isolated": True,
            "container_invoked": True,
            "candidate_sha256": digest,
            "acceptance_sha256": sha256(run["bundle"]["acceptance"].encode()).hexdigest(),
            "test_count": run["acceptance_manifest"]["total_test_count"],
        }

    engine.sandbox.test = AsyncMock(side_effect=verify)
    try:
        async with app.router.lifespan_context(app), client_for(app) as client:
            try:
                yield client, engine, model, data_dir
            finally:
                for event in model.release.values():
                    event.set()
    finally:
        engine.runtime._post.assert_not_called()
        if web:
            engine.runtime._command.assert_awaited_once()
        else:
            engine.runtime._command.assert_not_called()


async def import_project(client, *, web=False):
    body = {"name": "Collaboration QA fixture", "files": FILES}
    if web:
        body.update(files=WEB_FILES, web={"dependency_id": WEB_DEPENDENCY["dependency_id"], "entrypoint": "app.py"})
    imported = await client.post("/api/projects/import", json=body)
    assert imported.status_code == 201, imported.text
    return imported.json()


async def submit_project(client):
    project = await import_project(client)
    response = await client.post(f"/api/projects/{project['id']}/runs", json={
        "requirement": "Update the fixture modules while preserving the existing project files.",
        "base_revision_id": project["head_revision_id"],
        "idempotency_key": "rolling-qa-fixture-1",
        "budget": {"max_parallel": 2},
    })
    assert response.status_code == 201, response.text
    return project, response.json()


async def terminal(engine, run_id, *, cancellation_expected=False):
    execution = engine.tasks[run_id]
    try:
        await asyncio.wait_for(asyncio.shield(execution), LIMIT)
    except asyncio.CancelledError:
        if not cancellation_expected or not execution.cancelled():
            raise
    return engine.store.run(run_id)


async def revisions(client, project):
    response = await client.get(f"/api/projects/{project['id']}/revisions")
    assert response.status_code == 200, response.text
    return response.json()


def test_rolling_project_refills_only_after_durable_predecessor(tmp_path):
    async def scenario():
        async with workbench(tmp_path, fixture_graph()) as (client, engine, model, data_dir):
            project, run = await submit_project(client)
            run_id = run["id"]
            assert run["execution_policy"] == "rolling-v1"
            assert run["collaboration_mode"] == INTELLIGENT
            await asyncio.gather(model.wait_started("a"), model.wait_started("b"))
            assert model.active == {"a", "b"}
            assert completed_task_ids(data_dir, run_id) == set()
            notes_url = f"/api/autonomous/runs/{run_id}/tasks/c/notes"
            note = {"message_id": "qa-note-before", "text": "Use A's declared artifact for C."}
            accepted = await client.post(notes_url, json=note)
            duplicate = await client.post(notes_url, json=note)
            assert accepted.status_code == duplicate.status_code == 200
            assert accepted.json() == duplicate.json()
            conflict = await client.post(notes_url, json={**note, "text": "Different input for the same note"})
            assert conflict.status_code == 409
            engine.runtime.settings["execution_policy"] = "wave"
            model.release["a"].set()
            await model.wait_started("c")
            assert model.active == {"b", "c"}
            assert completed_task_ids(data_dir, run_id) == {"a"}
            assert not model.started["d"].is_set()
            assert model.context["c"]["project"]["alpha.py"] == RESULT_FILES["a"]["alpha.py"]
            assert not {"beta.py", "unrelated.py"} & set(model.context["c"]["project"])
            tasks = {item["id"]: item for item in engine.store.run(run_id)["task_graph"]}
            expected_sha = sha256(RESULT_FILES["a"]["alpha.py"].encode()).hexdigest()
            assert tasks["a"]["artifacts"]["alpha"]["sha256"] == expected_sha
            assert tasks["c"]["ticket"]["artifact_inputs"][0]["sha256"] == expected_sha
            assert tasks["c"]["ticket"]["note_ids"] == [note["message_id"]]
            [worker_note] = model.context["c"]["task_notes"]
            assert (worker_note["task_id"], worker_note["message_id"], worker_note["text"]) == (
                "c", note["message_id"], note["text"])
            late = await client.post(notes_url, json={"message_id": "qa-note-late", "text": "Clarify a later attempt."})
            assert late.status_code == 200, late.text
            stored = engine.store.run(run_id)
            assert [item["message_id"] for item in stored["task_notes"]] == ["qa-note-before", "qa-note-late"]
            [child] = [item for item in stored["task_graph"] if item["id"] == "c"]
            assert child["ticket"]["note_ids"] == ["qa-note-before"]
            assert model.context["c"]["task_notes"] == [worker_note]
            model.release["c"].set()
            model.release["b"].set()
            await model.wait_started("d")
            assert completed_task_ids(data_dir, run_id) == {"a", "b", "c"}
            assert model.context["d"]["project"]["beta.py"] == RESULT_FILES["b"]["beta.py"]
            assert model.context["d"]["project"]["child.py"] == RESULT_FILES["c"]["child.py"]
            model.release["d"].set()
            final = await terminal(engine, run_id)
            assert final["status"] == "succeeded", final["summary"]
            assert final["execution_policy"] == "rolling-v1"
            assert final["collaboration_mode"] == INTELLIGENT
            assert len(model.start_order) == len(set(model.start_order)) == 4
            assert model.peak_active == 2
            note_events = [event for event in engine.store.events(run_id) if event["type"] == "task_note_added"]
            assert [event["data"]["message_id"] for event in note_events] == ["qa-note-before", "qa-note-late"]
            assert engine.admission.active == 0 and not engine.scheduler.reservations
            archive = await revisions(client, project)
            assert [revision["number"] for revision in archive] == [1, 2]
            expected = FILES | {path: content for patch in RESULT_FILES.values() for path, content in patch.items()}
            assert archive[-1]["files"] == expected
            assert archive[-1]["run_id"] == run_id
            assert archive[-1]["source_sha256"] == final["verified_hash"] == fingerprint(expected)

    asyncio.run(scenario())


@pytest.mark.parametrize("reads", [("alpha.py",), None], ids=["declared-read", "unknown-read"])
def test_worker_read_conflict_defers_while_other_ready_task_refills(tmp_path, reads):
    async def scenario():
        graph = [
            task("b", "beta.py"),
            task("a", "alpha.py"),
            task("c", "child.py", dependencies=("b",), reads=reads),
            task("d", "join.py", dependencies=("b",), reads=("beta.py",)),
        ]
        async with workbench(tmp_path, graph) as (client, engine, model, data_dir):
            _, run = await submit_project(client)
            run_id = run["id"]
            await asyncio.gather(model.wait_started("a"), model.wait_started("b"))
            model.release["b"].set()
            await model.wait_started("d")
            assert model.active == {"a", "d"}
            assert completed_task_ids(data_dir, run_id) == {"b"}
            assert not model.started["c"].is_set()
            model.release["d"].set()
            model.release["a"].set()
            await model.wait_started("c")
            assert {"a", "b"} <= completed_task_ids(data_dir, run_id)
            assert model.context["c"]["project"]["alpha.py"] == RESULT_FILES["a"]["alpha.py"]
            model.release["c"].set()
            final = await terminal(engine, run_id)
            assert final["status"] == "succeeded", final["summary"]
            assert model.peak_active == 2 and not engine.scheduler.reservations
            assert final["collaboration_mode"] == INTELLIGENT
            assert all(event["type"] != "collaboration_fallback" for event in engine.store.events(run_id))

    asyncio.run(scenario())


@pytest.mark.parametrize("output", [
    pytest.param(RuntimeError("local simulated failure"), id="worker-failed"),
    pytest.param({"alpha.py": RESULT_FILES["a"]["alpha.py"],
                  "unrelated.py": "def value():\n    return 999\n"}, id="write-outside-scope"),
    pytest.param({}, id="declared-artifact-missing"),
])
def test_failed_worker_does_not_enable_its_dependents_or_publish(tmp_path, output):
    async def scenario():
        async with workbench(tmp_path, fixture_graph(), outputs={"a": output}) as (client, engine, model, data_dir):
            project, run = await submit_project(client)
            run_id = run["id"]
            await asyncio.gather(model.wait_started("a"), model.wait_started("b"))
            model.release["a"].set()
            model.release["b"].set()
            final = await terminal(engine, run_id)
            assert final["status"] in {"blocked", "failed", "needs_human"}
            assert set(model.start_order) == {"a", "b"}
            assert not model.started["c"].is_set() and not model.started["d"].is_set()
            steps = {step["id"]: step["status"] for step in final["task_graph"]}
            assert steps["a"] == "failed"
            assert final["collaboration_mode"] == INTELLIGENT
            assert all(event["type"] != "collaboration_fallback" for event in engine.store.events(run_id))
            assert (await engine.sandbox.read(run_id))["unrelated.py"] == FILES["unrelated.py"]
            assert "a" not in completed_task_ids(data_dir, run_id)
            assert [revision["number"] for revision in await revisions(client, project)] == [1]
            assert engine.admission.active == 0 and not engine.scheduler.reservations

    asyncio.run(scenario())


def test_historical_wave_record_replays_after_restart(tmp_path):
    async def scenario():
        run_id = "original-history"
        async with workbench(tmp_path, ()) as (client, engine, _, _):
            engine.store.create_run({"id": run_id, "engine": engine.revision, "status": "succeeded",
                                     "task_graph": [{"id": "old", "status": "succeeded"}]})
            engine.store.event(run_id, "dispatch", "Original event payload",
                               data={"wave": 1, "strategy_version": "dag-priority-v1", "tasks": ["old"]})
            engine.store.event(run_id, "terminal", "Original terminal", data={"status": "succeeded"})
            original = await client.get(f"/api/autonomous/runs/{run_id}")
            assert original.status_code == 200

        async with workbench(tmp_path, ()) as (client, engine, model, _):
            replay = await client.get(f"/api/autonomous/runs/{run_id}")
            assert replay.status_code == 200 and replay.json() == original.json()
            old = engine.store.run(run_id)
            assert "execution_policy" not in old and "collaboration_mode" not in old
            assert not engine.tasks and not model.start_order

    asyncio.run(scenario())


def test_cancel_discards_late_worker_result_and_releases_run(tmp_path):
    async def scenario():
        async with workbench(tmp_path, fixture_graph()) as (client, engine, model, data_dir):
            project, run = await submit_project(client)
            run_id = run["id"]
            model.late_returns.add("a")
            await asyncio.gather(model.wait_started("a"), model.wait_started("b"))
            cancelled = await client.post(f"/api/autonomous/runs/{run_id}/cancel")
            assert cancelled.status_code == 200, cancelled.text
            repeated = await client.post(f"/api/autonomous/runs/{run_id}/cancel")
            assert repeated.status_code == 200, repeated.text
            assert repeated.json()["cancel_requested_at"] == cancelled.json()["cancel_requested_at"]
            await asyncio.wait_for(model.cancelled["a"].wait(), LIMIT)
            model.release["a"].set()
            final = await terminal(engine, run_id, cancellation_expected=True)
            assert final["status"] in {"blocked", "cancelled"}
            assert not model.active
            assert set(model.start_order) == {"a", "b"}
            assert completed_task_ids(data_dir, run_id) == set()
            assert await engine.sandbox.read(run_id) == FILES
            assert [revision["number"] for revision in await revisions(client, project)] == [1]
            events = engine.store.events(run_id)
            assert sum(event["type"] == "admission_released" for event in events) == 1
            assert sum(event["type"] == "cancel_requested" for event in events) == 1
            assert engine.admission.active == 0 and not engine.scheduler.reservations

    asyncio.run(scenario())


def test_rolling_finish_rejects_receipt_for_superseded_snapshot(tmp_path):
    async def scenario():
        async with workbench(tmp_path, fixture_graph()) as (client, engine, model, _):
            project, run = await submit_project(client)
            run_id = run["id"]
            hashes = {}

            async def advance_candidate(verified_run):
                hashes["tested"] = verified_run["verified_hash"]
                patch = await engine.sandbox.stage_candidate(
                    run_id, {"join.py": "def value():\n    return 400\n"}, ["join.py"])
                hashes["current"] = patch["candidate_sha256"]
                engine.store.update_run(run_id, candidate_snapshot_sha256=hashes["current"])

            model.before_finish = advance_candidate
            for release in model.release.values():
                release.set()
            final = await terminal(engine, run_id)
            assert model.finish_probe_sent
            assert hashes["tested"] != hashes["current"]
            assert await engine.sandbox.fingerprint(run_id) == hashes["current"]
            assert final["status"] == "needs_human"
            assert model.semantic_calls == 0
            assert final["verifications"][-1]["candidate_sha256"] == hashes["tested"]
            assert [revision["number"] for revision in await revisions(client, project)] == [1]

    asyncio.run(scenario())


@pytest.mark.parametrize("entry", ["requirement", "python", "flask"])
def test_dispatch_policy_is_intelligent_by_default_at_native_entries(tmp_path, monkeypatch, entry):
    monkeypatch.delenv("AGENTFORGE_EXECUTION_POLICY", raising=False)

    async def scenario():
        async with workbench(tmp_path, (), web=entry == "flask") as (client, engine, model, _):
            model.prepare = AsyncMock(return_value={
                "status": "needs_input",
                "summary": "Ask for a local fixture requirement",
                "questions": ["Which module should be updated?"],
            })
            route = "/api/autonomous/requests"
            body = {"requirement": "Clarify fixture scope."}
            if entry != "requirement":
                project = await import_project(client, web=entry == "flask")
                route = f"/api/projects/{project['id']}/runs"
                body.update(base_revision_id=project["head_revision_id"], idempotency_key="qa-default-collaboration")
            for unsupported in ({"execution_policy": "wave"}, {"collaboration_mode": SERIAL_FALLBACK}):
                response = await client.post(route, json={**body, **unsupported})
                assert response.status_code == 422, response.text

            response = await client.post(route, json=body)
            assert response.status_code == 201, response.text
            run = response.json()
            assert run["execution_policy"] == "rolling-v1"
            assert run["collaboration_mode"] == INTELLIGENT
            final = await terminal(engine, run["id"])
            assert final["status"] == "needs_human", final["summary"]
            assert final["execution_policy"] == "rolling-v1"
            assert final["collaboration_mode"] == INTELLIGENT
            detail = (await client.get(f"/api/autonomous/runs/{run['id']}")).json()
            assert detail["run"]["collaboration_mode"] == INTELLIGENT
            assert not model.start_order

    asyncio.run(scenario())


def fail_parallel_planner_after_first_commit(engine, monkeypatch, *, partial_reservation=False):
    fault_observed = asyncio.Event()
    reserve = engine.scheduler.reserve_ready

    def fail_before_dispatch(run, graph, dispatch_number, profile_tokens):
        statuses = {item["id"]: item["status"] for item in run["task_graph"]}
        if run.get("collaboration_mode") == INTELLIGENT and statuses.get("a") == "succeeded":
            assert statuses["b"] == "running"
            if partial_reservation:
                selected, _ = reserve(run, graph, dispatch_number, profile_tokens)
                assert [assignment["id"] for assignment, _ in selected] == ["c"]
            fault_observed.set()
            raise RuntimeError("local parallel planner unavailable")
        return reserve(run, graph, dispatch_number, profile_tokens)

    monkeypatch.setattr(engine.scheduler, "reserve_ready", fail_before_dispatch)
    return fault_observed


@pytest.mark.parametrize(("cancel_during_drain", "partial_reservation"), [
    (False, False), (False, True), (True, False),
], ids=["continuation", "partial-claim", "cancellation"])
def test_parallel_planner_fault_drains_before_serial_fallback(
        tmp_path, monkeypatch, cancel_during_drain, partial_reservation):
    async def scenario():
        graph = fixture_graph()
        graph[-1] = {**task("d", "join.py", dependencies=("b",), reads=("beta.py",)), "priority": 2}
        async with workbench(tmp_path, graph) as (client, engine, model, data_dir):
            fault_observed = fail_parallel_planner_after_first_commit(
                engine, monkeypatch, partial_reservation=partial_reservation)
            if cancel_during_drain:
                model.late_returns.add("b")

            project, run = await submit_project(client)
            run_id = run["id"]
            await asyncio.gather(model.wait_started("a"), model.wait_started("b"))
            model.release["a"].set()
            await asyncio.wait_for(fault_observed.wait(), LIMIT)
            assert model.active == {"b"}
            assert completed_task_ids(data_dir, run_id) == {"a"}
            assert not model.started["c"].is_set() and not model.started["d"].is_set()
            assert {item.task_id for item in engine.scheduler.reservations if item.run_id == run_id} == {"b"}

            if cancel_during_drain:
                response = await client.post(f"/api/autonomous/runs/{run_id}/cancel")
                assert response.status_code == 200, response.text
                await asyncio.wait_for(model.cancelled["b"].wait(), LIMIT)
            model.release["b"].set()

            if cancel_during_drain:
                final = await terminal(engine, run_id, cancellation_expected=True)
                assert final["status"] in {"blocked", "cancelled"}
                assert set(model.start_order) == {"a", "b"}
                assert completed_task_ids(data_dir, run_id) == {"a"}
                assert await engine.sandbox.read(run_id) == FILES | RESULT_FILES["a"]
                assert [revision["number"] for revision in await revisions(client, project)] == [1]
                assert not engine.scheduler.reservations and engine.admission.active == 0
                return

            await model.wait_started("c")
            assert model.active == {"c"} and not model.started["d"].is_set()
            assert completed_task_ids(data_dir, run_id) == {"a", "b"}
            published = engine.store.run(run_id)
            assert published["collaboration_mode"] == SERIAL_FALLBACK
            assert published["execution_policy"] == "rolling-v1"
            assert published["budget"] == run["budget"]
            events = engine.store.events(run_id)
            [fallback] = [event for event in events if event["type"] == "collaboration_fallback"]
            assert fallback["data"]["reason"] == "parallel_dispatch_unavailable"
            assert fallback["data"]["plan_version"] == published["plan_revision"] == 1
            assert set(fallback["data"]["completed_task_ids"]) == {"a", "b"}
            assert fallback["data"]["pending_task_ids"] == ["c", "d"]
            assert fallback["data"]["candidate_sha256"] == fingerprint(FILES | RESULT_FILES["a"] | RESULT_FILES["b"])
            assert max(identity for identity, _ in task_results(data_dir, run_id)) < fallback["id"]
            [_first, first_serial] = [event for event in events if event["type"] == "dispatch"]
            assert fallback["id"] < first_serial["id"]
            assert [entry["id"] for entry in first_serial["data"]["tasks"]] == ["c"]
            assert model.context["c"]["project"]["alpha.py"] == RESULT_FILES["a"]["alpha.py"]

            model.release["c"].set()
            await model.wait_started("d")
            assert model.active == {"d"}
            assert completed_task_ids(data_dir, run_id) == {"a", "b", "c"}
            model.release["d"].set()
            final = await terminal(engine, run_id)
            assert final["status"] == "succeeded", final["summary"]
            assert final["collaboration_mode"] == SERIAL_FALLBACK
            assert model.start_order == ["a", "b", "c", "d"]
            expected = FILES | {name: text for change in RESULT_FILES.values() for name, text in change.items()}
            [base, version] = await revisions(client, project)
            assert version["parent_id"] == base["id"] and version["run_id"] == run_id
            assert version["files"] == expected
            assert version["source_sha256"] == final["verified_hash"] == fingerprint(expected)
            assert not engine.scheduler.reservations and engine.admission.active == 0

    asyncio.run(scenario())


def test_parallel_fault_cannot_fallback_with_unknown_model_outcome(tmp_path, monkeypatch):
    async def scenario():
        async with workbench(tmp_path, fixture_graph()) as (client, engine, model, data_dir):
            fault_observed = fail_parallel_planner_after_first_commit(engine, monkeypatch)
            project, run = await submit_project(client)
            run_id = run["id"]
            await asyncio.gather(model.wait_started("a"), model.wait_started("b"))
            model.release["a"].set()
            await asyncio.wait_for(fault_observed.wait(), LIMIT)
            metrics = engine.store.run(run_id)["model_metrics"]
            engine.store.update_run(run_id,
                                    model_metrics={**metrics, "unknown_usage_calls": 1, "metrics_complete": False})
            model.release["b"].set()

            final = await terminal(engine, run_id)
            assert final["status"] in {"failed", "needs_human", "blocked"}
            assert final["collaboration_mode"] == INTELLIGENT
            assert final["model_metrics"]["unknown_usage_calls"] == 1
            assert not final["model_metrics"]["metrics_complete"]
            assert set(model.start_order) == {"a", "b"}
            assert completed_task_ids(data_dir, run_id) == {"a", "b"}
            assert all(event["type"] != "collaboration_fallback" for event in engine.store.events(run_id))
            assert [row["number"] for row in await revisions(client, project)] == [1]
            assert not engine.scheduler.reservations and engine.admission.active == 0

    asyncio.run(scenario())


def test_serial_fallback_pauses_without_replanning_when_original_dependency_fails(tmp_path, monkeypatch):
    async def scenario():
        graph = fixture_graph()
        extra = task("e", "unrelated.py")
        out_of_plan = {"unrelated.py": "def value():\n    return 999\n"}
        outputs = {"b": RuntimeError("B failed before returning a candidate"), "e": out_of_plan}
        async with workbench(tmp_path, graph, outputs=outputs) as (client, engine, model, data_dir):
            fault_observed = fail_parallel_planner_after_first_commit(engine, monkeypatch)
            model.track_additional_tasks([extra])
            model.release["e"].set()
            unapproved = {"action": "dispatch", "summary": "Try to change the plan",
                          "tasks": [extra]}
            model.plan_updates = [unapproved]
            project, run = await submit_project(client)
            run_id = run["id"]
            await asyncio.gather(model.wait_started("a"), model.wait_started("b"))
            model.release["a"].set()
            await asyncio.wait_for(fault_observed.wait(), LIMIT)
            model.release["b"].set()
            await model.wait_started("c")
            model.release["c"].set()

            final = await terminal(engine, run_id)
            assert final["status"] == "needs_human", final["summary"]
            assert final["collaboration_mode"] == SERIAL_FALLBACK
            assert final["plan_revision"] == 1
            observed = {row["id"]: row["status"] for row in final["task_graph"]}
            assert observed == {"a": "succeeded", "b": "failed", "c": "succeeded", "d": "pending"}
            [stopped] = [event for event in engine.store.events(run_id) if event["type"] == "collaboration_stopped"]
            assert stopped["data"]["plan_version"] == 1
            assert stopped["data"]["pending_task_ids"] == ["d"]
            assert model.plan_updates == [unapproved]
            assert model.start_order == ["a", "b", "c"]
            assert completed_task_ids(data_dir, run_id) == {"a", "c"}
            assert await engine.sandbox.read(run_id) == FILES | RESULT_FILES["a"] | RESULT_FILES["c"]
            assert [row["number"] for row in await revisions(client, project)] == [1]
            assert not engine.scheduler.reservations and engine.admission.active == 0

    asyncio.run(scenario())


def test_plan_replacement_rejects_stale_or_incomplete_groups_atomically(tmp_path):
    async def scenario():
        initial = [
            task("a", "alpha.py"),
            {**task("b", "beta.py", dependencies=("a",)), "objective_ids": ["implement-b"]},
            {**task("c", "child.py", dependencies=("b",)), "objective_ids": ["implement-c"]},
        ]
        newest = [
            {**task("b_next", "beta.py"), "objective_ids": ["implement-b"]},
            {**task("c_next", "child.py", dependencies=("b_next",)), "objective_ids": ["implement-c"]},
        ]

        def replace(ids, revision, additions):
            return {"action": "dispatch", "summary": "Replace pending assignments", "tasks": additions,
                    "replace_pending_ids": ids, "expected_plan_revision": revision}

        outputs = {"a": RuntimeError("Fixture root failed"), "b_next": RESULT_FILES["b"], "c_next": RESULT_FILES["c"]}
        async with workbench(tmp_path, initial, outputs=outputs) as (client, engine, model, data_dir):
            model.track_additional_tasks(newest)
            model.plan_updates = [
                replace(["b", "c"], 2, newest),
                replace(["b"], 1, newest),
                replace(["b", "c"], 1, newest[:1]),
                replace(["b", "c"], 1, newest),
            ]
            for worker in ("a", "b_next", "c_next"):
                model.release[worker].set()
            project, run = await submit_project(client)
            run_id = run["id"]
            final = await terminal(engine, run_id)
            events = engine.store.events(run_id)
            rejected = [event["data"]["reason"] for event in events if event["type"] == "decision_rejected"]
            assert len(rejected) == 3
            assert "stale" in rejected[0]
            assert "pending dependents" in rejected[1]
            assert "without an active task" in rejected[2]
            plans = [event["data"] for event in events if event["type"] == "plan_revision"]
            assert [value["plan_revision"] for value in plans] == [1, 2]
            assert plans[-1]["replaced_task_ids"] == ["b", "c"]
            assert final["plan_revision"] == 2 and model.start_order == ["a", "b_next", "c_next"]
            steps = {step["id"]: step for step in final["task_graph"]}
            assert steps["a"]["status"] == "failed"
            for identity in ("b", "c"):
                assert steps[identity]["status"] == "cancelled"
                assert steps[identity]["reason"] == "plan_replacement"
                assert "ticket" not in steps[identity]
            for identity in ("b_next", "c_next"):
                assert steps[identity]["ticket"]["plan_revision"] == 2
            assert completed_task_ids(data_dir, run_id) == {"b_next", "c_next"}
            assert [revision["number"] for revision in await revisions(client, project)] == [1]

    asyncio.run(scenario())


@pytest.mark.parametrize("error, eligible", [
    pytest.param(RuntimeError("Confirmed local processing failure"), True, id="confirmed-failure"),
    pytest.param(ModelTransportError("Remote completion could not be confirmed"), False, id="uncertain-transport"),
    pytest.param(SandboxIntegrityError("Candidate integrity could not be confirmed"), False, id="integrity"),
])
def test_followup_only_starts_new_ticket_after_safe_settlement(tmp_path, error, eligible):
    async def scenario():
        original = task("a", "alpha.py")
        followup = {**task("a_followup", "alpha.py"), "followup_of": "a"}
        outputs = {"a": error, "a_followup": RESULT_FILES["a"]}
        async with workbench(tmp_path, [original], outputs=outputs) as (client, engine, model, data_dir):
            model.track_additional_tasks([followup])
            model.plan_updates = [{"action": "dispatch", "summary": "Try a distinct explicit task", "tasks": [followup]}]
            model.release["a"].set()
            model.release["a_followup"].set()
            project, run = await submit_project(client)
            run_id = run["id"]
            final = await terminal(engine, run_id)
            steps = {step["id"]: step for step in final["task_graph"]}
            assert steps["a"]["status"] == "failed"
            assert steps["a"]["ticket"]["attempt"] == 1
            if eligible:
                assert model.start_order == ["a", "a_followup"]
                assert completed_task_ids(data_dir, run_id) == {"a_followup"}
                assert steps["a_followup"]["ticket"]["attempt"] == 2
                assert steps["a_followup"]["ticket"]["assignment_id"] != steps["a"]["ticket"]["assignment_id"]
            else:
                assert model.start_order == ["a"]
                assert "a_followup" not in steps and not completed_task_ids(data_dir, run_id)
                if isinstance(error, ModelTransportError):
                    assert steps["a"]["failure_category"] == "provider_transport"
                    rejected = [event for event in engine.store.events(run_id) if event["type"] == "decision_rejected"]
                    assert len(rejected) == 1 and "safely repeatable" in rejected[0]["data"]["reason"]
            assert [revision["number"] for revision in await revisions(client, project)] == [1]
            assert engine.admission.active == 0 and not engine.scheduler.reservations

    asyncio.run(scenario())
