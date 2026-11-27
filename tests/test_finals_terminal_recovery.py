"""Selected AF-D1 hard-exit boundaries on isolated SQLite and fake transport."""
import asyncio
from contextlib import closing
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

from test_finals_admission import (
    BUNDLE, FILES, intent_rows, project_import, project_input, project_setup, project_url, start_held,
)
from test_autonomous_api import FakeController
from agentforge.autonomous_sandbox import _json
from agentforge.autonomous import INTERRUPTED_STEP
from agentforge.runtime import RuntimeErrorSafe


@pytest.mark.parametrize("variant", ["cancel", "settlement_error", "published"])
def test_terminal_recovery_after_hard_exit(tmp_path, variant):
    child = subprocess.run([sys.executable, str(Path(__file__).resolve()), str(tmp_path), variant],
                           capture_output=True, text=True, timeout=30)
    assert child.returncode == 81, (variant, child.returncode, child.stdout, child.stderr)
    inputs = json.loads((tmp_path / "identities.json").read_text(encoding="utf-8"))
    run_id, project, request = (inputs[key] for key in ("run_id", "project", "request"))

    async def verify():
        first, engine, client = project_setup(tmp_path)
        original = engine.export(run_id)
        assert not {"terminal", "admission_released"} & {event["type"] for event in original["events"]}
        if variant == "published":
            assert original["run"]["publication"]["status"] == "saved"
            assert intent_rows(tmp_path)[0][-1] == 1
        else:
            assert original["steps"][0]["status"] == "running"
            assert intent_rows(tmp_path)[0][-1] == 0
        held = start_held(engine)
        async with first.router.lifespan_context(first), client:
            recovered = engine.export(run_id)
            assert recovered["run"]["status"] == original["run"]["status"]
            assert recovered["run"]["summary"] == original["run"]["summary"]
            assert engine.export(inputs["old_export"]["run"]["id"]) == inputs["old_export"]
            expected_publication = "saved" if variant == "published" else "not_saved"
            assert recovered["run"]["publication"]["status"] == expected_publication
            if variant != "published":
                assert recovered["run"]["task_graph"][0]["status"] == recovered["steps"][0]["status"] == "failed"
            metrics = recovered["run"]["model_metrics"]
            if variant == "settlement_error":
                assert (metrics["reserved_tokens"], metrics["in_flight"], metrics["unknown_usage_calls"]) == (0, 0, 1)
                assert metrics["budget_tokens"] == 4096 and not metrics["metrics_complete"]
            events = recovered["events"]
            assert events[:len(original["events"])] == original["events"]
            assert len([event for event in events if event["type"] == "terminal"]) == 1
            release, = [event["data"] for event in events if event["type"] == "admission_released"]
            admission = original["run"]["admission"]
            assert all(release[key] == admission[key] for key in ("run_id", "lease_id", "generation"))
            assert release["prior_generation_expired"] and release["active"] == 0
            assert release["generation"] != engine.admission.generation
            assert (await client.post(project_url(project), json=request)).json()["id"] == run_id
            assert engine.admission.active == 0 and not engine.tasks and not held
            assert len(intent_rows(tmp_path)) == 1 and intent_rows(tmp_path)[0][-1] == 1
            revision_count = 2 if variant == "published" else 1
            assert len(first.state.project_store.revisions(project["id"])) == revision_count
            engine.runtime._post.assert_not_called()
            engine.runtime._command.assert_not_called()

        second, engine, client = project_setup(tmp_path)
        held = start_held(engine)
        async with second.router.lifespan_context(second), client:
            assert engine.export(run_id) == recovered
            assert engine.export(inputs["old_export"]["run"]["id"]) == inputs["old_export"]
            assert engine.admission.active == 0 and not engine.tasks and not held
            assert len(second.state.project_store.revisions(project["id"])) == revision_count
            assert (await client.post(project_url(project), json=request)).json()["id"] == run_id
            assert not held
            current = second.state.project_store.get_project(project["id"])
            fresh = await client.post(project_url(project), json=project_input(current, "terminal-fresh"))
            assert fresh.status_code == 201 and fresh.json()["id"] != run_id and len(held) == 1
            engine.runtime._post.assert_not_called()
            engine.runtime._command.assert_not_called()
        print(json.dumps({"case": variant, "status": recovered["run"]["status"],
                          "event_types": [event["type"] for event in recovered["events"]],
                          "steps": recovered["steps"], "metrics": metrics,
                          "revisions": revision_count, "idempotent_second_start": True,
                          "old_key_reused": True, "new_key_accepted": True, "models": 0, "docker": 0}))
    asyncio.run(verify())


