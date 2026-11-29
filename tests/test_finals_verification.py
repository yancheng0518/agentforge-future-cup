"""AF-D3 host gate checks with local ASGI, private fixtures and substituted transports."""
import asyncio
from contextlib import closing
from copy import deepcopy
import io
import json
from pathlib import Path
import sqlite3
from unittest.mock import AsyncMock, Mock
from uuid import uuid4
import zipfile

import pytest

from test_finals_admission import project_input, project_setup, project_url
from test_projects_api import ROOT
from agentforge.autonomous import DecisionRejected
from agentforge.autonomous_model import AutonomousModel, ModelProtocolError, ModelTransportError, canonical_sha256
from agentforge.autonomous_sandbox import RUNNER_FILES
from agentforge.completion_gate import completion_gate, digest, expected_envelope, verification_context

IMAGE = "sha256:" + "a" * 64
SENTINEL = "maintainer-private-alpha-6874"
SOURCES = {"numbers.py": "def add(a,b):\n    return a+b\n\ndef subtract(a,b):\n    return abs(a-b)\n"}
GOOD = {"numbers.py": SOURCES["numbers.py"].replace("abs(a-b)", "a-b")}
PRIVATE_SUITE = f'''import unittest
from bridge import call
class PrivateTests(unittest.TestCase):
    def test_signed(self):
        print({SENTINEL!r})
        self.assertEqual(call('numbers', 'subtract', 1, 5), -4)
'''
PUBLIC_SUITE = '''import unittest
from bridge import call
class PublicTests(unittest.TestCase):
    def test_positive(self):
        self.assertEqual(call('numbers', 'subtract', 5, 2), 3)
    def test_zero(self):
        self.assertEqual(call('numbers', 'subtract', 0, 0), 0)
    def test_positive_with_negative(self):
        self.assertEqual(call('numbers', 'subtract', 4, -1), 5)
'''
REPAIR = {"write_paths": ["numbers.py"], "actual": "A negative difference lost its sign.",
          "expected": "The subtraction preserves the sign."}
PASSED_REVIEW = {"passed": True, "issues": [], "summary": "Substituted semantic review passed"}


def decision(action, **data):
    return {"action": action, "summary": "Scripted development action", **data}


class ScriptedModel:
    def __init__(self, actions, review=None):
        self.actions = iter(actions)
        self.contexts = []
        self.reviews = []
        self.review = PASSED_REVIEW if review is None else review
        self.prepare_calls = 0

    async def prepare(self, run, feedback=None):
        self.prepare_calls += 1
        return {"status": "ready", "summary": "Subtraction", "specification": "Maintain add and signed subtract.",
                "assumptions": [], "files": {}, "acceptance": PUBLIC_SUITE}

    async def review_contract(self, run, proposal):
        return PASSED_REVIEW

    async def decide(self, run, context):
        self.contexts.append(deepcopy(context))
        next_action = next(self.actions)
        if isinstance(next_action, Exception):
            raise next_action
        return next_action

    async def review_final(self, run, context):
        self.reviews.append(deepcopy(context))
        return self.review


class CommandFixture:
    def __init__(self):
        self.roles = []
        self.nonces = []
        self.maintainer_count = 1
        self.image = IMAGE
        self.cancel_maintainer = False
        self.maintainer_entered = asyncio.Event()
        self.allow_maintainer = asyncio.Event()

    async def command(self, args, timeout=8):
        if args[1:3] == ["image", "inspect"]:
            return 0, self.image, ""
        if args[1:3] == ["container", "ls"]:
            return 0, "", ""
        if args[1] != "run":
            raise AssertionError(f"Unexpected substituted command: {args[1]}")
        mounts = {fields[1].split("=", 1)[1]: Path(fields[0].split("=", 1)[1])
                  for option in (args[index + 1] for index, item in enumerate(args) if item == "--mount")
                  for fields in [option.removeprefix("type=bind,").split(",")]}
        nonce, role = args[-2:]
        maintainer = role == "maintainer"
        self.roles.append(role)
        self.nonces.append(nonce)
        trusted = mounts.get("/root/.agentforge-private-suite.py") if maintainer else mounts["/trusted"] / "test_acceptance.py"
        assert (SENTINEL in trusted.read_text(encoding="utf-8")) is maintainer
        files = (mounts["/candidate"] / "numbers.py").read_text(encoding="utf-8")
        if maintainer and self.cancel_maintainer:
            self.maintainer_entered.set()
            await self.allow_maintainer.wait()
        failed = maintainer and "abs(a-b)" in files
        count = self.maintainer_count if maintainer else 3
        receipt = {"nonce": nonce, "verification_role": role, "passed": not failed,
                   "tests": count, "discovered": count, "failures": int(failed),
                   "errors": 0, "skipped": 0, "expected_failures": 0}
        raw = f"{SENTINEL}\n" if maintainer else ""
        return int(failed), raw + "AGENTFORGE_AUTONOMOUS=" + json.dumps(receipt), raw


