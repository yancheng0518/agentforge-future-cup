"""Web request registry closure with an independent SQLite and ASGI fixture."""
import asyncio
from contextlib import closing
import gc
from pathlib import Path
import sqlite3
from unittest.mock import AsyncMock, Mock

import pytest

from test_web_api import DEPENDENCY, fake_previews, imported, setup


def test_both_request_databases_rename_after_web_lifespan_without_gc(tmp_path):
    async def scenario():
        roots = [tmp_path / "data" / name / "requests.sqlite3" for name in ("web", "projects")]
        keep_apps = []
        for _ in range(3):
            app, engine, _ = setup(tmp_path)
            async with app.router.lifespan_context(app):
                pass
            keep_apps.append(app)
            for database in roots:
                target = database.with_suffix(".rename-probe")
                database.rename(target)
                target.rename(database)
                assert database.is_file() and not target.exists()
            engine.runtime._post.assert_not_called()
            engine.runtime._command.assert_not_called()

    gc_was_enabled = gc.isenabled()
    gc.disable()
    try:
        asyncio.run(scenario())
    finally:
        if gc_was_enabled:
            gc.enable()


def test_web_dependencies_and_previews_close_after_commit_or_rollback(tmp_path, monkeypatch):
    database = tmp_path / "data/web/requests.sqlite3"
    original_connect = sqlite3.connect
    tracked = []

    class TrackedConnection(sqlite3.Connection):
        def __enter__(self):
            self.calls.append(("enter",))
            return super().__enter__()

        def __exit__(self, error_type, error, traceback):
            try:
                return super().__exit__(error_type, error, traceback)
            finally:
                self.calls.append(("exit", error_type, self.in_transaction))

        def close(self):
            self.calls.append(("close", self.in_transaction))
            return super().close()

    def connect(path, *args, **kwargs):
        if Path(path) != database:
            return original_connect(path, *args, **kwargs)
        record = original_connect(path, *args, factory=TrackedConnection, **kwargs)
        record.calls = []
        tracked.append(record)
        return record

    monkeypatch.setattr("agentforge.web_api.sqlite3.connect", connect)

    async def scenario():
        app, engine, client = setup(tmp_path)
        fake_previews(app)
        prepare = AsyncMock(return_value=DEPENDENCY)
        app.state.web_dependencies.prepare = prepare
        async with app.router.lifespan_context(app), client:
            request = {"requirements": "Flask==3.1.0", "idempotency_key": "unit-dependency-db-close"}
            url = "/api/web/dependencies/prepare"
            first, second = await asyncio.gather(*(client.post(url, json=request) for _ in range(2)))
            assert first.status_code == second.status_code == 202
            identity = first.json()["id"]
            assert second.json()["id"] == identity
            completed = await client.get(f"/api/web/dependencies/jobs/{identity}")
            assert completed.json()["status"] == "succeeded"
            prepare.assert_awaited_once()
            assert (await client.post(url, json={**request, "requirements": "Flask==3.1.1"})).status_code == 409

            project = await imported(client)
            preview = f"/api/projects/{project['id']}/preview"
            body = {"idempotency_key": "unit-preview-db-close", "revision_id": project["head_revision_id"]}
            key = project["id"] + ":" + body["idempotency_key"]
            # The preview outcome is inserted first, then the intent is linked.
            with closing(original_connect(database)) as db, db:
                db.execute("""CREATE TRIGGER reject_intent_link
                    BEFORE UPDATE OF preview_id ON preview_requests
                    BEGIN SELECT RAISE(ABORT, 'Injected after outcome insert'); END""")
            with pytest.raises(sqlite3.IntegrityError, match="after outcome insert"):
                await client.post(preview, json=body)
            with closing(original_connect(database)) as db, db:
                assert db.execute("SELECT preview_id FROM preview_requests WHERE key=?", (key,)).fetchone() == (None,)
                assert db.execute("SELECT COUNT(*) FROM preview_outcomes").fetchone() == (0,)
                db.execute("DROP TRIGGER reject_intent_link")

            evidence_root = tmp_path / "data/web/preview-request-evidence"
            (outcome,) = evidence_root.glob("*/outcome.json")
            preserved = outcome.read_bytes()
            await app.state.web_recover()
            assert outcome.read_bytes() == preserved
            first, second = await asyncio.gather(*(client.post(preview, json=body) for _ in range(2)))
            assert first.status_code == second.status_code == 201 and first.json() == second.json()
            app.state.web_previews.start.assert_awaited_once()
            preview_id = first.json()["id"]
            app.state.web_previews.get = Mock(return_value=None)
            fallback = await client.get(f"/api/web/previews/{preview_id}")
            assert fallback.json()["status"] == "interrupted"
            history = await client.get("/api/web/previews")
            assert any(record["id"] == preview_id for record in history.json())
            engine.runtime._post.assert_not_called()

    asyncio.run(scenario())
    exit_types = {record.calls[1][1] for record in tracked}
    assert {sqlite3.IntegrityError, None} <= exit_types
    for record in tracked:
        assert record.calls == [("enter",), ("exit", record.calls[1][1], False), ("close", False)]
        with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
            record.execute("SELECT 1")