async def crash_after_durable_business_state(path, variant):
    app, engine, client = project_setup(path)
    ready = asyncio.Event()
    recorded = asyncio.Event()

    async def workload(run_id):
        task = {"id": "worker-1", "status": "running"}
        engine.store.step(run_id, task)
        fields = {"task_graph": [task]}
        if variant == "settlement_error":
            metrics = deepcopy(engine.store.run(run_id)["model_metrics"])
            metrics.update(model_calls=1, in_flight=1, reserved_tokens=4096, metrics_complete=False)
            fields["model_metrics"] = metrics
        engine.store.update_run(run_id, **fields)
        ready.set()
        if variant == "settlement_error":
            await recorded.wait()
            raise OSError("Synthetic result evidence persistence failure")
        await asyncio.Event().wait()

    engine._loop = workload
    engine.start = type(engine).start.__get__(engine)
    async with app.router.lifespan_context(app), client:
        old = engine.create_run(BUNDLE)
        engine.store.update_run(old["id"], status="needs_human", summary="Preserve pre-admission history")
        old_export = engine.export(old["id"])
        project = await project_import(client)
        body = project_input(project)
        write_run = engine.store.update_run

        def crash_after_write(run_id, **fields):
            result = write_run(run_id, **fields)
            if fields.get("status") in {"blocked", "failed"}:
                os._exit(81)
            return result

        if variant != "published":
            engine.store.update_run = crash_after_write
        else:
            async def publish_reference(run_id):
                await recorded.wait()
                source = hashlib.sha256(_json(FILES).encode()).hexdigest()
                acceptance = "Synthetic acceptance fixture."
                verification = dict(status="passed", isolated=True, exit_code=0, test_count=1,
                                    candidate_sha256=source,
                                    acceptance_sha256=hashlib.sha256(acceptance.encode()).hexdigest())
                review = {"passed": True, "candidate_hash": source}
                write_run(run_id, status="succeeded", verified_hash=source, bundle={"acceptance": acceptance},
                          verifications=[verification], quality_review=review)

                async def read(_):
                    return FILES

                async def fingerprint(_):
                    return source

                engine.sandbox.read = read
                engine.sandbox.fingerprint = fingerprint

            complete = engine.request_completion_callback

            async def complete_and_crash(run_id):
                await complete(run_id)
                os._exit(81)

            engine._loop = publish_reference
            engine.request_completion_callback = complete_and_crash

        response = await client.post(project_url(project), json=body)
        assert response.status_code == 201, response.text
        run_id = response.json()["id"]
        (path / "identities.json").write_text(json.dumps(
            {"project": project, "request": body, "run_id": run_id, "old_export": old_export}), encoding="utf-8")
        recorded.set()
        if variant != "published":
            await asyncio.wait_for(ready.wait(), 5)
            if variant == "cancel":
                engine.tasks[run_id].cancel()
        await asyncio.wait_for(engine.tasks[run_id], 8)
        raise AssertionError("Expected injected hard process exit")


def prepare_terminal(engine, *, has_running_step):
    lease = engine.admission.acquire("bundle")
    run = engine.create_run(BUNDLE, run_id=lease.run_id)
    fields = {"status": "failed", "summary": "Existing durable business result", "admission": {
        **run["admission"], "execution_started": True}}
    if has_running_step:
        task = {"id": "worker-1", "status": "running"}
        engine.store.step(run["id"], task)
        fields["task_graph"] = [task]
        fields["model_metrics"] = {**run["model_metrics"], "in_flight": 1, "reserved_tokens": 4096}
    engine.store.update_run(run["id"], **fields)
    return lease


def test_terminal_recovery_rolls_back_all_evidence_before_retry(tmp_path):
    _, original, _ = project_setup(tmp_path)
    lease = prepare_terminal(original, has_running_step=True)
    before = original.export(lease.run_id)
    with original.store.connect() as db:
        db.execute("""CREATE TRIGGER deny_release BEFORE INSERT ON events
            WHEN json_extract(NEW.body,'$.type') = 'admission_released'
            BEGIN SELECT RAISE(ABORT, 'Injected after terminal insert'); END""")

    async def verify():
        app, engine, _ = project_setup(tmp_path)
        with pytest.raises(sqlite3.IntegrityError, match="after terminal insert"):
            async with app.router.lifespan_context(app):
                pytest.fail("Failed recovery cannot begin accepting requests")
        assert engine.export(lease.run_id) == before
        with engine.store.connect() as db:
            db.execute("DROP TRIGGER deny_release")
        retry, engine, _ = project_setup(tmp_path)
        async with retry.router.lifespan_context(retry):
            recovered = engine.export(lease.run_id)
            assert recovered["steps"][0]["status"] == "failed"
            assert recovered["run"]["model_metrics"]["unknown_usage_calls"] == 1
            assert [event["type"] for event in recovered["events"]][-2:] == ["terminal", "admission_released"]
            assert engine.admission.active == 0
    asyncio.run(verify())