def setup(tmp_path, actions, review=None):
    app, engine, client = project_setup(tmp_path)
    fixture = CommandFixture()
    engine.model = ScriptedModel(actions, review)
    engine.start = type(engine).start.__get__(engine)
    engine.runtime.settings["docker_backend"] = "native"
    engine.runtime._command = AsyncMock(side_effect=fixture.command)
    app.state.web_recover = AsyncMock()
    app.state.web_close = AsyncMock()
    return app, engine, client, fixture


async def imported(app, client, *, files=SOURCES, install=True, approve=True):
    result = await client.post("/api/projects/import", json={"name": "Local paired fixture", "files": files})
    assert result.status_code == 201, result.text
    project = result.json()
    revision = app.state.project_store.revision(project["id"], project["head_revision_id"])
    suites = app.state.maintainer_suites
    suites.require(project["id"])
    if install:
        runner = ROOT / "sandbox/autonomous"
        runner_sha = canonical_sha256({name: digest((runner / name).read_text(encoding="utf-8")) for name in RUNNER_FILES})
        suites.install(revision, suite_id="signed-subtraction", version=1, source=PRIVATE_SUITE,
                       expected_test_count=1, runner_sha256=runner_sha, image=IMAGE, repair=REPAIR if approve else None)
    return project


async def submitted(engine, client, project):
    result = await client.post(project_url(project), json=project_input(project))
    assert result.status_code == 201, result.text
    run_id = result.json()["id"]
    await engine.tasks[run_id]
    return run_id


def types(engine, run_id, kind):
    return [event["data"] for event in engine.store.events(run_id) if event["type"] == kind]


def test_d3_project_repair_uses_both_roles_and_releases_one_public_version(tmp_path):
    async def scenario():
        app, engine, client, commands = setup(tmp_path, [
            decision("verify"), decision("edit", files=GOOD), decision("verify"), decision("finish")])
        async with app.router.lifespan_context(app), client:
            project = await imported(app, client)
            run_id = await submitted(engine, client, project)
            run = engine.store.run(run_id)
            assert run["status"] == "succeeded", run["summary"]
            assert run["repair"]["repair_round"] == 1
            assert run["repair"]["status"] == "verified"
            assert len(run["verifications"]) == 3
            assert all(record["verification_role"] == "ai_frozen" for record in run["verifications"])
            events = types(engine, run_id, "verification")
            assert [(event["sequence"], event["verification_role"]) for event in events] == [
                (1, "ai_frozen"), (1, "maintainer"), (2, "ai_frozen"), (2, "maintainer"), (3, "ai_frozen"), (3, "maintainer")]
            assert commands.roles == ["ai_frozen", "maintainer"] * 3 and len(set(commands.nonces)) == 6
            gates = types(engine, run_id, "completion_gate")
            assert any(item["disagreement"] and item["failure_category"] == "business_assertion" for item in gates)
            assert [item["stage"] for item in gates][-3:] == ["before_review", "after_review", "publication"]
            repaired = types(engine, run_id, "repair_candidate")[0]
            assert repaired["candidate_sha256"] != repaired["after_candidate_sha256"]
            assert repaired["after_candidate_sha256"] == canonical_sha256(GOOD)
            assert len(engine.model.reviews) == 1
            assert any(context.get("repair", {}).get("template_id") == "repair_assertion"
                       for context in engine.model.contexts)
            publication = run["publication"]
            assert publication["status"] == "saved"
            assert publication["candidate_sha256"] == run["verified_hash"] == canonical_sha256(GOOD)
            assert publication["receipt_ids"] == gates[-1]["receipt_ids"]
            raw = engine.maintainer_suites.read_receipt(events[1]["receipt_id"])
            assert SENTINEL in raw["result"]["stdout"] and SENTINEL in raw["result"]["stderr"]

            detail = await client.get(f"/api/autonomous/runs/{run_id}")
            project_api = await client.get(f"/api/projects/{project['id']}")
            revision = await client.get(f"/api/projects/{project['id']}/revisions/{publication['revision_id']}")
            version_zip = await client.get(f"/api/projects/{project['id']}/revisions/{publication['revision_id']}/download")
            candidate_zip = await client.get(f"/api/autonomous/runs/{run_id}/candidate.zip")
            for content in (detail.text, project_api.text, revision.text, json.dumps(engine.model.contexts),
                            json.dumps(engine.model.reviews), json.dumps(engine.export(run_id))):
                assert SENTINEL not in content and not any(nonce in content for nonce in commands.nonces)
                assert "verification-private" not in content
            for zip_response in (version_zip, candidate_zip):
                assert zip_response.status_code == 200
                with zipfile.ZipFile(io.BytesIO(zip_response.content)) as archive:
                    assert archive.read("numbers.py").decode() == GOOD["numbers.py"]
                    assert all(SENTINEL.encode() not in archive.read(name) for name in archive.namelist())
            evidence = engine.runtime._run_dir(run_id)
            assert all(SENTINEL.encode() not in path.read_bytes() for path in evidence.rglob("*") if path.is_file())
            await app.state.project_publish(run_id)
            assert len(app.state.project_store.revisions(project["id"])) == 2
            assert engine.store.run(run_id)["publication"] == publication
            engine.sandbox.read = AsyncMock(side_effect=OSError("Synthetic candidate offline after save"))
            await app.state.project_publish(run_id)
            assert engine.store.run(run_id)["publication"] == publication
            engine.sandbox.read.assert_not_awaited()
            engine.runtime._post.assert_not_called()
            print(json.dumps({"case": "paired_repair", "public_version": publication,
                              "verification_containers": len(commands.roles), "private_sentinel_exposed": False,
                              "repair_rounds": run["repair"]["repair_round"], "real_models": 0, "real_docker": 0}))
    asyncio.run(scenario())


