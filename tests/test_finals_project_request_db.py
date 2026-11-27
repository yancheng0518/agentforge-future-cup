"""Project request SQLite transaction and handle ownership checks."""
import asyncio
from contextlib import closing
import gc
from pathlib import Path
import sqlite3
from unittest.mock import AsyncMock

import pytest

from test_finals_admission import project_import, project_input, project_setup, project_url


def test_project_request_database_renames_after_each_lifespan_without_gc(tmp_path):
    async def verify():
        database = tmp_path / "data/projects/requests.sqlite3"
        renamed = database.with_suffix(".rename-probe")
        keep_apps = []
        for _ in range(3):
            app, engine, _ = project_setup(tmp_path)
            app.state.web_recover = AsyncMock()
            app.state.web_close = AsyncMock()
            async with app.router.lifespan_context(app):
                engine.runtime._post.assert_not_called()
                engine.runtime._command.assert_not_called()
            keep_apps.append(app)
            database.rename(renamed)
            renamed.rename(database)
            assert database.is_file() and not renamed.exists()

    gc_was_enabled = gc.isenabled()
    gc.disable()
    try:
        asyncio.run(verify())
    finally:
        if gc_was_enabled:
            gc.enable()


def test_project_request_connections_close_after_commit_or_rollback(tmp_path, monkeypatch):
    database = tmp_path / "data/projects/requests.sqlite3"
    real_connect = sqlite3.connect
    tracked = []

    class TrackedConnection(sqlite3.Connection):
        def __enter__(self):
            self.operations.append(("enter",))
            return super().__enter__()

        def __exit__(self, error_type, error, traceback):
            try:
                return super().__exit__(error_type, error, traceback)
            finally:
                self.operations.append(("exit", error_type, self.in_transaction))

        def close(self):
            self.operations.append(("close", self.in_transaction))
            return super().close()

    def connect(path, *args, **kwargs):
        if Path(path) != database:
            return real_connect(path, *args, **kwargs)
        connection = real_connect(path, *args, factory=TrackedConnection, **kwargs)
        connection.operations = []
        tracked.append((connection, kwargs.get("timeout", 5)))
        return connection

    monkeypatch.setattr("agentforge.projects_api.sqlite3.connect", connect)

    async def verify():
        app, engine, client = project_setup(tmp_path)
        app.state.web_recover = AsyncMock()
        app.state.web_close = AsyncMock()
        app.state.project_runner.execute = AsyncMock(
            return_value={"id": "unit-execution", "status": "succeeded", "test_claim": False})
        async with app.router.lifespan_context(app), client:
            project = await project_import(client)
            url = project_url(project)
            body = project_input(project)
            accepted = await client.post(url, json=body)
            assert accepted.status_code == 201
            replay = await client.post(url, json=body)
            assert replay.status_code == 201 and replay.json()["id"] == accepted.json()["id"]
            conflict = await client.post(url, json={**body, "requirement": "another requirement"})
            assert conflict.status_code == 409
            busy = await client.post(url, json=project_input(project, "project-busy"))
            assert busy.status_code == 409

            execute = f"/api/projects/{project['id']}/execute"
            execute_body = {"revision_id": project["head_revision_id"], "entrypoint": "numbers.py",
                            "args": [], "idempotency_key": "unit-execute-cleanup"}
            first = await client.post(execute, json=execute_body)
            again = await client.post(execute, json=execute_body)
            assert first.status_code == again.status_code == 201
            assert first.json() == again.json()
            assert (await client.post(execute, json={**execute_body, "args": ["changed"]})).status_code == 409
            app.state.project_runner.execute.assert_awaited_once()

            with closing(real_connect(database)) as db, db:
                db.execute("""CREATE TRIGGER reject_execution
                    BEFORE INSERT ON execution_requests WHEN NEW.key='unit-transaction-abort'
                    BEGIN SELECT RAISE(ABORT, 'Injected transaction denial'); END""")
            with pytest.raises(sqlite3.IntegrityError, match="Injected transaction denial"):
                await client.post(execute, json={**execute_body, "idempotency_key": "unit-transaction-abort"})
            with closing(real_connect(database)) as db:
                assert db.execute("SELECT COUNT(*) FROM execution_requests").fetchone()[0] == 1
            engine.runtime._post.assert_not_called()
            engine.runtime._command.assert_not_called()

    asyncio.run(verify())
    assert {timeout for _, timeout in tracked} == {5, 15}
    assert {sqlite3.IntegrityError, None} <= {connection.operations[1][1] for connection, _ in tracked}
    for connection, _ in tracked:
        assert connection.operations == [("enter",), ("exit", connection.operations[1][1], False), ("close", False)]
        with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
            connection.execute("SELECT 1")
