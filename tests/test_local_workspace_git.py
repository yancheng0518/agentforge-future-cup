"""Independent Git metadata and bounded single-file diff acceptance."""
from __future__ import annotations

from pathlib import Path
import asyncio
import hashlib
import os
import subprocess

import pytest

from agentforge.local_workspace import LocalWorkspaceStore, WorkspaceError
from test_local_workspace_api import setup as api_setup


def git(source, *args):
    result = subprocess.run(["git", "--no-optional-locks", "-c", "core.fsmonitor=false", "-c",
                             "core.quotepath=false", "-C", str(source), *args],
                            capture_output=True, encoding="utf-8", errors="replace", timeout=15)
    assert result.returncode == 0, result.stderr
    return result.stdout


def repository(tmp_path):
    source = tmp_path / "中文 Git project"
    source.mkdir()
    (source / "large.txt").write_text("".join(f"old-{i:04d}:" + "旧内容" * 25 + "\n" for i in range(600)), encoding="utf-8")
    for index in range(42):
        file = source / "src" / f"unit {index:02d}.txt"
        file.parent.mkdir(exist_ok=True)
        file.write_text("old body " + str(index) + "x" * 7000 + "\n", encoding="utf-8")
    (source / ".env").write_text("QA_FAKE_ONLY=private baseline\n", encoding="utf-8")
    dep = source / "node_modules" / "dependency.js"
    dep.parent.mkdir()
    dep.write_text("// QA private dependency baseline\n", encoding="utf-8")
    git(source, "init", "--quiet")
    git(source, "add", ".")
    git(source, "-c", "user.name=QA Fixture", "-c", "user.email=qa@example.invalid", "commit", "--quiet", "-m", "frozen fixture")
    return source


def test_large_dirty_git_status_contains_metadata_only_and_diff_pages_reconstruct_exactly(tmp_path):
    source = repository(tmp_path)
    marker = "DIRTY-CONTENT-MUST-NOT-BE-IN-STATUS"
    (source / "large.txt").write_text("".join(f"new-{i:04d}:{marker}:" + "新内容" * 25 + "\n" for i in range(600)), encoding="utf-8")
    git(source, "add", "large.txt")  # Diff must include staged and later unstaged content.
    with (source / "large.txt").open("a", encoding="utf-8") as stream:
        stream.write("UNSTAGED-END-边界\n")
    for index in range(42):
        (source / "src" / f"unit {index:02d}.txt").write_text(marker + str(index) + "y" * 7500 + "\n", encoding="utf-8")
    (source / ".env").write_text("QA_FAKE_ONLY=PRIVATE_CHANGED_SECRET_BODY\n", encoding="utf-8")
    store = LocalWorkspaceStore(tmp_path / "data")
    workspace = store.register(str(source))
    status = store.git_status(workspace["id"])
    assert status["kind"] == "git" and status["diff"] == "" and status["metadata_only"] is True
    assert "large.txt" in str(status)
    assert marker not in str(status) and "PRIVATE_CHANGED_SECRET_BODY" not in str(status)
    expected = git(source, "diff", "--no-ext-diff", "--no-textconv", "HEAD", "--", "large.txt")
    assert len(expected.encode("utf-8")) > 200000
    cursor, pages = 0, []
    for _ in range(100):
        result = store.git_diff(workspace["id"], "large.txt", cursor=cursor, limit=12000)
        assert result["path"] == "large.txt" and result["source"] == "original_git"
        assert result["base"] == "HEAD" and result["start_cursor"] == cursor
        assert len(result["diff"].encode("utf-8")) <= 16000
        assert result["end_cursor"] == cursor + len(result["diff"])
        assert result["diff_sha256"] == hashlib.sha256(expected.encode("utf-8")).hexdigest()
        pages.append(result["diff"])
        if result["next_cursor"] is None:
            assert result["truncated"] is False
            break
        assert result["truncated"] is True and result["next_cursor"] > cursor
        cursor = result["next_cursor"]
    else:
        pytest.fail("Git diff paging never completed")
    assert len(pages) > 2 and "".join(pages) == expected
    assert marker in "".join(pages)
    assert "UNSTAGED-END-边界" in "".join(pages)
    assert "PRIVATE_CHANGED_SECRET_BODY" not in "".join(pages)