def test_d3_required_suite_missing_never_falls_back_or_calls_model(tmp_path):
    async def scenario():
        app, engine, client, commands = setup(tmp_path, [])
        async with app.router.lifespan_context(app), client:
            project = await imported(app, client, install=False)
            rejected = await client.post(project_url(project), json={**project_input(project), "verification_policy": {}})
            assert rejected.status_code == 422
            run_id = await submitted(engine, client, project)
            run = engine.store.run(run_id)
            assert run["status"] == "failed" and run["verification_policy"]["required"]
            assert run["summary"] == "maintenance_policy_unavailable"
            assert not commands.roles and engine.model.prepare_calls == 0
            assert len(app.state.project_store.revisions(project["id"])) == 1
    asyncio.run(scenario())


def test_d3_losing_the_entire_private_root_preserves_project_applicability(tmp_path):
    async def scenario():
        app, engine, client, commands = setup(tmp_path, [])
        async with app.router.lifespan_context(app), client:
            project = await imported(app, client)
            root = engine.maintainer_suites.root
            root.rename(root.with_name("unavailable-verification-fixture"))
            run_id = await submitted(engine, client, project)
            assert engine.store.run(run_id)["verification_policy"]["required"]
            assert engine.store.run(run_id)["summary"] == "maintenance_policy_unavailable"
            assert engine.model.prepare_calls == 0 and not commands.roles
    asyncio.run(scenario())


