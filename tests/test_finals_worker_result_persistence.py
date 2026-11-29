"""Reconcile historical worker result receipts and candidate exports via ASGI."""

import asyncio
import hashlib
import io
import json
from pathlib import Path
import shutil
import sqlite3
from unittest.mock import AsyncMock
import zipfile

import pytest

from test_autonomous_api import BUNDLE, client_for, make_app
from test_autonomous_engine import FakeModel, action, task
from test_finals_verification import GOOD, decision, imported, setup, submitted
from agentforge.autonomous_model import canonical_sha256
from agentforge.autonomous_sandbox import AutonomousSandbox


ROOT = Path(__file__).resolve().parents[1]
BASE = {f"{letter}.py": "value = 0\n" for letter in "abc"}
CHANGED = "value = 1\n"


def use_historical_scheduler(engine, monkeypatch):
    persist = engine._persist_new_run

    def persist_historical(run):
        # These cases assert the legacy group's interruption and patch-application receipts.
        run.pop("execution_policy", None)
        run.pop("collaboration_mode", None)
        return persist(run)

    monkeypatch.setattr(engine, "_persist_new_run", persist_historical)


def reject_b_success_step(engine):
    with engine.store.connect() as db:
        db.execute("""CREATE TRIGGER fail_worker_result BEFORE INSERT ON steps
                      WHEN NEW.id = 'B' AND json_extract(NEW.body, '$.status') = 'succeeded'
                      BEGIN SELECT RAISE(ABORT, 'injected result write failure'); END""")


def lose_commit_ack(engine, monkeypatch):
    original = engine.store.commit_run_evidence

    def commit(run_id, plan):
        wrote_b_result = False

        def observe(*args):
            nonlocal wrote_b_result
            updates = plan(*args)
            wrote_b_result = any(event["type"] == "task_result" and event["node_id"] == "B" for event in updates[2])
            return updates

        original(run_id, observe)
        if wrote_b_result:
            raise sqlite3.OperationalError("injected acknowledgement loss after commit")

    monkeypatch.setattr(engine.store, "commit_run_evidence", commit)


def reject_applied_snapshot(engine, path_name):
    write = engine.sandbox._write
    hits = []

    def write_with_fault(path, content, base):
        if path.parent.name == "evidence" and "-applied-" in path.name and path_name in json.loads(content)["changed_paths"]:
            hits.append(path_name)
            raise PermissionError("synthetic evidence write refusal")
        return write(path, content, base)

    engine.sandbox._write = write_with_fault
    return hits


async def public_surfaces(client, run_id):
    url = f"/api/autonomous/runs/{run_id}"
    detail = await client.get(url)
    candidate = await client.get(url + "/candidate")
    archive = await client.get(url + "/candidate.zip")
    assert [response.status_code for response in (detail, candidate, archive)] == [200, 200, 200]
    candidate = candidate.json()
    with zipfile.ZipFile(io.BytesIO(archive.content)) as packed:
        manifest = json.loads(packed.read("manifest.json"))
        files = {name: packed.read(name).decode("utf-8") for name in manifest["files"]}
    assert manifest["schema"] == "agentforge-candidate-export-v1"
    assert files == candidate["files"]
    assert manifest["candidate_sha256"] == candidate["sha256"] == canonical_sha256(files)
    return detail.json(), candidate, manifest


@pytest.mark.parametrize("mode", ["reject", "ack_lost", "reject_empty", "reject_unchanged", "success", "cancel",
                                  "apply_evidence", "unauthorized"])