@pytest.mark.parametrize("path", ["../outside.txt", "/outside.txt", "C:/outside.txt", ".env", "node_modules/dependency.js"])
def test_git_diff_rejects_escaping_or_excluded_paths_without_reading_them(tmp_path, path):
    source = repository(tmp_path)
    outside = tmp_path / "outside.txt"
    outside.write_text("OUTSIDE-PRIVATE-BODY", encoding="utf-8")
    store = LocalWorkspaceStore(tmp_path / "data")
    workspace = store.register(str(source))
    with pytest.raises(WorkspaceError) as error:
        store.git_diff(workspace["id"], path)
    assert 400 <= error.value.status < 500
    assert "OUTSIDE-PRIVATE-BODY" not in str(error.value)
    assert outside.read_text() == "OUTSIDE-PRIVATE-BODY"


def test_git_diff_non_git_and_invalid_paging_have_explicit_errors(tmp_path):
    empty = tmp_path / "not git"
    empty.mkdir()
    (empty / "file.txt").write_text("hello\n", encoding="utf-8")
    store = LocalWorkspaceStore(tmp_path / "data")
    plain = store.register(str(empty))
    with pytest.raises(WorkspaceError) as error:
        store.git_diff(plain["id"], "file.txt")
    assert error.value.status == 409
    source = repository(tmp_path)
    workspace = store.register(str(source))
    for arguments in ({"cursor": -1}, {"cursor": True}, {"limit": 0}, {"limit": True}):
        with pytest.raises(WorkspaceError):
            store.git_diff(workspace["id"], "large.txt", **arguments)


def test_git_metadata_utf8_budget_is_explicit_for_many_untracked_long_names(tmp_path):
    source = repository(tmp_path)
    git(source, "config", "core.longpaths", "true")
    marker = "UNTRACKED_BODY_NEVER_IN_METADATA"
    for index in range(150):
        (source / ("文件_" + "x" * 145 + f"_{index:03d}.txt")).write_text(marker, encoding="utf-8")
    store = LocalWorkspaceStore(tmp_path / "data")
    workspace = store.register(str(source))
    metadata = store.git_status(workspace["id"])
    assert metadata["metadata_only"] is True and metadata["diff"] == ""
    assert metadata["truncated"] is True and metadata["status_bytes_total"] > 16000
    assert len(metadata["status"].encode("utf-8")) <= 16000
    assert marker not in str(metadata)


def test_git_diff_rejects_a_junction_or_symlink_target(tmp_path):
    source = repository(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("OUTSIDE-LINKED-GIT-CONTENT", encoding="utf-8")
    link = source / "external"
    if os.name == "nt":
        made = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(outside)],
                              capture_output=True, encoding="utf-8", errors="replace")
        assert made.returncode == 0, made.stderr
    else:
        link.symlink_to(outside, target_is_directory=True)
    store = LocalWorkspaceStore(tmp_path / "data")
    workspace = store.register(str(source))
    with pytest.raises(WorkspaceError) as error:
        store.git_diff(workspace["id"], "external/secret.txt")
    assert 400 <= error.value.status < 500
    assert "OUTSIDE-LINKED-GIT-CONTENT" not in str(error.value)


def test_public_git_diff_maps_offset_to_bounded_single_path_pages(tmp_path):
    async def scenario():
        source = repository(tmp_path)
        (source / "large.txt").write_text("API-DIFF-CONTENT-中文\n" * 3000, encoding="utf-8")
        expected = git(source, "diff", "--no-ext-diff", "--no-textconv", "HEAD", "--", "large.txt")
        app, runtime, client = api_setup(tmp_path)
        async with client:
            registered = await client.post("/api/local-workspaces", json={"path": str(source)})
            assert registered.status_code == 201
            prefix = "/api/local-workspaces/" + registered.json()["id"]
            metadata = await client.get(prefix + "/git")
            assert metadata.status_code == 200 and metadata.json()["diff"] == ""
            first = await client.get(prefix + "/git-diff", params={"path": "large.txt", "offset": 0, "limit": 12000})
            assert first.status_code == 200
            first = first.json()
            second = await client.get(prefix + "/git-diff", params={"path": "large.txt", "offset": first["next_cursor"], "limit": 12000})
            assert second.status_code == 200
            second = second.json()
            assert first["diff"] + second["diff"] == expected[:second["end_cursor"]]
            assert len(first["diff"].encode("utf-8")) <= 16000
            rejected = await client.get(prefix + "/git-diff", params={"path": "../outside.txt"})
            assert rejected.status_code in (409, 422)
            runtime._post.assert_not_called()
    asyncio.run(scenario())