@pytest.mark.parametrize("change,reason", [
    ("none", "passed"),
    ("missing", "verification_missing"),
    ("role", "receipt_identity_mismatch"),
    ("nonce", "receipt_identity_mismatch"),
    ("replayed_nonce", "receipt_replayed"),
    ("duplicate_receipt", "receipt_replayed"),
    ("count", "receipt_count_mismatch"),
    ("old_sequence", "receipt_identity_mismatch"),
    ("environment", "maintenance_environment_mismatch"),
    ("candidate", "receipt_identity_mismatch"),
    ("absent_review", "semantic_review_missing"),
    ("deny_review", "semantic_review_rejected"),
])
def test_d3_gate_requires_current_candidate_verified_in_both_roles(change, reason):
    run = {"id": "run-unit", "project_id": "project-unit", "project_context": {"source_sha256": "a" * 64},
           "base_revision_id": "revision-unit", "verifications": [{}],
           "acceptance_manifest": {"total_test_count": 3}, "intake": {"status": "completed"}}
    candidate = {"candidate_sha256": "b" * 64, "suite_sha256": "c" * 64, "runner_sha256": "d" * 64,
                 "image": IMAGE, "verification_kind": "python"}
    policy = {"required": True, "project_id": "project-unit", "baseline_revision_id": "revision-unit", "baseline_sha256": "a" * 64,
              "sha256": "e" * 64, "expected_test_count": 1, "runner_sha256": "d" * 64,
              "image": IMAGE, "verification_kind": "python"}
    receipts = {}
    for role, count in [("ai_frozen", 3), ("maintainer", 1)]:
        expected = expected_envelope(run, candidate, policy, role, 1)
        nonce = uuid4().hex
        raw = {**expected, "status": "passed", "isolated": True, "exit_code": 0, "container_invoked": True,
               "test_count": count, "cleanup": {"status": "confirmed_absent"},
               "attestation": {"nonce": nonce, "verification_role": role, "passed": True,
                               "tests": count, "discovered": count, "failures": 0, "errors": 0,
                               "skipped": 0, "expected_failures": 0}}
        receipts[role] = {"envelope": expected, "nonce": nonce, "receipt_id": uuid4().hex, "result": raw}
    review = {**PASSED_REVIEW, "candidate_hash": candidate["candidate_sha256"],
              "verification_context_sha256": verification_context(candidate, policy)}
    maintain = receipts["maintainer"]
    if change == "missing":
        receipts.pop("maintainer")
    elif change == "role":
        maintain["result"]["attestation"]["verification_role"] = "ai_frozen"
    elif change == "nonce":
        maintain["result"]["attestation"]["nonce"] = uuid4().hex
    elif change == "replayed_nonce":
        maintain["nonce"] = receipts["ai_frozen"]["nonce"]
        maintain["result"]["attestation"]["nonce"] = maintain["nonce"]
    elif change == "duplicate_receipt":
        maintain["receipt_id"] = receipts["ai_frozen"]["receipt_id"]
    elif change == "count":
        maintain["result"]["attestation"]["discovered"] = 2
    elif change == "old_sequence":
        run["verifications"].append({})
    elif change == "environment":
        candidate["image"] = "sha256:" + "f" * 64
    elif change == "candidate":
        candidate["candidate_sha256"] = "b" * 63 + "a"
    elif change == "absent_review":
        review = None
    elif change == "deny_review":
        review["passed"] = False
    gate = completion_gate(run, candidate, policy, receipts, review)
    assert gate["reason"] == reason
    assert (gate["status"] == "passed") is (change == "none")
    assert (gate["status"] == "needs_review") is (change == "absent_review")


def test_d3_subtests_count_assertion_occurrences_separately_from_methods(tmp_path):
    async def scenario():
        app, engine, client, commands = setup(tmp_path, [decision("stop")])
        substitute = commands.command

        async def two_subtests(args, timeout=8):
            code, out, err = await substitute(args, timeout)
            if args[1] == "run" and args[-1] == "maintainer":
                text, payload = out.split("AGENTFORGE_AUTONOMOUS=", maxsplit=1)
                raw = json.loads(payload)
                raw["failures"] = 2
                out = text + "AGENTFORGE_AUTONOMOUS=" + json.dumps(raw)
            return code, out, err

        engine.runtime._command = AsyncMock(side_effect=two_subtests)
        async with app.router.lifespan_context(app), client:
            project = await imported(app, client)
            run_id = await submitted(engine, client, project)
            assert engine.store.run(run_id)["status"] == "needs_human"
            receipt = types(engine, run_id, "verification")[-1]
            assert (receipt["expected_test_count"], receipt["discovered"], receipt["tests"], receipt["failures"]) == (1, 1, 1, 2)
            assert receipt["status"] == "failed"
            assert types(engine, run_id, "completion_gate")[-1]["reason"] == "business_assertion"
            assert not types(engine, run_id, "failure_classified")
            assert len(app.state.project_store.revisions(project["id"])) == 1
    asyncio.run(scenario())


