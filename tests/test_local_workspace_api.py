"""Real local filesystem through public API; model transport is explicitly fake."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import threading
from unittest.mock import Mock

import httpx

from agentforge.app import create_app
from test_engine import StubRuntime
from test_local_workspace_engine import response
from test_local_workspace_store import prepare_synthetic_review


ROOT = Path(__file__).resolve().parents[1]


def setup(tmp_path, post=None):
    runtime = StubRuntime()
    runtime.settings = {"api_key": "QA-FAKE-NEVER-SEND", "model": "qa-substitute",
                        "base_url": "https://example.invalid"}
    runtime._post = Mock(side_effect=post or (lambda _: response()))
    app = create_app(ROOT, tmp_path / "api-data", runtime)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver")
    return app, runtime, client


async def register(client, tmp_path, name):
    source = tmp_path / name
    source.mkdir()
    (source / "main.py").write_text("VALUE=1\n", encoding="utf-8")
    result = await client.post("/api/local-workspaces", json={"path": str(source), "name": name})
    assert result.status_code == 201, result.text
    return source, result.json()


def test_keyless_directory_browsing_and_public_errors_do_not_start_models(tmp_path):
    async def scenario():
        app, runtime, client = setup(tmp_path)
        runtime.settings["api_key"] = ""
        async with client:
            source, workspace = await register(client, tmp_path, "中文 空格")
            prefix = "/api/local-workspaces/" + workspace["id"]
            tree = await client.get(prefix + "/tree")
            assert tree.status_code == 200 and "main.py" in tree.text
            read = await client.get(prefix + "/file", params={"path": "main.py", "start_line": 1, "limit": 1})
            assert read.status_code == 200 and "VALUE=1" in read.json()["content"]
            unsafe = await client.get(prefix + "/file", params={"path": "../private.txt"})
            assert unsafe.status_code in (409, 422)
            missing = await client.post("/api/local-workspaces", json={"path": str(source / "missing")})
            assert missing.status_code in (404, 409, 422)
            blank = await client.post(prefix + "/runs", json={"requirement": " ", "idempotency_key": "qa-empty-001"})
            assert blank.status_code == 422
            blocked = await client.post(prefix + "/runs", json={"requirement": "Fix value", "idempotency_key": "qa-nokey-001"})
            assert blocked.status_code == 409
            assert (await client.get(prefix + "/runs")).json() == []
            assert (source / "main.py").read_text() == "VALUE=1\n"
            runtime._post.assert_not_called()
    asyncio.run(scenario())


def test_shared_capacity_same_workspace_conflict_and_idempotent_replay(tmp_path):
    async def scenario():
        release = threading.Event()

        def post(_):
            assert release.wait(8)
            return response()

        app, runtime, client = setup(tmp_path, post)
        engine = app.state.local_engine
        bodies = [{"requirement": "QA hold request", "idempotency_key": f"qa-capacity-{i:03d}"} for i in range(3)]
        try:
            async with client:
                projects = [await register(client, tmp_path, f"project {i}") for i in range(3)]
                urls = ["/api/local-workspaces/" + project[1]["id"] + "/runs" for project in projects]
                first = await client.post(urls[0], json=bodies[0])
                second = await client.post(urls[1], json=bodies[1])
                rejected = await client.post(urls[2], json=bodies[2])
                assert [first.status_code, second.status_code, rejected.status_code] == [201, 201, 429]
                assert engine.admission is app.state.autonomous_engine.admission
                assert engine.admission.active == 2
                first_id = first.json()["id"]
                assert first.json()["admission"]["run_id"] == first_id
                replay = await client.post(urls[0], json=bodies[0])
                assert replay.status_code == 201 and replay.json()["id"] == first_id
                conflict = await client.post(urls[0], json={**bodies[0], "requirement": "Different requirement"})
                same_workspace = await client.post(urls[0], json={**bodies[0], "idempotency_key": "qa-new-same-workspace"})
                assert conflict.status_code == same_workspace.status_code == 409
                await client.post("/api/local-runs/" + first_id + "/messages", json={"message": "Keep all existing behavior"})
                detail = await client.get("/api/local-runs/" + first_id)
                assert detail.json()["messages"][-1]["message"] == "Keep all existing behavior"
                assert "user_message" in detail.text
                await engine.stop(first_id)
                await engine.stop(second.json()["id"])
                release.set()
                await asyncio.wait_for(asyncio.gather(*engine.tasks.values()), 10)
                assert engine.admission.active == 0 and not engine.leases
                assert len(app.state.local_workspaces.list_runs()) == 2
                assert all((source / "main.py").read_text() == "VALUE=1\n" for source, _ in projects)
        finally:
            release.set()
            await engine.close()
    asyncio.run(scenario())


def test_public_apply_requires_explicit_reviewed_fingerprint_and_replays_receipt(tmp_path):
    async def scenario():
        app, runtime, client = setup(tmp_path)
        async with client:
            source, workspace = await register(client, tmp_path, "apply fixture")
            store = app.state.local_workspaces
            run = store.create_run(workspace["id"], "QA explicit application", idempotency_key="qa-api-apply-001")
            store.change(run["id"], [{"type": "edit", "path": "main.py", "old_text": "VALUE=1", "new_text": "VALUE=2"}])
            fingerprint = prepare_synthetic_review(store, run["id"])
            url = "/api/local-runs/" + run["id"] + "/apply"
            body = {"confirmed": True, "idempotency_key": "qa-explicit-apply"}
            missing = await client.post(url, json=body)
            assert missing.status_code == 422
            assert (source / "main.py").read_text() == "VALUE=1\n"
            body["expected_fingerprint"] = fingerprint
            first = await client.post(url, json=body)
            assert first.status_code == 200, first.text
            assert first.json()["status"] == "applied"
            repeated = await client.post(url, json=body)
            assert repeated.status_code == 200
            assert repeated.json()["application_id"] == first.json()["application_id"]
            assert (source / "main.py").read_text() == "VALUE=2\n"
            runtime._post.assert_not_called()
    asyncio.run(scenario())
