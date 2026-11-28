"""Rolling candidate persistence with real SQLite and an offline Docker double."""
import asyncio
import json
from pathlib import Path

import pytest

from agentforge import autonomous_sandbox as sandbox_module
from agentforge.autonomous_sandbox import AutonomousSandbox, SandboxIntegrityError
from agentforge.runtime import RuntimeErrorSafe
from agentforge.storage import Store


BASELINE = {"clock.py": "STATE = 'baseline'\n"}
BUNDLE = {"requirement": "Snapshot test fixture", "files": BASELINE,
          "acceptance": "# only the mocked Docker adapter executes in this test\n",
          "provenance": {"kind": "natural"}}
RUN_ID = "rolling-run"
pytestmark = pytest.mark.anyio


class OfflineRuntime:
    def __init__(self, root):
        self.root = Path(__file__).resolve().parents[1]
        self.data_dir = root / "data"
        self.settings = {"image": "offline-test-double"}
        self.mounted_candidate = None
        self.image = "sha256:" + "a" * 64

    def _run_dir(self, run_id):
        return self.data_dir / run_id

    async def health(self):
        return {"sandbox": {"available": True, "reason": "mock"}}

    @staticmethod
    def _docker_command(*arguments):
        return ["docker", *arguments]

    @staticmethod
    async def _mount_path(path):
        return path.as_posix()

    async def _command(self, args, timeout=8):
        if args[1] == "run":
            mount = next(item for item in args if ",target=/candidate," in item)
            self.mounted_candidate = Path(mount.split(",target=", 1)[0].removeprefix("type=bind,source="))
            content = (self.mounted_candidate / "clock.py").read_text(encoding="utf-8")
            assert content == "STATE = 'committed'\n"
            assert (self.mounted_candidate / "view.py").is_file()
            role = args[-1] if args[-1] in ("ai_frozen", "maintainer") else None
            receipt = dict(nonce=args[-2] if role else args[-1], tests=1, discovered=1, passed=True)
            if role:
                receipt["verification_role"] = role
            return 0, "AGENTFORGE_AUTONOMOUS=" + json.dumps(receipt), ""
        if args[1:3] == ["image", "inspect"]:
            return 0, self.image, ""
        if args[1:3] == ["container", "ls"]:
            return 0, "", ""
        pytest.fail(f"Unexpected command in offline fixture: {args}")


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def workspace(tmp_path):
    runtime = OfflineRuntime(tmp_path)
    store = Store(tmp_path / "runs.sqlite3")
    store.create_run({"id": RUN_ID, "status": "running"})
    return runtime, store, AutonomousSandbox(runtime, store)


def publish(store, snapshot, expected=None):
    def transition(run):
        if run.get("candidate_snapshot_sha256") != expected:
            return None
        return (
            {"candidate_snapshot_sha256": snapshot["candidate_sha256"]},
            [{"id": "patch", "status": "succeeded"}],
            [{"type": "task_result", "message": "host committed", "data": {"patch": snapshot}}],
        )

    return store.commit_run_transition(RUN_ID, transition)


async def test_database_pointer_is_the_commit_boundary_and_survives_restart(workspace):
    runtime, store, sandbox = workspace
    await sandbox.prepare(RUN_ID, BUNDLE)
    original = await sandbox.fingerprint(RUN_ID)
    patch = {"clock.py": "STATE = 'new'\n", "view.py": "# view\n"}
    snapshot = await sandbox.stage_candidate(RUN_ID, patch, list(patch))
    assert snapshot["before_sha256"] == original
    assert snapshot == await sandbox.stage_candidate(RUN_ID, patch, list(patch))
    assert (runtime._run_dir(RUN_ID) / snapshot["snapshot"]).is_file()
    assert await sandbox.read(RUN_ID) == BASELINE
    assert not publish(store, snapshot, expected="f" * 64)
    assert not store.steps(RUN_ID) and not store.events(RUN_ID)
    assert await sandbox.fingerprint(RUN_ID) == original

    assert publish(store, snapshot)
    assert not publish(store, snapshot)
    reopened = Store(store.path)
    sandbox = AutonomousSandbox(runtime, reopened)
    assert await sandbox.read(RUN_ID) == patch
    assert await sandbox.fingerprint(RUN_ID) == snapshot["candidate_sha256"]
    assert reopened.steps(RUN_ID) == [{"id": "patch", "status": "succeeded"}]
    assert len(reopened.events(RUN_ID)) == 1
    legacy = runtime._run_dir(RUN_ID) / "candidate/clock.py"
    assert legacy.read_text(encoding="utf-8") == BASELINE["clock.py"]
    with pytest.raises(SandboxIntegrityError, match="事务提交"):
        await sandbox.apply(RUN_ID, {"clock.py": "wrong"}, ["clock.py"])

    next_revision = await sandbox.stage_candidate(RUN_ID, {"view.py": "# revised\r\n"}, ["view.py"])
    assert next_revision["before_sha256"] == snapshot["candidate_sha256"]
    assert publish(reopened, next_revision, expected=snapshot["candidate_sha256"])
    assert await sandbox.read(RUN_ID) == {**patch, "view.py": "# revised\n"}


