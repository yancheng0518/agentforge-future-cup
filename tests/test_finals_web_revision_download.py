"""Web revision exports use frozen source and depend on no running sandbox."""
import asyncio
import hashlib
import io
import json
from pathlib import Path
from unittest.mock import AsyncMock
import zipfile

import pytest

from test_finals_admission import project_import, project_input, project_setup, project_url
from test_web_api import DEPENDENCY, FILES
from test_web_dependencies import wheel
from agentforge.autonomous_model import canonical_sha256
from agentforge.web_dependencies import SCHEMA


LOCK = b"flask==3.1.0 --hash=sha256:fixture\r\n"


def dependencies(root):
    frozen = {"schema": SCHEMA, "requirements": ["flask==3.1.0"], "base_image_id": "sha256:" + "c" * 64}
    identity = canonical_sha256(frozen)
    bundle = root / "web/dependencies/bundles" / identity
    wheels = bundle / "wheels"
    wheels.mkdir(parents=True)
    package = wheels / "flask-3.1.0-py3-none-any.whl"
    wheel(package, "Flask", "3.1.0")
    manifest = {**frozen, "dependency_id": identity, "image_id": DEPENDENCY["image_id"],
                "lock_sha256": hashlib.sha256(LOCK).hexdigest(),
                "wheels": [{"file": package.name, "bytes": package.stat().st_size,
                            "sha256": hashlib.sha256(package.read_bytes()).hexdigest()}]}
    lock = bundle / "requirements.lock"
    lock.write_bytes(LOCK)
    (bundle / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return identity, lock, manifest


async def web_project(client, identity):
    response = await client.post("/api/projects/import", json={
        "name": "Frozen Web", "files": FILES, "acceptance": "Frozen illustrative acceptance.",
        "web": {"dependency_id": identity, "entrypoint": "app.py"}})
    assert response.status_code == 201, response.text
    return response.json()


@pytest.mark.parametrize("condition", ["complete", "missing", "damaged", "different", "read_error"])
def test_web_download_includes_only_lock_matching_frozen_revision(tmp_path, monkeypatch, condition):
    async def scenario():
        app, engine, client = project_setup(tmp_path)
        dependency, lock, manifest = dependencies(tmp_path / "data")
        app.state.web_previews.start = AsyncMock(side_effect=AssertionError("No candidate container allowed"))
        async with app.router.lifespan_context(app), client:
            project = await web_project(client, dependency)
            url = f"/api/projects/{project['id']}/revisions/{project['head_revision_id']}"
            revision = (await client.get(url)).json()
            if condition == "missing":
                lock.unlink()
            elif condition in ("damaged", "different"):
                replacement = b"flask==3.1.0 --hash=sha256:different-fixture\n"
                lock.write_bytes(replacement)
                if condition == "different":
                    (lock.parent / "manifest.json").write_text(json.dumps({
                        **manifest, "lock_sha256": hashlib.sha256(replacement).hexdigest()}), encoding="utf-8")
                    assert app.state.web_dependencies.resolve(dependency)["lock_sha256"] != revision["web"]["lock_sha256"]
            elif condition == "read_error":
                original = Path.read_bytes
                reads = 0

                def disrupted(path):
                    nonlocal reads
                    if path == lock:
                        reads += 1
                        if reads == 2:
                            raise PermissionError(13, "Synthetic error during export read")
                    return original(path)

                monkeypatch.setattr(Path, "read_bytes", disrupted)

            download = await client.get(url + "/download")
            assert download.status_code == 200 and download.headers["content-type"] == "application/zip"
            assert f'project-{project["id"]}-v1.zip' in download.headers["content-disposition"]
            with zipfile.ZipFile(io.BytesIO(download.content)) as archive:
                source = {path: archive.read(path).decode("utf-8") for path in revision["files"]}
                assert source == FILES
                assert canonical_sha256(source) == revision["source_sha256"]
                manifest_in_zip = json.loads(archive.read("PROJECT_REVISION.json"))
                assert manifest_in_zip == {key: value for key, value in revision.items() if key != "files"}
                guidance = archive.read("RUNNING.txt").decode("utf-8")
                if condition == "complete":
                    assert archive.read("requirements.lock") == LOCK
                    assert archive.read("requirements.txt") == b"flask==3.1.0\n"
                    assert "PORT=8080" in guidance
                else:
                    assert "requirements.lock" not in archive.namelist()
                    assert "requirements.txt" not in archive.namelist()
                    assert "仅供源码检查" in guidance and "不能直接运行或完整复现" in guidance
                assert "PROJECT_REVISION.json" in guidance
            assert (await client.get(url)).json() == revision
            if condition in ("missing", "damaged", "different"):
                preview = await client.post(f"/api/projects/{project['id']}/preview", json={
                    "revision_id": project["head_revision_id"], "idempotency_key": "frozen-preview-test"})
                assert preview.status_code == 201 and preview.json()["status"] == "failed"
                assert preview.json()["container_invoked"] is False
                continued = await client.post(project_url(project), json=project_input(project))
                assert continued.status_code == 409
                app.state.web_previews.start.assert_not_called()
                engine.start.assert_not_called()
            if condition == "read_error":
                assert reads == 2
            engine.runtime._post.assert_not_called()
            engine.runtime._command.assert_not_called()
    asyncio.run(scenario())


def test_python_download_and_nonowned_revision_404_remain_unchanged(tmp_path):
    async def scenario():
        app, engine, client = project_setup(tmp_path)
        async with app.router.lifespan_context(app), client:
            first = await project_import(client)
            second = await project_import(client)
            base = f"/api/projects/{first['id']}/revisions/"
            assert (await client.get(base + second["head_revision_id"] + "/download")).status_code == 404
            assert (await client.get(base + "absent-revision/download")).status_code == 404
            response = await client.get(base + first["head_revision_id"] + "/download")
            assert response.status_code == 200
            with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
                assert set(archive.namelist()) == {"numbers.py", "PROJECT_REVISION.json", "RUNNING.txt"}
                assert "标准库 Python" in archive.read("RUNNING.txt").decode("utf-8")
            engine.runtime._post.assert_not_called()
            engine.runtime._command.assert_not_called()
    asyncio.run(scenario())