def test_live_lease_releases_only_after_terminal_transaction_commits(tmp_path):
    async def verify():
        app, engine, _ = project_setup(tmp_path)
        engine.start = type(engine).start.__get__(engine)
        engine.model = FakeController("stop")
        with engine.store.connect() as db:
            db.execute("""CREATE TRIGGER deny_release BEFORE INSERT ON events
                WHEN json_extract(NEW.body,'$.type') = 'admission_released'
                BEGIN SELECT RAISE(ABORT, 'Injected before live release'); END""")
        async with app.router.lifespan_context(app):
            run = engine.submit_admitted("bundle", lambda run_id: engine.create_run(BUNDLE, run_id=run_id))
            run_id = run["id"]
            with pytest.raises(sqlite3.IntegrityError, match="before live release"):
                await engine.tasks[run_id]
            assert engine.admission.active == 1
            assert engine.finalizers[run_id].done()
            assert engine.store.run(run_id)["status"] == "needs_human"
            assert not {"terminal", "admission_released"} & {event["type"] for event in engine.store.events(run_id)}
            engine.runtime._post.assert_not_called()
            engine.runtime._command.assert_not_called()

        with engine.store.connect() as db:
            db.execute("DROP TRIGGER deny_release")
        restarted, current, _ = project_setup(tmp_path)
        async with restarted.router.lifespan_context(restarted):
            assert current.admission.active == 0 and not current.tasks
            assert current.store.run(run_id)["status"] == "needs_human"
            assert [event["type"] for event in current.store.events(run_id)][-2:] == ["terminal", "admission_released"]
    asyncio.run(verify())


