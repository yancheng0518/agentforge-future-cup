"""A04 validation-container ownership and evidence with an explicit fake Docker daemon."""
import asyncio
import json
import os
import re
from unittest.mock import AsyncMock, Mock

import pytest

from test_autonomous_sandbox import BUNDLE, ROOT, Runtime, RuntimeErrorSafe
from test_autonomous_api import HEALTH, FakeController
from test_engine import StubRuntime
from agentforge.app import create_app
from agentforge.autonomous_sandbox import AutonomousSandbox


class FakeDocker:
    def __init__(self):
        self.containers = {}
        self.removals = []
        self.run_started = asyncio.Event()
        self.run = "timeout"
        self.remove = "success"
        self.query = "success"

    def create(self, name, label):
        identity = f"{len(self.containers) + 1:064x}"
        self.containers[identity] = (name, label)
        return identity

    async def command(self, args, timeout=8):
        assert args[0] == "docker"
        if args[1:3] == ["image", "inspect"]:
            return 0, "sha256:" + "a" * 64, ""
        if args[1] == "run":
            self.create(args[args.index("--name") + 1], args[args.index("--label") + 1])
            self.run_started.set()
            if self.run == "waiting":
                await asyncio.Event().wait()
            if self.run == "passed":
                receipt = {"nonce": args[-1], "tests": 1, "discovered": 1, "passed": True}
                return 0, "AGENTFORGE_AUTONOMOUS=" + json.dumps(receipt), ""
            raise TimeoutError("Synthetic container run exceeds command deadline")
        if args[1:3] == ["container", "ls"]:
            assert timeout <= 5
            if self.query == "nonzero":
                return 1, "", "unredacted daemon details /private/sentinel"
            filters = [args[index + 1] for index, value in enumerate(args) if value == "--filter"]
            label = next(value.removeprefix("label=") for value in filters if value.startswith("label="))
            name_filter = next((value.removeprefix("name=") for value in filters if value.startswith("name=")), None)
            return 0, "\n".join(identity for identity, (name, owner) in self.containers.items()
                                if owner == label and (not name_filter or re.fullmatch(name_filter, "/" + name))), ""
        if args[1:3] == ["rm", "-f"]:
            assert timeout <= 5
            self.removals.extend(args[3:])
            if self.remove == "raised":
                raise RuntimeErrorSafe("unredacted daemon details /private/sentinel")
            if self.remove == "nonzero":
                return 1, "", "unredacted daemon details /private/sentinel"
            for identity in args[3:]:
                del self.containers[identity]
            return 0, "", ""
        raise AssertionError(f"Unexpected Docker command: {args[1:3]}")


def bind(runtime, docker):
    runtime.settings.update(docker_backend="native", image="unit:never-run", api_key="", model="")
    runtime.health = AsyncMock(return_value=HEALTH)
    runtime._post = Mock(side_effect=AssertionError("No real model transport allowed"))
    runtime._command = docker.command


@pytest.mark.parametrize(("removal", "query", "status", "reason"), [
    ("success", "success", "confirmed_absent", None),
    ("nonzero", "success", "unknown", "owned_containers_remaining"),
    ("raised", "success", "unknown", "owned_containers_remaining"),
    ("success", "nonzero", "unknown", "enumeration_unconfirmed"),
])
def test_a04_timeout_records_cleanup_without_daemon_output(tmp_path, removal, query, status, reason):
    async def run():
        runtime = Runtime(ROOT, tmp_path / "scope")
        sandbox = AutonomousSandbox(runtime)
        docker = FakeDocker()
        docker.remove, docker.query = removal, query
        bind(runtime, docker)
        other = docker.create("agentforge-auto-other-root", AutonomousSandbox(
            Runtime(ROOT, tmp_path / "other"))._ownership_filter())
        unlabelled = docker.create("agentforge-auto-no-label", None)
        await sandbox.prepare("run", BUNDLE)
        result = await sandbox.test("run")
        assert result["status"] == "blocked" and result["completion_unknown"]
        assert result["cleanup"]["status"] == status and result["cleanup"].get("reason") == reason
        assert len(docker.containers) == (2 if status == "confirmed_absent" else 3)
        assert {other, unlabelled} <= docker.containers.keys()
        assert not ({other, unlabelled} & set(docker.removals))
        saved = (runtime._run_dir("run") / result["result_record"]).read_text(encoding="utf-8")
        assert json.loads(saved)["cleanup"] == result["cleanup"]
        assert "/private/sentinel" not in saved and str(runtime.data_dir) not in saved
        runtime._post.assert_not_called()
        print(json.dumps({"scenario": f"timeout_{removal}_{query}", "cleanup": result["cleanup"],
                          "remaining_total": len(docker.containers), "unrelated_remaining": 2}))
    asyncio.run(run())


def test_a04_successful_suite_waits_for_confirmed_cleanup(tmp_path):
    async def run():
        runtime = Runtime(ROOT, tmp_path / "scope")
        sandbox = AutonomousSandbox(runtime)
        docker = FakeDocker()
        docker.run, docker.remove = "passed", "raised"
        bind(runtime, docker)
        await sandbox.prepare("run", BUNDLE)
        result = await sandbox.test("run")
        assert result["test_count"] == 1 and result["attestation"]["passed"]
        assert result["status"] == "blocked" and result["cleanup"]["status"] == "unknown"
        runtime._post.assert_not_called()
    asyncio.run(run())