async def test_two_store_connections_cannot_publish_from_the_same_prior_pointer(workspace):
    _, store, sandbox = workspace
    await sandbox.prepare(RUN_ID, BUNDLE)
    first = await sandbox.stage_candidate(RUN_ID, {"clock.py": "first"}, ["clock.py"])
    second = await sandbox.stage_candidate(RUN_ID, {"view.py": "second"}, ["view.py"])
    reopened = Store(store.path)
    outcomes = await asyncio.gather(asyncio.to_thread(publish, store, first),
                                    asyncio.to_thread(publish, reopened, second))
    assert sum(outcomes) == 1
    assert len(store.events(RUN_ID)) == 1
    assert await sandbox.fingerprint(RUN_ID) == (first if outcomes[0] else second)["candidate_sha256"]


@pytest.mark.parametrize("remove", [True, False], ids=["missing", "tampered"])
async def test_a_broken_pointer_never_falls_back_to_baseline(workspace, remove):
    runtime, store, sandbox = workspace
    await sandbox.prepare(RUN_ID, BUNDLE)
    snapshot = await sandbox.stage_candidate(RUN_ID, {"clock.py": "committed"}, ["clock.py"])
    assert publish(store, snapshot)
    blob = runtime._run_dir(RUN_ID) / snapshot["snapshot"]
    if remove:
        blob.unlink()
    else:
        blob.write_text('{"clock.py":"tampered"}', encoding="utf-8")

    with pytest.raises(SandboxIntegrityError, match="指候选快照"):
        await sandbox.read(RUN_ID)
    with pytest.raises(SandboxIntegrityError):
        await sandbox.test(RUN_ID)
    assert runtime.mounted_candidate is None


async def test_pending_blob_is_invisible_after_a_transaction_failure(workspace, monkeypatch):
    _, store, sandbox = workspace
    await sandbox.prepare(RUN_ID, BUNDLE)
    snapshot = await sandbox.stage_candidate(RUN_ID, {"clock.py": "uncommitted"}, ["clock.py"])

    def fail_event(*args, **kwargs):
        raise OSError("simulated event insert failure")

    monkeypatch.setattr(store, "_insert_event", fail_event)
    with pytest.raises(OSError, match="simulated event"):
        publish(store, snapshot)
    assert "candidate_snapshot_sha256" not in store.run(RUN_ID)
    assert not store.steps(RUN_ID) and not store.events(RUN_ID)
    assert await sandbox.read(RUN_ID) == BASELINE


async def test_disk_failure_during_stage_cleans_temporary_blob(workspace, monkeypatch):
    runtime, store, sandbox = workspace
    await sandbox.prepare(RUN_ID, BUNDLE)

    def fail_rename(*args, **kwargs):
        raise OSError("simulated disk failure")

    monkeypatch.setattr(sandbox_module.os, "replace", fail_rename)
    with pytest.raises(OSError, match="simulated disk"):
        await sandbox.stage_candidate(RUN_ID, {"clock.py": "uncommitted"}, ["clock.py"])
    assert "candidate_snapshot_sha256" not in store.run(RUN_ID)
    assert not list((runtime._run_dir(RUN_ID) / "candidate_snapshots").iterdir())
    assert await sandbox.read(RUN_ID) == BASELINE


@pytest.mark.parametrize("role", [None, "ai_frozen", "maintainer"], ids=["ordinary", "public", "maintainer"])
async def test_docker_validation_mounts_the_authoritative_snapshot(workspace, role):
    runtime, store, sandbox = workspace
    await sandbox.prepare(RUN_ID, BUNDLE)
    with pytest.raises(RuntimeErrorSafe, match="授权范围之外"):
        await sandbox.stage_candidate(RUN_ID, {"view.py": "outside"}, ["clock.py"])
    with pytest.raises(RuntimeErrorSafe, match="大小写冲突"):
        await sandbox.stage_candidate(RUN_ID, {"Clock.py": "ambiguous"}, ["Clock.py"])
    patch = {"clock.py": "STATE = 'committed'\n", "view.py": "# view\n"}
    snapshot = await sandbox.stage_candidate(RUN_ID, patch, list(patch))
    assert publish(store, snapshot)

    if role is None:
        result = await sandbox.test(RUN_ID)
        assert isinstance(result["runner_sha256"], dict)
    else:
        suite_directory = None
        if role == "maintainer":
            suite_directory = runtime.data_dir / "private-suite"
            suite_directory.mkdir()
            (suite_directory / "test_acceptance.py").write_text("# private fixture\n", encoding="utf-8")
        receipts = []

        def capture(result):
            receipts.append(result)
            return "test-receipt"

        reply = await sandbox.test(RUN_ID, verification_role=role, frozen_image=runtime.image,
                                   suite_directory=suite_directory, nonce="d" * 32, save_private=capture)
        assert reply == "test-receipt"
        result, = receipts
        assert result["verification_role"] == role
        assert isinstance(result["runner_sha256"], str)
    assert result["status"] == "passed"
    assert result["candidate_sha256"] == snapshot["candidate_sha256"]
    assert await sandbox.fingerprint(RUN_ID) == result["candidate_sha256"]
    assert runtime.mounted_candidate != runtime._run_dir(RUN_ID) / "candidate"
    assert not runtime.mounted_candidate.exists()