def test_worker_result_receipt_matches_candidate_and_zip(tmp_path, monkeypatch, mode):
    async def scenario():
        shutil.copytree(ROOT / "sandbox" / "autonomous", tmp_path / "sandbox" / "autonomous")
        app, engine = make_app(tmp_path)
        use_historical_scheduler(engine, monkeypatch)
        engine.sandbox = AutonomousSandbox(engine.runtime)
        engine.sandbox.test = AsyncMock(return_value={"status": "passed", "isolated": True, "exit_code": 0, "test_count": 1})
        tasks = [task(letter, [letter.lower() + ".py"]) for letter in "ABC"]
        results = {letter: {"summary": "Local fixture result", "files": {letter.lower() + ".py": CHANGED}} for letter in "ABC"}
        if mode == "reject_empty":
            results["B"]["files"] = {}
        elif mode == "reject_unchanged":
            results["B"]["files"] = {"b.py": BASE["b.py"]}
        elif mode == "cancel":
            results["B"] = asyncio.CancelledError()
        elif mode == "unauthorized":
            results["B"]["files"] = {"outside_scope.py": CHANGED}
        engine.model = FakeModel([action("dispatch", tasks=tasks), action("verify"), action("finish")], results)
        if mode.startswith("reject"):
            reject_b_success_step(engine)
        elif mode == "ack_lost":
            lose_commit_ack(engine, monkeypatch)
        elif mode == "apply_evidence":
            hits = reject_applied_snapshot(engine, "b.py")

        async with app.router.lifespan_context(app), client_for(app) as client:
            response = await client.post("/api/autonomous/runs", json={"bundle": {**BUNDLE, "files": BASE},
                                                                        "budget": {"max_parallel": 3}})
            assert response.status_code == 201, response.text
            run_id = response.json()["id"]
            if mode == "cancel":
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(engine.tasks[run_id], 5)
            else:
                await asyncio.wait_for(engine.tasks[run_id], 5)
            detail, candidate, manifest = await public_surfaces(client, run_id)

        run = detail["run"]
        assert {"execution_policy", "collaboration_mode"}.isdisjoint(run)
        graph = {item["id"]: item for item in run["task_graph"]}
        steps = {item["id"]: item for item in detail["steps"]}
        interruptions = {event["node_id"]: event["data"] for event in detail["events"] if event["type"] == "task_interrupted"}
        integrity = {event["node_id"]: event["data"] for event in detail["events"] if event["type"] == "integrity_failure"}
        result_events = {event["node_id"] for event in detail["events"] if event["type"] == "task_result"}
        wave_interruptions = [event["data"] for event in detail["events"] if event["type"] == "wave_interrupted"]
        assert graph == steps
        assert not engine.scheduler.reservations and engine.admission.active == 0
        assert engine.model.work_ids == ["A", "B", "C"]
        engine.runtime._post.assert_not_called()
        engine.runtime._command.assert_not_called()
        succeeds = mode in {"success", "unauthorized"}
        assert run["status"] == manifest["status"] == ("succeeded" if succeeds else "blocked" if mode == "cancel" else "failed")
        assert manifest["verification_matches_candidate"] is succeeds
        assert manifest["verified_sha256"] == (candidate["sha256"] if succeeds else None)
        if mode == "success":
            assert result_events == {"A", "B", "C"} and not interruptions and not wave_interruptions
            assert set(candidate["files"].values()) == {CHANGED}
            engine.sandbox.test.assert_awaited_once()
        elif mode == "cancel":
            assert not result_events and set(interruptions) == {"A", "B", "C"}
            assert candidate["files"] == BASE
            assert "result_receipt" not in wave_interruptions[0]
            engine.sandbox.test.assert_not_awaited()
        elif mode == "apply_evidence":
            assert hits == ["b.py"] and result_events == {"A"} and set(interruptions) == {"C"}
            assert candidate["files"] == {**BASE, "a.py": CHANGED, "b.py": CHANGED}
            assert graph["B"]["integrity_failure"] and graph["C"]["status"] == "failed"
            engine.sandbox.test.assert_not_awaited()
        elif mode == "unauthorized":
            assert result_events == {"A", "B", "C"} and not integrity and not interruptions
            assert graph["B"]["status"] == "failed"
            assert candidate["files"] == {**BASE, "a.py": CHANGED, "c.py": CHANGED}
        else:
            confirmed = mode == "ack_lost"
            assert result_events == ({"A", "B"} if confirmed else {"A"})
            assert set(interruptions) == ({"C"} if confirmed else {"B", "C"})
            assert wave_interruptions[0]["result_receipt"] == {"task_id": "B", "state": "confirmed" if confirmed else "unconfirmed"}
            assert candidate["files"] == {**BASE, "a.py": CHANGED, "b.py": CHANGED if mode in {"reject", "ack_lost"} else BASE["b.py"]}
            engine.sandbox.test.assert_not_awaited()
        marked = {node: item["patch_application"] for node, item in graph.items() if "patch_application" in item}
        if mode in {"reject", "apply_evidence"}:
            state = "applied_result_unconfirmed" if mode == "reject" else "applied_evidence_unconfirmed"
            assert marked == {"B": {"state": state, "candidate_sha256": candidate["sha256"],
                                   "before_candidate_sha256": canonical_sha256({**BASE, "a.py": CHANGED}),
                                   "files": [{"path": "b.py", "sha256": hashlib.sha256(CHANGED.encode()).hexdigest()}]}}
            assert (interruptions if mode == "reject" else integrity)["B"]["patch_application"] == marked["B"]
        else:
            assert not marked

    asyncio.run(scenario())