def test_d3_repair_defers_preexisting_tasks_and_only_released_candidate_contains_approved_edits(tmp_path):
    def task(identity, path, priority):
        return {"id": identity, "title": identity, "instructions": "Controlled work fixture.",
                "depends_on": [], "write_paths": [path], "priority": priority}

    async def scenario():
        app, engine, client, _ = setup(tmp_path, [
            decision("dispatch", tasks=[task("prepare", "numbers.py", 2),
                                        {**task("parked", "notes.py", 2), "required_capabilities": ["notes"]}]),
            decision("verify"), decision("dispatch", tasks=[task("fix", "numbers.py", 0)]),
            decision("cancel", task_ids=["parked"]), decision("verify"), decision("finish")])
        workers = []

        async def work(run, assignment, context):
            workers.append(assignment["id"])
            patches = {"prepare": SOURCES, "parked": {"notes.py": "CONTROL = True\n"}, "fix": GOOD}
            return {"files": patches[assignment["id"]], "summary": "Fixture worker"}

        engine.model.work = work
        async with app.router.lifespan_context(app), client:
            project = await imported(app, client)
            result = await client.post(project_url(project), json={**project_input(project), "budget": {"max_parallel": 1}})
            run_id = result.json()["id"]
            await engine.tasks[run_id]
            run = engine.store.run(run_id)
            assert run["status"] == "succeeded" and run["publication"]["status"] == "saved"
            assert workers == ["prepare", "fix"]
            deferred, = [item for event in types(engine, run_id, "dispatch") for item in event["decisions"]
                         if item.get("reason") == "repair_scope"]
            assert deferred["task_id"] == "parked" and deferred["outcome"] == "deferred"
            version = app.state.project_store.revision(project["id"], run["publication"]["revision_id"])
            assert version["files"] == GOOD and await engine.sandbox.read(run_id) == GOOD
            assert run["repair"]["repair_round"] == 1
    asyncio.run(scenario())


def test_d3_repair_rechecks_the_current_scope_when_applying_worker_result(tmp_path):
    async def scenario():
        app, engine, client, _ = setup(tmp_path, [])
        async with app.router.lifespan_context(app), client:
            project = await imported(app, client)
            engine.start = Mock(side_effect=lambda _: asyncio.create_task(asyncio.Event().wait()))
            result = await client.post(project_url(project), json=project_input(project))
            run_id = result.json()["id"]
            assert await engine._prepare_requirement(run_id)
            graph = [{"id": "preexisting", "status": "running", "write_paths": ["notes.py"]}]
            run = engine.store.update_run(run_id, task_graph=graph)
            # The result was selected under the previous snapshot. The apply boundary
            # sees the narrower approval current at commit.
            engine.store.update_run(run_id, repair={"status": "pending", "write_paths": ["numbers.py"]})
            result = {"summary": "Earlier assignment", "files": {"notes.py": "CONTROL = True\n"}}
            await engine._apply_wave_results(run, graph, graph, [result], 1)
            assert await engine.sandbox.read(run_id) == SOURCES
            saved = engine.store.run(run_id)["task_graph"][0]
            assert saved["status"] == "failed" and saved["reason"] == "repair_scope"
    asyncio.run(scenario())


def test_d3_recovery_checks_durable_version_even_after_completed_intent(tmp_path):
    def backup(source, target):
        with closing(sqlite3.connect(source)) as src, closing(sqlite3.connect(target)) as dest:
            src.backup(dest)

    async def scenario():
        app, engine, client, transport = setup(tmp_path, [decision("finish")])
        projects = app.state.project_store
        before_publish = tmp_path / "projects-before.sqlite3"
        after_publish = tmp_path / "projects-after.sqlite3"
        async with app.router.lifespan_context(app), client:
            project = await imported(app, client, files=GOOD)
            backup(projects.path, before_publish)
            run_id = await submitted(engine, client, project)
            run = engine.store.run(run_id)
            assert run["publication"]["status"] == "saved"
            publication = run["publication"]
            known_version = publication["revision_id"]
            backup(projects.path, after_publish)
            engine.store.create_run({"id": "legacy-archive", "status": "succeeded", "engine": engine.revision,
                                     "project_id": project["id"], "publication": {"status": "saved", "number": 5}})
            legacy = engine.export("legacy-archive")
            backup(before_publish, projects.path)
            assert projects.revision_for_run(run_id) is None
            assert (await engine.assess_completion(run_id))[0]["status"] == "passed"
        restart, engine, client, commands = setup(tmp_path, [])
        projects = restart.state.project_store
        projects.promote = Mock(side_effect=AssertionError("Recovery cannot publish"))
        async with restart.router.lifespan_context(restart), client:
            current = engine.store.run(run_id)
            assert current["status"] == "succeeded"
            assert current["publication"]["status"] == "not_saved" and current["publication"]["completion_unknown"]
            assert current["publication"]["reason_code"] == "publication_revision_unconfirmed"
            assert current["publication"]["previous_revision_id"] == known_version
            assert len(projects.revisions(project["id"])) == 1
            previous = engine.export(run_id)
            await restart.state.project_publish(run_id)
            await restart.state.project_recover()
            assert engine.export(run_id) == previous and engine.export("legacy-archive") == legacy
            assert (await client.post(project_url(project), json=project_input(project))).json()["id"] == run_id
            assert len(projects.revisions(project["id"])) == 1 and not commands.roles
            assert (await client.get(f"/api/projects/{project['id']}/revisions/{known_version}")).status_code == 404
            projects.promote.assert_not_called()
            backup(after_publish, projects.path)
            await restart.state.project_recover()
            assert engine.store.run(run_id)["publication"] == publication
            assert len(projects.revisions(project["id"])) == 2 and engine.export("legacy-archive") == legacy
            assert len(transport.roles) == 2
    asyncio.run(scenario())


