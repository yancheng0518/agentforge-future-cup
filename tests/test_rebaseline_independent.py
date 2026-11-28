"""Independent rebaseline controls using project API and substituted transport."""

import asyncio
from pathlib import Path
from unittest.mock import patch

import pytest

from agentforge.autonomous_model import canonical_sha256
from agentforge.autonomous_sandbox import RUNNER_FILES
from agentforge.completion_gate import digest
from agentforge.runtime import Runtime
from test_finals_verification import (
    GOOD, IMAGE, PRIVATE_SUITE, decision, project_input, project_url, setup, types,
)


ROOT = Path(__file__).resolve().parents[1]


async def import_with_suite(app, client, name):
    response = await client.post("/api/projects/import", json={"name": name, "files": GOOD})
    assert response.status_code == 201
    project = response.json()
    url = f"/api/projects/{project['id']}/revisions/{project['head_revision_id']}"
    lookup = await client.get(url)
    assert lookup.status_code == 200
    revision = lookup.json()
    assert revision["source_sha256"] == canonical_sha256(GOOD)
    runner = ROOT / "sandbox/autonomous"
    runner_sha = canonical_sha256({
        name: digest((runner / name).read_text(encoding="utf-8")) for name in RUNNER_FILES
    })
    store = app.state.maintainer_suites
    policy = store.install(
        revision, suite_id="rebaseline-registration-control", version=1, source=PRIVATE_SUITE,
        expected_test_count=1, runner_sha256=runner_sha, image=IMAGE,
    )
    assert store.freeze(revision) == policy
    assert policy["baseline_revision_id"] == revision["id"]
    assert policy["baseline_sha256"] == revision["source_sha256"]
    return project, revision, policy


async def start(engine, client, project, payload=None):
    result = await client.post(project_url(project), json=payload or project_input(project))
    assert result.status_code == 201, result.text
    run_id = result.json()["id"]
    await engine.tasks[run_id]
    return engine.store.run(run_id)


@pytest.fixture(autouse=True)
def no_real_model_transport():
    with patch.object(Runtime, "_post", side_effect=AssertionError("real model transport forbidden")) as post:
        yield
        post.assert_not_called()


def test_actual_project_requires_binding_of_each_revision_before_model_start(tmp_path):
    async def scenario():
        app, engine, client, commands = setup(tmp_path, [decision("finish")])
        prepare = engine.model.prepare
        accepted_policies = []

        async def inspect_binding(run, feedback=None):
            assert run["verification_policy"] == policy
            assert run["base_revision_id"] == revision["id"]
            accepted_policies.append(run["verification_policy"])
            return await prepare(run, feedback)

        engine.model.prepare = inspect_binding
        async with app.router.lifespan_context(app), client:
            project, revision, policy = await import_with_suite(app, client, "Primary rebaseline control")
            first = await start(engine, client, project)
            assert first["status"] == "succeeded"
            assert first["publication"]["status"] == "saved"
            assert accepted_policies == [policy]
            assert commands.roles == ["ai_frozen", "maintainer"]

            # Same project, same source, new immutable revision. The previous binding cannot cover it.
            next_revision = app.state.project_store.revision(project["id"], first["publication"]["revision_id"])
            assert next_revision["id"] != revision["id"]
            assert next_revision["source_sha256"] == revision["source_sha256"]
            assert app.state.maintainer_suites.freeze(next_revision) == {
                "required": True, "configuration_error": "maintenance_policy_unavailable",
            }
            second = await start(engine, client, project, {
                **project_input(project), "base_revision_id": next_revision["id"],
                "idempotency_key": "private-suite-required-for-distinct-v2",
            })
            assert second["base_revision_id"] == next_revision["id"]
            assert second["status"] == "failed"
            assert second["summary"] == "maintenance_policy_unavailable"
            assert accepted_policies == [policy]
            assert commands.roles == ["ai_frozen", "maintainer"]
            assert len(app.state.project_store.revisions(project["id"])) == 2

    asyncio.run(scenario())


def test_prior_run_receipt_cannot_release_same_candidate_in_another_project(tmp_path):
    async def scenario():
        app, engine, client, commands = setup(tmp_path, [
            decision("finish"), decision("finish"), decision("stop"),
        ])
        async with app.router.lifespan_context(app), client:
            old_project, _, _ = await import_with_suite(app, client, "Approved receipt control")
            first = await start(engine, client, old_project)
            assert first["publication"]["status"] == "saved"
            store = app.state.maintainer_suites
            original_reader = store.read_receipt
            prior_id = first["verification_sequences"][-1]["receipt_ids"]["maintainer"]
            prior_receipt = original_reader(prior_id)
            assert prior_receipt["result"]["status"] == "passed"
            new_project, new_revision, _ = await import_with_suite(app, client, "Cross-project receipt control")
            review_final = engine.model.review_final
            compared = []

            async def cross_bind_after_review(run, context):
                review = await review_final(run, context)
                current_id = engine.store.run(run["id"])["verification_sequences"][-1]["receipt_ids"]["maintainer"]
                current = original_reader(current_id)
                assert current["envelope"]["candidate_sha256"] == prior_receipt["envelope"]["candidate_sha256"]
                assert current["envelope"]["baseline_revision_id"] == new_revision["id"]
                assert current["envelope"]["run_id"] != prior_receipt["envelope"]["run_id"]
                compared.append(current_id)
                store.read_receipt = lambda receipt_id: (
                    {**prior_receipt, "receipt_id": current_id}
                    if receipt_id == current_id else original_reader(receipt_id)
                )
                return review

            engine.model.review_final = cross_bind_after_review
            second = await start(engine, client, new_project)
            assert len(compared) == 1 and len(commands.roles) == 4
            assert second["status"] == "needs_human"
            assert any(event["stage"] == "after_review" and event["reason"] == "receipt_identity_mismatch"
                       for event in types(engine, second["id"], "completion_gate"))
            assert len(app.state.project_store.revisions(new_project["id"])) == 1

    asyncio.run(scenario())