def test_a04_cancel_then_shutdown_and_restart_recheck_only_owned_containers(tmp_path):
    async def run():
        root = tmp_path / "local"
        docker = FakeDocker()
        docker.run, docker.remove = "waiting", "nonzero"

        def app_with_transport():
            app = create_app(ROOT, root, StubRuntime())
            engine = app.state.autonomous_engine
            bind(engine.runtime, docker)
            app.state.web_recover = AsyncMock()
            app.state.web_close = AsyncMock()
            return app, engine

        app, engine = app_with_transport()
        other = docker.create("agentforge-auto-other-root", AutonomousSandbox(
            Runtime(ROOT, tmp_path / "other"))._ownership_filter())
        unlabelled = docker.create("agentforge-auto-no-label", None)
        engine.model = FakeController("verify")
        async with app.router.lifespan_context(app):
            run = engine.submit_admitted("bundle", lambda run_id: engine.create_run(BUNDLE, run_id=run_id))
            await asyncio.wait_for(docker.run_started.wait(), 3)
            task = engine.tasks[run["id"]]
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            events = engine.store.events(run["id"])
            interrupted = next(event["data"] for event in events if event["type"] == "verification_interrupted")
            assert interrupted["cleanup"]["reason"] == "owned_containers_remaining"
            assert interrupted["completion_unknown"]
            assert engine.admission.active == 0 and not engine.finalizers
            result_file = engine.runtime._run_dir(run["id"]) / interrupted["result_record"]
            assert json.loads(result_file.read_text(encoding="utf-8"))["cleanup"] == interrupted["cleanup"]
        cleanup_root = root / "autonomous/validation-cleanup"
        shutdown = json.loads((cleanup_root / "shutdown.json").read_text(encoding="utf-8"))
        assert shutdown["phase"] == "shutdown" and shutdown["status"] == "unknown"
        assert len(docker.containers) == 3
        docker.remove = "success"
        restarted, restarted_engine = app_with_transport()
        async with restarted.router.lifespan_context(restarted):
            startup = json.loads((cleanup_root / "startup.json").read_text(encoding="utf-8"))
            assert startup["phase"] == "startup" and startup["status"] == "confirmed_absent"
            assert startup["observed_before"] == 1 and startup["observed_after"] == 0
            assert restarted_engine.store.events(run["id"]) == events
            assert restarted_engine.admission.active == 0
        assert set(docker.containers) == {other, unlabelled}
        assert not ({other, unlabelled} & set(docker.removals))
        restarted_engine.runtime._post.assert_not_called()
        print(json.dumps({"scenario": "cancel_shutdown_restart", "cancel": interrupted["cleanup"],
                          "shutdown": shutdown, "startup": startup, "unrelated_remaining": 2}))
    asyncio.run(run())


def legacy_phase_receipt(runtime, phase):
    evidence = runtime.data_dir / "validation-cleanup"
    evidence.mkdir(parents=True)
    (evidence / "launched").write_text("v1\n", encoding="utf-8")
    latest = evidence / f"{phase}.json"
    previous = {"phase": phase, "at_unix_ns": 1, "status": "unknown", "reason": "enumeration_unconfirmed"}
    latest.write_text(json.dumps(previous), encoding="utf-8")
    return latest, previous


def archived_phase_receipts(latest):
    return [json.loads(path.read_text(encoding="utf-8"))
            for path in latest.parent.glob(f"{latest.stem}-receipt-*.json")]


@pytest.mark.parametrize("phase", ["startup", "shutdown"])
def test_a04_history_migrates_legacy_receipt_and_preserves_each_attempt(tmp_path, phase, monkeypatch):
    async def run():
        runtime = Runtime(ROOT, tmp_path / "scope")
        sandbox = AutonomousSandbox(runtime)
        docker = FakeDocker()
        bind(runtime, docker)
        latest, previous = legacy_phase_receipt(runtime, phase)
        monkeypatch.setattr("agentforge.autonomous_sandbox.time.time_ns", lambda: 2)
        first = await sandbox.reconcile_validation_containers(phase)
        second = await sandbox.reconcile_validation_containers(phase)
        assert first == second == {"status": "confirmed_absent", "observed_before": 0, "observed_after": 0}
        history = archived_phase_receipts(latest)
        assert previous in history
        successful = [entry for entry in history if entry["status"] == "confirmed_absent"]
        assert len(history) == 3 and len({entry["receipt_id"] for entry in successful}) == 2
        newest = json.loads(latest.read_text(encoding="utf-8"))
        assert newest in successful
        print(json.dumps({"scenario": f"{phase}_receipt_history", "receipts": history, "latest": newest}))
    asyncio.run(run())


def test_a04_atomic_latest_replacement_failure_preserves_both_receipts(tmp_path, monkeypatch):
    async def run():
        runtime = Runtime(ROOT, tmp_path / "scope")
        sandbox = AutonomousSandbox(runtime)
        docker = FakeDocker()
        bind(runtime, docker)
        latest, previous = legacy_phase_receipt(runtime, "shutdown")
        replace = os.replace

        def interrupted(source, target):
            if target == latest:
                raise OSError("Injected interruption before latest receipt replacement")
            return replace(source, target)

        monkeypatch.setattr("agentforge.autonomous_sandbox.os.replace", interrupted)
        with pytest.raises(OSError, match="before latest receipt replacement"):
            await sandbox.reconcile_validation_containers("shutdown")
        assert json.loads(latest.read_text(encoding="utf-8")) == previous
        history = archived_phase_receipts(latest)
        assert previous in history
        assert {entry["status"] for entry in history} == {"unknown", "confirmed_absent"}
        assert not list(latest.parent.glob("*.tmp"))
    asyncio.run(run())
