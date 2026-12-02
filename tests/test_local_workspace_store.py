"""Independent real-filesystem acceptance; no model calls or candidate execution.

The application-gate fixtures below are explicit synthetic receipts. They test
write-back safety only, and must never be reported as live project acceptance.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import subprocess
import sys

import pytest

import agentforge.local_workspace as workspace_module
from agentforge.local_workspace import LocalWorkspaceStore, WorkspaceError


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def make_store(tmp_path):
    source = tmp_path / "中文 项目"
    source.mkdir()
    store = LocalWorkspaceStore(tmp_path / "isolated-data")
    return store, source


def write(path: Path, content: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="")


def source_files(root: Path):
    return {path.relative_to(root).as_posix(): path.read_bytes()
            for path in root.rglob("*") if path.is_file()}


def candidate(run):
    return Path(run["candidate_path"])


def prepare_synthetic_review(store, run_id):
    """Mark an explicit substitute gate, never actual project test evidence."""
    fingerprint = store.diff(run_id)["fingerprint"]
    store.update_run(run_id, status="needs_review", verified_fingerprint=fingerprint,
                     commands=[{"status": "passed", "exit_code": 0, "candidate_fingerprint": fingerprint,
                                "source": "QA synthetic gate; NOT EXECUTED"}],
                     review={"passed": True, "fingerprint": fingerprint, "source": "QA synthetic review"})
    return fingerprint


def apply(store, run_id, fingerprint, key="qa-apply-001"):
    return store.apply(run_id, confirmed=True, expected_fingerprint=fingerprint,
                       idempotency_key=key)


def test_empty_and_non_git_registration_is_persistent_and_read_only(tmp_path):
    store, source = make_store(tmp_path)
    empty = store.register(str(source), name="空目录")
    assert empty["id"]
    assert store.tree(empty["id"])["entries"] == []
    assert source_files(source) == {}
    write(source / "main.py", "print('hello')\n")
    assert "hello" in store.read_file(empty["id"], "main.py")["content"]
    reopened = LocalWorkspaceStore(tmp_path / "isolated-data")
    assert reopened.get_workspace(empty["id"])["id"] == empty["id"]
    assert empty["id"] in {item["id"] for item in reopened.list_workspaces()}


def test_large_project_search_and_line_reads_do_not_use_snapshot_limits(tmp_path):
    store, source = make_store(tmp_path)
    for index in range(40):
        write(source / "模块" / f"part_{index:02d}.py", "# padding " + "x" * 7000 + "\n")
    write(source / "big.py", "# begin\n" + "# long padding " + "x" * 80000 +
          "\ndef needle_function():\n    return 'TARGET-ONLY-THIS-LINE'\n# end\n")
    original = source_files(source)
    assert len(original) > 32 and sum(map(len, original.values())) > 256 * 1024
    workspace = store.register(str(source))
    result = store.read_file(workspace["id"], "big.py", start_line=3, end_line=4)
    assert "needle_function" in result["content"]
    assert "TARGET-ONLY-THIS-LINE" in result["content"]
    assert "padding" not in result["content"]
    assert len(result["content"].encode()) < 1000
    assert result["sha256"] == digest(source / "big.py")
    assert result["truncated"] is True
    found = store.search(workspace["id"], "TARGET-ONLY-THIS-LINE")
    assert "big.py" in str(found)
    assert "part_39.py" not in str(found)
    run = store.create_run(workspace["id"], "Change only the target function.",
                           idempotency_key="qa-large-001")
    assert len(run["baseline_manifest"]) == 41
    assert source_files(candidate(run)) == original
    assert source_files(source) == original


def test_git_dirty_and_untracked_content_are_the_candidate_baseline(tmp_path):
    store, source = make_store(tmp_path)
    write(source / "main.py", "VALUE = 'HEAD'\n")
    write(source / ".gitignore", "ignored-cache/\n")
    subprocess.run(["git", "init", "--quiet", str(source)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(source), "add", "main.py", ".gitignore"], check=True,
                   capture_output=True)
    subprocess.run(["git", "-C", str(source), "-c", "user.name=QA Fixture",
                    "-c", "user.email=qa@example.invalid", "commit", "--quiet", "-m", "fixture"],
                   check=True, capture_output=True)
    write(source / "main.py", "VALUE = 'UNCOMMITTED'\n")
    write(source / "new module.py", "UNTRACKED = True\n")
    write(source / "ignored-cache" / "cache.txt", "excluded dependency cache")
    workspace = store.register(str(source))
    run = store.create_run(workspace["id"], "Preserve user work", idempotency_key="qa-git-001")
    copied = source_files(candidate(run))
    assert copied["main.py"] == (source / "main.py").read_bytes()
    assert copied["new module.py"] == (source / "new module.py").read_bytes()
    assert not any(path.startswith(".git/") for path in copied)
    assert "ignored-cache/cache.txt" not in copied
    assert "UNCOMMITTED" in str(store.git_status(workspace["id"])) or "main.py" in str(
        store.git_status(workspace["id"]))


@pytest.mark.parametrize("bad_path", ["../outside.txt", "/outside.txt", "C:/outside.txt", "..\\outside.txt"])
def test_tools_reject_path_escape_without_disclosing_outside_content(tmp_path, bad_path):
    store, source = make_store(tmp_path)
    write(tmp_path / "outside.txt", "PRIVATE-OUTSIDE-ROOT")
    workspace = store.register(str(source))
    with pytest.raises(WorkspaceError) as error:
        store.read_file(workspace["id"], bad_path)
    assert 400 <= error.value.status < 500
    assert "PRIVATE-OUTSIDE-ROOT" not in str(error.value)
    assert (tmp_path / "outside.txt").read_text() == "PRIVATE-OUTSIDE-ROOT"


def test_link_escape_and_loop_are_not_traversed(tmp_path):
    store, source = make_store(tmp_path)
    outside = tmp_path / "outside"
    write(outside / "secret.txt", "LINK-OUTSIDE-SECRET")
    link = source / "external"
    if os.name == "nt":
        created = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(outside)],
                                 capture_output=True, text=True, encoding="utf-8", errors="replace")
        assert created.returncode == 0, created.stdout + created.stderr
        loop = subprocess.run(["cmd", "/c", "mklink", "/J", str(source / "loop"), str(source)],
                              capture_output=True, text=True, encoding="utf-8", errors="replace")
        assert loop.returncode == 0, loop.stdout + loop.stderr
    else:
        link.symlink_to(outside, target_is_directory=True)
        (source / "loop").symlink_to(source, target_is_directory=True)
    workspace = store.register(str(source))
    assert "LINK-OUTSIDE-SECRET" not in str(store.search(workspace["id"], "LINK-OUTSIDE-SECRET"))
    with pytest.raises(WorkspaceError):
        store.read_file(workspace["id"], "external/secret.txt")
    run = store.create_run(workspace["id"], "Inspect linked project", idempotency_key="qa-link-001")
    assert not any(path.startswith(("external/", "loop/")) for path in run["baseline_manifest"])


def test_candidate_preserves_binary_encoding_and_unmodified_bytes(tmp_path):
    store, source = make_store(tmp_path)
    binary = bytes(range(256)) * 5
    encoded = "名称=宠物社区\r\n".encode("gb18030")
    (source / "asset.bin").write_bytes(binary)
    (source / "legacy.txt").write_bytes(encoded)
    write(source / "main.py", "VALUE = 1\r\n")
    before = source_files(source)
    workspace = store.register(str(source))
    run = store.create_run(workspace["id"], "Update Python only", idempotency_key="qa-bytes-001")
    store.change(run["id"], [{"type": "edit", "path": "main.py", "old_text": "VALUE = 1",
                              "new_text": "VALUE = 2", "expected_sha256": digest(source / "main.py")}],
                 agent_id="qa-worker", task_id="qa-task")
    assert (candidate(run) / "asset.bin").read_bytes() == binary
    assert (candidate(run) / "legacy.txt").read_bytes() == encoded
    assert source_files(source) == before
    assert "VALUE = 2" in (candidate(run) / "main.py").read_text()
    assert "main.py" in str(store.diff(run["id"]))


def test_stale_patch_is_rejected_and_candidate_is_unchanged(tmp_path):
    store, source = make_store(tmp_path)
    write(source / "main.py", "VALUE = 1\n")
    workspace = store.register(str(source))
    run = store.create_run(workspace["id"], "Change value", idempotency_key="qa-patch-001")
    before = source_files(candidate(run))
    with pytest.raises(WorkspaceError):
        store.change(run["id"], [{"type": "edit", "path": "main.py", "old_text": "NOT PRESENT",
                                  "new_text": "VALUE = 2"}])
    assert source_files(candidate(run)) == before
    with pytest.raises(WorkspaceError):
        store.change(run["id"], [{"type": "edit", "path": "main.py", "old_text": "VALUE = 1",
                                  "new_text": "VALUE = 2", "expected_sha256": "0" * 64}])
    assert source_files(candidate(run)) == before


def test_review_gate_and_user_source_conflict_prevent_write_back(tmp_path):
    store, source = make_store(tmp_path)
    write(source / "main.py", "VALUE = 1\n")
    workspace = store.register(str(source))
    run = store.create_run(workspace["id"], "Change value", idempotency_key="qa-conflict-001")
    store.change(run["id"], [{"type": "edit", "path": "main.py", "old_text": "VALUE = 1",
                              "new_text": "VALUE = 2"}])
    fingerprint = store.diff(run["id"])["fingerprint"]
    with pytest.raises(WorkspaceError):
        apply(store, run["id"], fingerprint)
    assert (source / "main.py").read_text() == "VALUE = 1\n"
    fingerprint = prepare_synthetic_review(store, run["id"])
    write(source / "main.py", "VALUE = 'USER EDIT DURING RUN'\n")
    with pytest.raises(WorkspaceError) as error:
        apply(store, run["id"], fingerprint)
    assert error.value.status == 409
    assert "USER EDIT DURING RUN" in (source / "main.py").read_text()
    assert "VALUE = 2" in (candidate(run) / "main.py").read_text()


def test_create_delete_rename_apply_and_replay_are_idempotent(tmp_path):
    store, source = make_store(tmp_path)
    write(source / "old.py", "OLD = True\n")
    write(source / "delete.py", "DELETE = True\n")
    write(source / "untouched.txt", "KEEP\r\n")
    untouched = (source / "untouched.txt").read_bytes()
    workspace = store.register(str(source))
    run = store.create_run(workspace["id"], "Rename and create", idempotency_key="qa-ops-001")
    store.change(run["id"], [{"type": "rename", "path": "old.py", "new_path": "pkg/new.py"},
                              {"type": "delete", "path": "delete.py"},
                              {"type": "create", "path": "created.py", "content": "CREATED = True\n"}],
                 agent_id="qa-worker", task_id="qa-task")
    fingerprint = prepare_synthetic_review(store, run["id"])
    first = apply(store, run["id"], fingerprint)
    assert first["status"] == "applied"
    actual = source_files(source)
    assert not {"old.py", "delete.py"} & set(actual)
    assert actual["pkg/new.py"] == b"OLD = True\n"
    assert actual["created.py"] == b"CREATED = True\n"
    assert actual["untouched.txt"] == untouched
    reopened = LocalWorkspaceStore(tmp_path / "isolated-data")
    repeated = apply(reopened, run["id"], fingerprint)
    assert repeated["status"] == "applied"
    assert repeated["application_id"] == first["application_id"]
    assert source_files(source) == actual


def test_partial_write_failure_does_not_claim_success_and_is_recoverable(tmp_path, monkeypatch):
    store, source = make_store(tmp_path)
    write(source / "a.py", "A = 1\n")
    write(source / "b.py", "B = 1\n")
    before = source_files(source)
    workspace = store.register(str(source))
    run = store.create_run(workspace["id"], "Change two files", idempotency_key="qa-partial-001")
    store.change(run["id"], [{"type": "edit", "path": "a.py", "old_text": "1", "new_text": "2"},
                              {"type": "edit", "path": "b.py", "old_text": "1", "new_text": "2"}])
    fingerprint = prepare_synthetic_review(store, run["id"])
    real_write = workspace_module._atomic_write
    source_writes = 0

    def fail_second_source_write(path, data, mode=None):
        nonlocal source_writes
        if Path(path).is_relative_to(source):
            source_writes += 1
            if source_writes == 2:
                raise OSError("QA injected second source write failure")
        return real_write(path, data, mode)

    monkeypatch.setattr(workspace_module, "_atomic_write", fail_second_source_write)
    with pytest.raises((WorkspaceError, OSError)):
        apply(store, run["id"], fingerprint)
    assert store.get_run(run["id"])["status"] != "applied"
    monkeypatch.setattr(workspace_module, "_atomic_write", real_write)
    reopened = LocalWorkspaceStore(tmp_path / "isolated-data")
    reopened.recover()
    assert source_files(source) == before
    # A rolled-back application must remain safely retryable using its intent.
    result = apply(reopened, run["id"], fingerprint)
    assert result["status"] == "applied"
    assert (source / "a.py").read_text() == "A = 2\n"
    assert (source / "b.py").read_text() == "B = 2\n"


def test_old_test_receipt_is_rejected_but_current_pass_preserves_failure_history(tmp_path):
    store, source = make_store(tmp_path)
    write(source / "main.py", "VALUE = 1\n")
    workspace = store.register(str(source))
    run = store.create_run(workspace["id"], "Change value", idempotency_key="qa-receipt-001")
    old_fingerprint = store.diff(run["id"])["fingerprint"]
    store.change(run["id"], [{"type": "edit", "path": "main.py", "old_text": "VALUE = 1",
                              "new_text": "VALUE = 2"}])
    fingerprint = prepare_synthetic_review(store, run["id"])
    history = [{"status": "passed", "exit_code": 0, "candidate_fingerprint": old_fingerprint,
                "source": "QA old candidate substitute; NOT EXECUTED"}]
    store.update_run(run["id"], commands=history)
    with pytest.raises(WorkspaceError):
        apply(store, run["id"], fingerprint)
    history += [{"status": "failed", "exit_code": 1, "candidate_fingerprint": old_fingerprint,
                 "source": "QA historical failure substitute; NOT EXECUTED"},
                {"status": "passed", "exit_code": 0, "candidate_fingerprint": fingerprint,
                 "source": "QA current candidate substitute; NOT EXECUTED"}]
    store.update_run(run["id"], commands=history)
    assert apply(store, run["id"], fingerprint)["status"] == "applied"
    assert store.get_run(run["id"])["commands"] == history


def test_source_directory_moved_and_rules_updates_have_explicit_results(tmp_path):
    store, source = make_store(tmp_path)
    write(source / "main.py", "VALUE=1\n")
    write(source / "node_modules" / "dependency.js", "DEPENDENCY BODY\n")
    workspace = store.register(str(source))
    assert "DEPENDENCY BODY" not in str(store.search(workspace["id"], "DEPENDENCY BODY"))
    changed = store.update_rules(workspace["id"], [])
    assert changed["id"] == workspace["id"]
    assert "DEPENDENCY BODY" in str(store.search(workspace["id"], "DEPENDENCY BODY"))
    moved = source.with_name("已移动目录")
    source.rename(moved)
    with pytest.raises(WorkspaceError) as error:
        store.tree(workspace["id"])
    assert error.value.status in (404, 409)
    assert (moved / "main.py").read_text() == "VALUE=1\n"


@pytest.mark.parametrize("user_edits_after_crash", [False, True])
def test_hard_exit_between_source_replace_and_journal_update_is_recoverable(tmp_path, user_edits_after_crash):
    store, source = make_store(tmp_path)
    write(source / "a.py", "A=1\n")
    write(source / "b.py", "B=1\n")
    before = source_files(source)
    workspace = store.register(str(source))
    run = store.create_run(workspace["id"], "Hard-exit QA", idempotency_key="qa-hard-exit-001")
    store.change(run["id"], [{"type": "edit", "path": "a.py", "old_text": "1", "new_text": "2"},
                              {"type": "edit", "path": "b.py", "old_text": "1", "new_text": "2"}])
    fingerprint = prepare_synthetic_review(store, run["id"])
    script = """import os,sys