def test_d3_publication_rechecks_candidate_after_semantic_approval(tmp_path):
    async def scenario():
        app, engine, client, _ = setup(tmp_path, [decision("finish")])
        publish = engine.completion_callback

        async def mutate_before_publication(run_id):
            await engine.sandbox.apply(run_id, SOURCES, list(SOURCES))
            await publish(run_id)

        engine.completion_callback = mutate_before_publication
        async with app.router.lifespan_context(app), client:
            project = await imported(app, client, files=GOOD)
            run_id = await submitted(engine, client, project)
            run = engine.store.run(run_id)
            assert run["status"] == "succeeded"
            assert run["publication"]["status"] == "not_saved"
            assert len(app.state.project_store.revisions(project["id"])) == 1
            gate = types(engine, run_id, "completion_gate")[-1]
            assert gate["stage"] == "publication" and gate["status"] == "blocked"
    asyncio.run(scenario())


def test_d3_changed_candidate_during_review_is_blocked_by_post_review_gate(tmp_path):
    async def scenario():
        app, engine, client, _ = setup(tmp_path, [decision("finish"), decision("stop")])
        original_review = engine.model.review_final

        async def review_then_change(run, context):
            answer = await original_review(run, context)
            await engine.sandbox.apply(run["id"], SOURCES, list(SOURCES))
            return answer

        engine.model.review_final = review_then_change
        async with app.router.lifespan_context(app), client:
            project = await imported(app, client, files=GOOD)
            run_id = await submitted(engine, client, project)
            run = engine.store.run(run_id)
            assert run["status"] == "needs_human" and run["verified_hash"] is None
            gate = types(engine, run_id, "completion_gate")[-1]
            assert gate["stage"] == "after_review" and gate["status"] == "blocked"
            assert gate["candidate_sha256"] == canonical_sha256(SOURCES)
            assert len(app.state.project_store.revisions(project["id"])) == 1
    asyncio.run(scenario())


def test_d3_semantic_rejection_cannot_be_retried_at_same_candidate(tmp_path):
    async def scenario():
        denied = {"passed": False, "issues": ["Controlled semantic gap"], "summary": "Reference gap remains"}
        app, engine, client, _ = setup(tmp_path, [decision("finish"), decision("finish")], denied)
        async with app.router.lifespan_context(app), client:
            project = await imported(app, client, files=GOOD)
            run_id = await submitted(engine, client, project)
            run = engine.store.run(run_id)
            assert run["status"] == "needs_human" and len(engine.model.reviews) == 1
            assert run["repair"]["reason"] == "candidate_repeated"
            assert len(app.state.project_store.revisions(project["id"])) == 1
    asyncio.run(scenario())