@pytest.mark.parametrize("fault", ["abort", "ignore"])
def test_project_intent_failure_holds_lease_until_startup_completes_intent(tmp_path, fault):
    async def verify():
        app, engine, client = project_setup(tmp_path)
        engine.start = type(engine).start.__get__(engine)
        started, publish, completion_entered, complete = (
            asyncio.Event(), asyncio.Event(), asyncio.Event(), asyncio.Event())
        source = hashlib.sha256(_json(FILES).encode()).hexdigest()
        acceptance = "Controlled publish fixture."
        request_db = tmp_path / "data/projects/requests.sqlite3"

        async def workload(run_id):
            started.set()
            await publish.wait()
            test = dict(status="passed", isolated=True, exit_code=0, test_count=1,
                        candidate_sha256=source, acceptance_sha256=hashlib.sha256(acceptance.encode()).hexdigest())
            review = {"passed": True, "candidate_hash": source}
            engine.store.update_run(run_id, status="succeeded", summary="Saved reference",
                                    verified_hash=source, bundle={"acceptance": acceptance},
                                    quality_review=review, verifications=[test])

        async def read(_):
            return FILES

        async def fingerprint(_):
            return source

        finish_request = engine.request_completion_callback

        async def paused_intent(run_id):
            completion_entered.set()
            await complete.wait()
            await finish_request(run_id)

        engine._loop = workload
        engine.sandbox.read = read
        engine.sandbox.fingerprint = fingerprint
        engine.request_completion_callback = paused_intent

        trigger = ("RAISE(ABORT, 'Injected request completion error')" if fault == "abort" else "RAISE(IGNORE)")
        with closing(sqlite3.connect(request_db)) as db, db:
            db.execute(f"""CREATE TRIGGER deny_request_completion
                BEFORE UPDATE OF completed ON requests WHEN NEW.completed=1
                BEGIN SELECT {trigger}; END""")
        lifespan = app.router.lifespan_context(app)
        await lifespan.__aenter__()
        shutdown = None
        try:
            async with client:
                project = await project_import(client)
                original_request = project_input(project)
                response = await client.post(project_url(project), json=original_request)
                assert response.status_code == 201
                run_id = response.json()["id"]
                await asyncio.wait_for(started.wait(), 5)
                publish.set()
                await asyncio.wait_for(completion_entered.wait(), 5)
                publication = engine.store.run(run_id)["publication"]
                assert publication["status"] == "saved"
                assert intent_rows(tmp_path)[0][-1] == 0
                current = app.state.project_store.get_project(project["id"])
                new_request = project_input(current, "terminal-intent-next")
                assert (await client.post(project_url(project), json=new_request)).status_code == 409
                replay = await client.post(project_url(project), json=original_request)
                assert replay.status_code == 201 and replay.json()["id"] == run_id

            shutdown = asyncio.create_task(lifespan.__aexit__(None, None, None))
            await asyncio.wait_for(asyncio.gather(engine.tasks[run_id], return_exceptions=True), 5)
            assert not shutdown.done() and not engine.finalizers[run_id].done()
            assert engine.admission.active == 1 and intent_rows(tmp_path)[0][-1] == 0
            complete.set()
            await asyncio.wait_for(shutdown, 5)

            expected_error = sqlite3.IntegrityError if fault == "abort" else RuntimeErrorSafe
            assert isinstance(engine.finalizers[run_id].exception(), expected_error)
            before = engine.export(run_id)
            assert before["run"]["status"] == "succeeded" and before["run"]["publication"] == publication
            assert engine.admission.active == 1 and intent_rows(tmp_path)[0][-1] == 0
            assert len(app.state.project_store.revisions(project["id"])) == 2
            assert not {"terminal", "admission_released"} & {event["type"] for event in before["events"]}
            failed, = [event["data"] for event in before["events"] if event["type"] == "request_completion_failed"]
            assert failed["completion_unknown"] and failed["run_id"] == run_id
            engine.runtime._post.assert_not_called()
            engine.runtime._command.assert_not_called()
        finally:
            complete.set()
            if shutdown is None:
                await lifespan.__aexit__(None, None, None)
            elif not shutdown.done():
                await shutdown

        blocked, blocked_engine, _ = project_setup(tmp_path)
        with pytest.raises(expected_error):
            async with blocked.router.lifespan_context(blocked):
                pytest.fail("Startup must not accept requests while intent completion is unconfirmed")
        assert blocked_engine.export(run_id) == before and intent_rows(tmp_path)[0][-1] == 0
        with closing(sqlite3.connect(request_db)) as db, db:
            db.execute("DROP TRIGGER deny_request_completion")

        restart, current, client = project_setup(tmp_path)
        async with restart.router.lifespan_context(restart), client:
            after = current.export(run_id)
            assert after["run"] == before["run"]
            assert intent_rows(tmp_path)[0][-1] == 1 and current.admission.active == 0
            terminal, = [event for event in after["events"] if event["type"] == "terminal"]
            release, = [event["data"] for event in after["events"] if event["type"] == "admission_released"]
            assert terminal["data"]["publication"] == publication
            assert after["events"][:len(before["events"])] == before["events"]
            assert all(release[key] == failed[key] for key in ("lease_id", "run_id", "generation"))
            assert release["prior_generation_expired"]
            assert len(restart.state.project_store.revisions(project["id"])) == 2
            replay = await client.post(project_url(project), json=original_request)
            assert replay.status_code == 201 and replay.json()["id"] == run_id and not current.tasks
        second, current, _ = project_setup(tmp_path)
        async with second.router.lifespan_context(second):
            assert current.export(run_id) == after and intent_rows(tmp_path)[0][-1] == 1
            assert len(second.state.project_store.revisions(project["id"])) == 2
            current.runtime._post.assert_not_called()
            current.runtime._command.assert_not_called()
        print(json.dumps({"case": f"intent_fault_{fault}", "first_shutdown_waited": True,
                          "lease_retained_during_fault": True, "startup_failed_while_faulted": True,
                          "startup_completed_intent": True, "publication_unique": True,
                          "second_restart_unchanged": True, "models": 0, "docker": 0}))
    asyncio.run(verify())


@pytest.mark.parametrize("failed_step_saved", [False, True])
def test_terminal_recovery_preserves_existing_terminal_and_first_step_evidence(tmp_path, failed_step_saved):
    _, prior, _ = project_setup(tmp_path)
    lease = prepare_terminal(prior, has_running_step=failed_step_saved)
    step = {"id": "worker-1", "status": "failed", "finished_at": "existing-time", "error": INTERRUPTED_STEP}
    if failed_step_saved:
        prior.store.step(lease.run_id, step)
        prior.store.event(lease.run_id, "task_interrupted", "Original step receipt", step["id"], step)
    terminal = prior.store.event(lease.run_id, "terminal", "Original terminal receipt")
    before = prior.export(lease.run_id)

    async def verify():
        app, current, _ = project_setup(tmp_path)
        async with app.router.lifespan_context(app):
            after = current.export(lease.run_id)
            assert [event for event in after["events"] if event["type"] == "terminal"] == [terminal]
            assert after["events"][:len(before["events"])] == before["events"]
            if failed_step_saved:
                assert after["run"]["task_graph"] == [step]
                assert after["steps"] == before["steps"] and after["steps"] == [step]
                assert [event["type"] for event in after["events"]].count("task_interrupted") == 1
            else:
                assert after["run"] == before["run"]
                assert len(after["events"]) == len(before["events"]) + 1
            assert after["events"][-1]["type"] == "admission_released"
    asyncio.run(verify())


if __name__ == "__main__":
    path, mode = sys.argv[1:]
    asyncio.run(crash_after_durable_business_state(Path(path), mode))
