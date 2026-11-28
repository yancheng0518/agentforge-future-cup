"""Exercise native project comparisons against an isolated in-process ASGI app.

The offline context disables both actual model transports before exposing a client.
The caller installs a deterministic model or transport and a verification fixture.
"""

from __future__ import annotations

import argparse
import asyncio
from contextlib import asynccontextmanager
import json
from time import monotonic, monotonic_ns

from collect import (TERMINAL, bind_maintainer, collect_project, get_json, import_payload, project_request)
from modes import experiment_model
from plan import check, digest_json, matrix


@asynccontextmanager
async def isolated_client(app):
    import httpx

    runtimes = {app.state.runtime, app.state.autonomous_engine.runtime}
    previous = [(runtime, runtime._post) for runtime in runtimes]

    def deny(*_args, **_kwargs):
        raise AssertionError("The local evaluation context forbids actual provider requests")

    for runtime, _ in previous:
        runtime._post = deny
    try:
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            yield client
    finally:
        for runtime, transport in previous:
            runtime._post = transport


async def prepare_project(client, app, slot, fixture, budget, suite, suite_source, *, dependency_id=None,
                          seed=None, repair=None):
    payload = import_payload(fixture, dependency_id=dependency_id, seed=seed)
    created = await client.post("/api/projects/import", json=payload)
    check(created.status_code == 201, f"Project import returned HTTP {created.status_code}")
    project = created.json()
    route = f'/api/projects/{project["id"]}/revisions/{project["head_revision_id"]}'
    revision = await get_json(client, route)
    check(revision["source_sha256"] == digest_json(payload["files"]), "Import does not match the frozen source or seed")
    registered = bind_maintainer(app.state.maintainer_suites, revision, suite, suite_source, repair=repair)
    return {"slot": slot, "project_id": project["id"], "base_revision_id": revision["id"], "binding": registered,
            "body": project_request(slot, fixture, revision, budget)}


async def submit_group(client, prepared, *, arrival_timeout=10, retain=None):
    """Issue all prepared project POSTs at the same barrier, and never replay a POST."""
    check(len(prepared) in {1, 2}, "Only the registered real-pressure widths 1 and 2 are supported")
    check(len({entry["project_id"] for entry in prepared}) == len(prepared), "Pressure sends require independent projects")
    barrier = asyncio.Barrier(len(prepared))

    async def submit(entry):
        slot, project = entry["slot"], entry["project_id"]
        ready = monotonic_ns()
        await asyncio.wait_for(barrier.wait(), arrival_timeout)
        issued = monotonic_ns()
        result = {"slot": slot["id"], "project_id": project, "base_revision_id": entry["base_revision_id"],
                  "barrier_ready_monotonic_ns": ready, "post_started_monotonic_ns": issued, "status": "submission_uncertain"}
        if retain:
            retain(result.copy())
        try:
            response = await client.post(f"/api/projects/{project}/runs", json=entry["body"])
        except Exception as exc:
            result["submission_error_type"] = type(exc).__name__
        else:
            value = response.json()
            run_id = value.get("id") if isinstance(value, dict) else None
            result.update(http=response.status_code, run_id=run_id, response_monotonic_ns=monotonic_ns(),
                          status="accepted" if response.status_code == 201 and run_id else "rejected"
                          if 400 <= response.status_code < 500 else "submission_uncertain")
        if retain:
            retain(result.copy())
        return result

    return await asyncio.gather(*(submit(entry) for entry in prepared))


async def finish_project(client, slot, ingress, *, timeout_s=60, poll_s=0.1):
    """Observe one accepted result without reposting it, including unsuccessful terminals."""
    if ingress["status"] != "accepted":
        return {**ingress, "ingress_status": ingress["status"], "saved": False}
    run_id = ingress["run_id"]
    project, baseline = ingress["project_id"], ingress["base_revision_id"]
    route = f"/api/autonomous/runs/{run_id}"
    deadline = monotonic() + timeout_s
    while monotonic() < deadline:
        run = (await get_json(client, route))["run"]
        if run["status"] in TERMINAL and (run["status"] != "succeeded" or run.get("publication")):
            return {**ingress, "ingress_status": "accepted", **await collect_project(client, slot, project, run_id, baseline)}
        await asyncio.sleep(poll_s)
    return {**ingress, "ingress_status": "accepted", "status": "observation_timeout", "saved": None}


def repair_observation(result, frozen_bad_sha256):
    trace = result["feedback_trace"]
    failed = [event for event in trace if event["type"] == "verification" and event["data"].get("status") == "failed"]
    first = next((event["data"] for event in failed if event["data"]["candidate_sha256"] == frozen_bad_sha256), None)
    feedback = [event["data"] for event in trace if event["type"] == "repair_feedback"]
    edits = [event["data"] for event in trace if event["type"] == "repair_candidate"]
    check(len(edits) <= 2, "Native repair exceeded the registered two-cycle limit")
    if result["saved"]:
        saved = result["saved_revision"]["source_sha256"]
        check(first and feedback and edits and saved != frozen_bad_sha256
              and any(edit["after_candidate_sha256"] == saved for edit in edits), "Saved run lacks linked seeded repair evidence")
    return {"first_seed_failure": first, "feedback": feedback, "code_changes": edits, "saved": result["saved"]}


@asynccontextmanager
async def comparison_mode(engine, slot, fixture, budget):
    """Configure one isolated trial and restore the caller's runtime afterwards."""
    prior = engine.model
    mode, limits, label = experiment_model(prior, slot, fixture, budget)
    settings = engine.runtime.settings
    original = settings.get("execution_policy")
    # The non-dynamic modes use the wave executor with predeclared controller steps.
    if label == "native-dynamic-decomposition":
        settings["execution_policy"] = "rolling"
    elif label != "native-entry":
        settings["execution_policy"] = "wave"
    engine.model = mode
    try:
        yield limits, label
    finally:
        engine.model = prior
        if original is None:
            settings.pop("execution_policy", None)
        else:
            settings["execution_policy"] = original


async def self_check():
    class Response:
        status_code = 201

        def __init__(self, identity):
            self.identity = identity

        def json(self):
            return {"id": self.identity}

    class FakeClient:
        async def post(self, route, *, json):
            await asyncio.sleep(0)
            return Response(route.split("/")[-2])

    plan = matrix()
    group = [slot for slot in plan["slots"] if slot.get("batch_tag") == "pressure-2"]
    prepared = [{"slot": slot, "project_id": f"p-{position}", "base_revision_id": f"v-{position}", "body": {}}
                for position, slot in enumerate(group, 1)]
    retained = []
    results = await submit_group(FakeClient(), prepared, retain=retained.append)
    check(all(row["status"] == "accepted" for row in results) and len(retained) == 4, "Ingress recording failed")
    check(max(row["barrier_ready_monotonic_ns"] for row in results) <= min(row["post_started_monotonic_ns"] for row in results),
          "A POST crossed the barrier early")
    return {"source": "fixed-local-fixture", "network_calls": 0, "docker_calls": 0, "paid_calls": 0,
            "accepted_mock_posts": len(results), "planned_units": plan["planned_units"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-check", action="store_true", required=True)
    parser.parse_args()
    print(json.dumps(asyncio.run(self_check()), ensure_ascii=False))


if __name__ == "__main__":
    main()