def test_d3_budget_finalization_uses_same_gate_and_denies_missing_receipt(tmp_path):
    async def scenario():
        app, engine, client, commands = setup(tmp_path, [])
        async with app.router.lifespan_context(app), client:
            project = await imported(app, client, files=GOOD)
            engine.start = Mock(side_effect=lambda _: asyncio.create_task(asyncio.Event().wait()))
            response = await client.post(project_url(project), json=project_input(project))
            run_id = response.json()["id"]
            assert await engine._prepare_requirement(run_id)
            run = engine.store.run(run_id)
            ids = run["verification_sequences"][0]["receipt_ids"]
            engine.maintainer_suites._path("receipts", ids["maintainer"] + ".json").unlink()
            await engine._finalize_budget(run_id, "Synthetic wall-clock reserve")
            assert engine.store.run(run_id)["status"] == "needs_human"
            assert [gate["stage"] for gate in types(engine, run_id, "completion_gate")][-1] == "budget"
            assert len(commands.roles) == 2 and not engine.model.reviews
            assert len(app.state.project_store.revisions(project["id"])) == 1
    asyncio.run(scenario())


def test_d3_cancellation_keeps_private_abort_off_public_surfaces(tmp_path):
    async def scenario():
        app, engine, client, commands = setup(tmp_path, [])
        commands.cancel_maintainer = True
        async with app.router.lifespan_context(app), client:
            project = await imported(app, client, files=GOOD)
            response = await client.post(project_url(project), json=project_input(project))
            run_id = response.json()["id"]
            await asyncio.wait_for(commands.maintainer_entered.wait(), 3)
            task = engine.tasks[run_id]
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            assert engine.store.run(run_id)["status"] == "blocked"
            receipts = types(engine, run_id, "verification")
            assert [entry["verification_role"] for entry in receipts] == ["ai_frozen", "maintainer"]
            maintainer = receipts[-1]
            assert maintainer["status"] == "blocked" and maintainer["receipt_id"]
            assert engine.maintainer_suites.read_receipt(maintainer["receipt_id"])["result"]["completion_unknown"]
            assert SENTINEL not in json.dumps(engine.export(run_id))
            assert "result_record" not in types(engine, run_id, "verification_interrupted")[-1]
            assert len(app.state.project_store.revisions(project["id"])) == 1
    asyncio.run(scenario())


def test_d3_versioned_prompt_template_comes_from_host_repair_context(tmp_path):
    async def scenario():
        _, engine, _, _ = setup(tmp_path, [])
        model = AutonomousModel(engine.runtime, engine.store)
        model._invoke = AsyncMock(return_value=decision("verify"))
        await model.decide({"requirement": "Signed subtraction"}, {
            "repair": {"template_id": "repair_assertion", "template_version": 1, **REPAIR}})
        _, role, _, prompt, context, _ = model._invoke.await_args.args
        assert role == "main" and "repair_assertion@1" in prompt
        assert context["repair"]["expected"] == REPAIR["expected"] and SENTINEL not in prompt
    asyncio.run(scenario())

@pytest.mark.parametrize("actions,expected", [
    ([decision("verify"), decision("edit", files=SOURCES)], "candidate_unchanged"),
    ([decision("verify"), decision("edit", files={"numbers.py": SOURCES["numbers.py"] + "\n# still wrong\n"}),
      decision("verify")], "failure_not_improved"),
])
def test_d3_repair_stops_when_candidate_or_failure_does_not_improve(tmp_path, actions, expected):
    async def scenario():
        app, engine, client, commands = setup(tmp_path, actions)
        async with app.router.lifespan_context(app), client:
            project = await imported(app, client)
            run_id = await submitted(engine, client, project)
            run = engine.store.run(run_id)
            assert run["status"] == "needs_human" and run["repair"]["reason"] == expected
            assert run["repair"]["repair_round"] == int(expected == "failure_not_improved")
            assert len(app.state.project_store.revisions(project["id"])) == 1
    asyncio.run(scenario())


@pytest.mark.parametrize("error,category", [
    (ModelProtocolError("Substituted JSON contract failure"), "protocol_format"),
    (ModelTransportError("Substituted supplier HTTP 429"), "provider_transport"),
])
def test_d3_transport_and_format_failure_do_not_count_as_repair(tmp_path, error, category):
    async def scenario():
        app, engine, client, _ = setup(tmp_path, [error])
        async with app.router.lifespan_context(app), client:
            project = await imported(app, client, files=GOOD)
            run_id = await submitted(engine, client, project)
            assert engine.store.run(run_id)["status"] == "failed"
            assert "repair" not in engine.store.run(run_id)
            assert types(engine, run_id, "failure_classified")[0]["failure_category"] == category
    asyncio.run(scenario())