@pytest.mark.parametrize("fault", ["result_transaction", "apply_evidence"])
def test_unconfirmed_worker_candidate_does_not_inherit_dual_suite_pass_or_publish(tmp_path, monkeypatch, fault):
    async def scenario():
        app, engine, client, commands = setup(tmp_path, [decision("verify"),
            decision("dispatch", tasks=[task("B", ["numbers.py"])]), decision("verify"), decision("finish")])
        use_historical_scheduler(engine, monkeypatch)
        changed = {"numbers.py": GOOD["numbers.py"] + "\n# Local result awaiting confirmation\n"}
        engine.model.work = AsyncMock(return_value={"summary": "Fixed local substitution", "files": changed})
        if fault == "result_transaction":
            reject_b_success_step(engine)
        else:
            hits = reject_applied_snapshot(engine, "numbers.py")
        async with app.router.lifespan_context(app), client:
            project = await imported(app, client, files=GOOD)
            run_id = await submitted(engine, client, project)
            detail, candidate, manifest = await public_surfaces(client, run_id)
            run = detail["run"]
            assert {"execution_policy", "collaboration_mode"}.isdisjoint(run)
            assert run["status"] == "failed" and run["publication"]["status"] == "not_saved"
            assert run["verified_hash"] is None and not manifest["verification_matches_candidate"]
            assert candidate["files"] == changed
            assert run["task_graph"][0]["patch_application"]["candidate_sha256"] == candidate["sha256"]
            assert run["task_graph"][0]["patch_application"]["before_candidate_sha256"] == canonical_sha256(GOOD)
            if fault == "apply_evidence":
                assert hits == ["numbers.py"]
                assert run["task_graph"][0]["patch_application"]["state"] == "applied_evidence_unconfirmed"
            assert len(app.state.project_store.revisions(project["id"])) == 1
            assert app.state.project_store.get_project(project["id"])["head_revision_id"] == project["head_revision_id"]
            assert commands.roles == ["ai_frozen", "maintainer"] * 2
            assert {row["candidate_sha256"] for row in run["verification_sequences"]} == {canonical_sha256(GOOD)}
            assert candidate["sha256"] != canonical_sha256(GOOD)
            assert not engine.scheduler.reservations and engine.admission.active == 0
            engine.runtime._post.assert_not_called()

    asyncio.run(scenario())


def test_old_interruption_without_patch_metadata_can_still_export_candidate(tmp_path, monkeypatch):
    async def scenario():
        shutil.copytree(ROOT / "sandbox" / "autonomous", tmp_path / "sandbox" / "autonomous")
        app, engine = make_app(tmp_path)
        use_historical_scheduler(engine, monkeypatch)
        engine.sandbox = AutonomousSandbox(engine.runtime)
        run = engine.create_run({**BUNDLE, "files": BASE})
        old_step = {**task("historical", ["b.py"]), "status": "failed", "agent_id": "worker-historical"}
        engine.store.update_run(run["id"], status="blocked", task_graph=[old_step])
        engine.store.step(run["id"], old_step)
        await engine.sandbox.prepare(run["id"], run["bundle"])
        async with app.router.lifespan_context(app), client_for(app) as client:
            detail, candidate, manifest = await public_surfaces(client, run["id"])
        assert detail["run"]["task_graph"] == detail["steps"] == [old_step]
        assert candidate["files"] == BASE and manifest["status"] == "blocked"
        engine.runtime._post.assert_not_called()
        engine.runtime._command.assert_not_called()

    asyncio.run(scenario())