from pathlib import Path
import agentforge.local_workspace as m
store=m.LocalWorkspaceStore(sys.argv[1])
root=Path(sys.argv[2])
real=m._atomic_write
def exit_after_source_replace(path,data,mode=None):
    result=real(path,data,mode)
    if Path(path).is_relative_to(root):
        os._exit(81)
    return result
m._atomic_write=exit_after_source_replace
store.apply(sys.argv[3],True,sys.argv[4],'qa-hard-exit-apply')
raise AssertionError('expected hard exit')
"""
    env = os.environ.copy()
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "backend")
    crashed = subprocess.run([sys.executable, "-c", script, str(tmp_path / "isolated-data"),
                              str(source), run["id"], fingerprint], env=env, capture_output=True,
                             encoding="utf-8", errors="replace", timeout=20)
    assert crashed.returncode == 81, (crashed.stdout, crashed.stderr)
    assert (source / "a.py").read_text() == "A=2\n"
    if user_edits_after_crash:
        write(source / "a.py", "A='USER EDIT AFTER CRASH'\n")
    reopened = LocalWorkspaceStore(tmp_path / "isolated-data")
    reopened.recover()
    recovered = reopened.get_run(run["id"])
    if user_edits_after_crash:
        assert "USER EDIT AFTER CRASH" in (source / "a.py").read_text()
        assert recovered["application"]["state"] == "needs_recovery"
        with pytest.raises(WorkspaceError):
            apply(reopened, run["id"], fingerprint, key="qa-hard-exit-apply")
    else:
        assert source_files(source) == before
        assert recovered["application"]["state"] == "rolled_back"
        assert apply(reopened, run["id"], fingerprint, key="qa-hard-exit-apply")["status"] == "applied"


def test_long_paths_and_legacy_encoding_are_preserved_when_edited(tmp_path):
    store, source = make_store(tmp_path)
    relative = "/".join(["long_segment_中文_12345"] * 12 + ["legacy.txt"])
    file = source.joinpath(*relative.split("/"))
    file.parent.mkdir(parents=True)
    file.write_bytes("名称=旧值\r\n".encode("gb18030"))
    assert len(str(file)) > 260
    workspace = store.register(str(source))
    read = store.read_file(workspace["id"], relative)
    assert "旧值" in read["content"]
    run = store.create_run(workspace["id"], "Edit legacy encoding", idempotency_key="qa-long-001")
    store.change(run["id"], [{"type": "edit", "path": relative, "old_text": "旧值", "new_text": "新值",
                              "expected_sha256": read["sha256"]}])
    assert candidate(run).joinpath(*relative.split("/")).read_bytes() == "名称=新值\r\n".encode("gb18030")
    assert file.read_bytes() == "名称=旧值\r\n".encode("gb18030")


def test_empty_workspace_can_create_review_and_apply_new_nested_files(tmp_path):
    store, source = make_store(tmp_path)
    workspace = store.register(str(source))
    run = store.create_run(workspace["id"], "Create a new Python project", idempotency_key="qa-empty-project-001")
    assert run["baseline_ready"] is True and run["baseline_manifest"] == {}
    store.change(run["id"], [{"type": "create", "path": "package/main.py", "content": "VALUE=42\n"}])
    assert source_files(source) == {}
    fingerprint = prepare_synthetic_review(store, run["id"])
    assert apply(store, run["id"], fingerprint)["status"] == "applied"
    assert source_files(source) == {"package/main.py": b"VALUE=42\n"}


def test_clean_git_workspace_application_does_not_commit_or_change_head(tmp_path):
    store, source = make_store(tmp_path)
    write(source / "main.py", "VALUE=1\n")
    subprocess.run(["git", "init", "--quiet", str(source)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(source), "add", "main.py"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(source), "-c", "user.name=QA Fixture", "-c", "user.email=qa@example.invalid",
                    "commit", "--quiet", "-m", "clean fixture"], check=True, capture_output=True)
    git = lambda *args: subprocess.run(["git", "-C", str(source), *args], check=True, capture_output=True).stdout
    head = git("rev-parse", "HEAD")
    assert git("status", "--porcelain") == b""
    workspace = store.register(str(source))
    run = store.create_run(workspace["id"], "Change clean Git working tree", idempotency_key="qa-clean-git-001")
    assert (candidate(run) / "main.py").read_bytes() == (source / "main.py").read_bytes()
    store.change(run["id"], [{"type": "edit", "path": "main.py", "old_text": "VALUE=1", "new_text": "VALUE=2"}])
    assert git("status", "--porcelain") == b""
    fingerprint = prepare_synthetic_review(store, run["id"])
    assert apply(store, run["id"], fingerprint)["status"] == "applied"
    assert git("rev-parse", "HEAD") == head
    assert b"main.py" in git("status", "--porcelain")


def test_recent_workspace_order_changes_only_after_explicit_open_not_polling(tmp_path):
    store, source = make_store(tmp_path)
    other = tmp_path / "other project"
    other.mkdir()
    first = store.register(str(source), name="first")
    second = store.register(str(other), name="second")
    assert store.list_workspaces()[0]["id"] == second["id"]
    opened_at = store.get_workspace(first["id"])["last_opened_at"]
    store.tree(first["id"])
    store.get_workspace(first["id"])
    assert store.get_workspace(first["id"])["last_opened_at"] == opened_at
    assert store.list_workspaces()[0]["id"] == second["id"]
    reopened = store.register(str(source), name="first")
    assert reopened["id"] == first["id"]
    assert store.list_workspaces()[0]["id"] == first["id"]


@pytest.mark.parametrize("encoding,bom", [("utf-16-le", b"\xff\xfe"), ("utf-16-be", b"\xfe\xff")])
@pytest.mark.parametrize("edit_mode", ["partial", "full_content"])
def test_utf16_bom_endianness_and_other_bytes_survive_edit_and_apply(tmp_path, encoding, bom, edit_mode):
    """Encoding is an observable byte contract, not a platform default codec."""
    import json

    store, source = make_store(tmp_path)
    original_text = "名称=旧值\r\nsecond=保留\r\n"
    updated_text = "名称=新值\r\nsecond=保留\r\n"
    original = bom + original_text.encode(encoding)
    expected = bom + updated_text.encode(encoding)
    (source / "settings.txt").write_bytes(original)
    sentinel = b"UNTOUCHED=1\r\n"
    (source / "untouched.txt").write_bytes(sentinel)
    workspace = store.register(str(source))
    read = store.read_file(workspace["id"], "settings.txt")
    assert read["binary"] is False and "名称=旧值" in read["content"]
    assert not read["content"].startswith("\ufeff")
    run = store.create_run(workspace["id"], "Preserve UTF-16 byte order", idempotency_key="qa-utf16-bom-001")
    operation = {"type": "edit", "path": "settings.txt", "expected_sha256": read["sha256"]}
    if edit_mode == "partial":
        operation.update(old_text="旧值", new_text="新值")
    else:
        operation["content"] = updated_text
    store.change(run["id"], [operation])
    actual = (candidate(run) / "settings.txt").read_bytes()
    (tmp_path / "utf16-byte-evidence.json").write_text(json.dumps({
        "encoding": encoding, "edit_mode": edit_mode,
        "original_prefix_hex": original[:14].hex(), "expected_prefix_hex": expected[:14].hex(),
        "actual_prefix_hex": actual[:14].hex(), "candidate_bytes_match": actual == expected,
        "expected_sha256": hashlib.sha256(expected).hexdigest(), "actual_sha256": hashlib.sha256(actual).hexdigest(),
        "source_unchanged": (source / "settings.txt").read_bytes() == original,
        "scope": "Real filesystem with explicit synthetic review/apply gate; zero model calls or candidate execution"
    }, indent=2), encoding="utf-8")
    assert (source / "settings.txt").read_bytes() == original
    assert (candidate(run) / "untouched.txt").read_bytes() == sentinel
    assert actual == expected
    candidate_read = store.read_file(workspace["id"], "settings.txt", run_id=run["id"])
    assert "名称=新值" in candidate_read["content"] and not candidate_read["content"].startswith("\ufeff")
    fingerprint = prepare_synthetic_review(store, run["id"])
    assert apply(store, run["id"], fingerprint)["status"] == "applied"
    assert (source / "settings.txt").read_bytes() == expected
    assert (source / "untouched.txt").read_bytes() == sentinel
