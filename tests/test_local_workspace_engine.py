"""Independent local orchestration tests; Runtime._post is always a substitute."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from agentforge.local_engine import LocalPaused, LocalWorkspaceEngine, PROMPT
from agentforge.local_workspace import LocalWorkspaceStore
from agentforge.runtime import model_request_boundary


def response(action="finish", arguments=None, *, usage=True):
    value = {"id": "qa-substitute-response", "model": "qa-substitute",
             "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(
                 {"action": action, "arguments": arguments or {"passed": True, "summary": "SUBSTITUTE"}})}}]}
    if usage:
        value["usage"] = {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3}
    return value


def environment(tmp_path, post=None, extra_files=None):
    source = tmp_path / "source 中文"
    source.mkdir()
    for name in ("a.py", "b.py", "c.py", "d.py"):
        (source / name).write_text(f"# {name}\nVALUE=1\n", encoding="utf-8")
    for relative, content in (extra_files or {}).items():
        target = source / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    store = LocalWorkspaceStore(tmp_path / "data")
    workspace = store.register(str(source))
    run = store.create_run(workspace["id"], "QA orchestration only", idempotency_key="qa-engine-001")
    runtime = SimpleNamespace(settings={"api_key": "QA-FAKE-NEVER-SEND", "model": "qa-substitute",
                                        "base_url": "https://example.invalid"},
                              _post=Mock(side_effect=post or (lambda _: response())))
    return source, store, run, runtime, LocalWorkspaceEngine(store, runtime)


def task(identity, writes=(), reads=(), dependencies=()):
    return {"id": identity, "title": "QA scoped task " + identity,
            "write_paths": list(writes), "read_paths": list(reads), "depends_on": list(dependencies)}


def test_request_uses_observed_fragments_and_records_exact_context_sources(tmp_path):
    async def scenario():
        source, store, run, runtime, engine = environment(tmp_path, extra_files={
            "unread.py": "UNREAD_BODY_MUST_NOT_ENTER_CONTEXT" * 8000})
        # The large body must actually exist in the candidate under test.
        assert (Path(run["candidate_path"]) / "unread.py").read_bytes() == (source / "unread.py").read_bytes()
        read = engine._tools(run["id"], "read", {"path": "a.py", "start_line": 1, "limit": 1})
        await engine.request(run["id"], "main", PROMPT, [{"action": "read", "result": read}])
        payload = runtime._post.call_args.args[0]
        sent = json.loads(payload["messages"][1]["content"])
        assert "UNREAD_BODY_MUST_NOT_ENTER_CONTEXT" not in json.dumps(payload)
        assert "files" not in sent and "baseline_manifest" not in sent
        recorded = store.get_run(run["id"])["model_calls"][0]
        assert recorded["sources"] == sent
        assert recorded["usage_known"] is True and recorded["usage"]["total_tokens"] == 3
        assert recorded["status"] == "accepted"
    asyncio.run(scenario())


def test_context_budget_discards_whole_old_observations_with_visible_count(tmp_path):
    async def scenario():
        _, store, run, runtime, engine = environment(tmp_path)
        observations = [{"index": i, "content": str(i) + "x" * 16000} for i in range(8)]
        await engine.request(run["id"], "main", PROMPT, observations)
        sent_raw = runtime._post.call_args.args[0]["messages"][1]["content"]
        sent = json.loads(sent_raw)
        record = store.get_run(run["id"])["model_calls"][0]
        assert len(sent_raw.encode("utf-8")) <= 80000
        assert record["removed_observations"] > 0
        kept = sent["observations"]
        assert kept == observations[-len(kept):]
        assert len(observations) == 8
    asyncio.run(scenario())


@pytest.mark.parametrize("action,args", [
    ("read", {"path": "b.py"}),
    ("edit", {"operations": [{"op": "replace", "path": "b.py", "old": "1", "new": "2"}]}),
    ("edit", {"operations": [{"op": "rename", "path": "a.py", "to": "b.py"}]}),
    ("edit", {"operations": [{"op": "rename", "path": "a.py", "new_path": "escaped.py"}]}),
    ("command", {"argv": ["python", "a.py"]}),
    ("git", {}),
])
def test_worker_tools_cannot_escape_declared_read_write_permissions(tmp_path, action, args):
    _, store, run, _, engine = environment(tmp_path)
    scoped = task("scoped", writes=("a.py",), reads=("a.py",))
    before = {p.name: p.read_bytes() for p in Path(run["candidate_path"]).iterdir()}
    with pytest.raises(ValueError):
        engine._tools(run["id"], action, args, scoped)
    assert {p.name: p.read_bytes() for p in Path(run["candidate_path"]).iterdir()} == before


@pytest.mark.parametrize("bad", [
    task("escape", writes=("../outside.py",)),
    task("drive", reads=("C:/outside.py",)),
    task("forward", dependencies=("not-declared",)),
])
def test_host_rejects_invalid_task_scope_or_dependency_before_dispatch(tmp_path, bad):
    _, store, run, runtime, engine = environment(tmp_path)
    with pytest.raises(ValueError):
        engine._validate_graph(store.get_run(run["id"]), [bad])
    runtime._post.assert_not_called()


def test_dispatch_parallelizes_independent_work_and_waits_for_conflicts_and_dependencies(tmp_path):
    async def scenario():
        barrier = threading.Barrier(2, timeout=5)
        lock = threading.Lock()
        seen, active, samples = [], set(), []

        def post(payload):
            identity = json.loads(payload["messages"][1]["content"])["task"]["id"]
            with lock:
                active.add(identity)
                seen.append(identity)
                samples.append(set(active))
            if identity in ("a", "c"):
                barrier.wait()
            with lock:
                active.remove(identity)
            return response()

        _, store, run, runtime, engine = environment(tmp_path, post)
        definitions = [task("a", writes=("a.py",)),
                       task("b", writes=("b.py",), reads=("a.py",)),
                       task("c", writes=("c.py",)),
                       task("d", writes=("d.py",), dependencies=("b",))]
        store.update_run(run["id"], tasks=engine._validate_graph(store.get_run(run["id"]), definitions))
        await asyncio.wait_for(engine._dispatch(run["id"]), 10)
        assert all(item["status"] == "succeeded" for item in store.get_run(run["id"])["tasks"])
        assert seen.index("a") < seen.index("b") < seen.index("d")
        assert {"a", "c"} in samples
        assert not any({"a", "b"} <= sample for sample in samples)
        assert not engine.scheduler.reservations
        events = str(store.events(run["id"]))
        assert "read_write_conflict" in events and "dependency_pending" in events
        assert runtime._post.call_count == 4
    asyncio.run(scenario())


def test_unknown_usage_pauses_and_resume_cannot_repeat_the_request(tmp_path):
    async def scenario():
        _, store, run, runtime, engine = environment(tmp_path, lambda _: response(usage=False))
        with pytest.raises(LocalPaused):
            await engine.request(run["id"], "main", PROMPT, [])
        assert store.get_run(run["id"])["unknown_settlement"] is True
        store.update_run(run["id"], status="blocked")
        with pytest.raises(ValueError, match="未知"):
            engine.resume(run["id"])
        assert runtime._post.call_count == 1
    asyncio.run(scenario())


def test_restart_marks_inflight_requests_and_commands_without_replaying(tmp_path):
    _, store, run, runtime, engine = environment(tmp_path)
    store.update_run(run["id"], status="running", model_calls=[{"id": "sent", "status": "sending"}],
                     commands=[{"id": "command", "status": "running"}],
                     tasks=[{"id": "worker", "status": "running"}])
    engine.recover()
    recovered = store.get_run(run["id"])
    assert recovered["status"] == "interrupted" and recovered["unknown_settlement"] is True
    assert recovered["model_calls"][0]["status"] == "outcome_unknown"
    assert recovered["commands"][0]["status"] == "interrupted"
    assert recovered["tasks"][0]["status"] == "interrupted"
    with pytest.raises(ValueError):
        engine.resume(run["id"])
    runtime._post.assert_not_called()


def test_stop_waits_for_a_known_inflight_response_and_preserves_the_candidate(tmp_path):
    async def scenario():
        entered, release = threading.Event(), threading.Event()

        def post(_):
            entered.set()
            assert release.wait(5)
            return response()

        _, store, run, runtime, engine = environment(tmp_path, post)
        engine.start(run["id"])
        assert await asyncio.wait_for(asyncio.to_thread(entered.wait, 3), 4)
        await engine.stop(run["id"])
        assert not engine.tasks[run["id"]].done()
        release.set()
        await asyncio.wait_for(engine.tasks[run["id"]], 5)
        stopped = store.get_run(run["id"])
        assert stopped["status"] == "stopped"
        assert stopped["model_calls"][0]["usage_known"] is True
        assert stopped.get("unknown_settlement") is False
        assert Path(stopped["candidate_path"]).is_dir()
        engine.start = Mock()
        engine.resume(run["id"])
        engine.start.assert_called_once()
        assert engine.start.call_args.args[0] == run["id"]
        assert runtime._post.call_count == 1
    asyncio.run(scenario())


def test_command_without_permission_records_wait_and_does_not_execute(tmp_path):
    async def scenario():
        _, store, run, runtime, engine = environment(tmp_path)
        engine.commands.execute = AsyncMock(side_effect=AssertionError("No commands authorized"))
        with pytest.raises(LocalPaused):
            await engine.command(run["id"], ["python", "a.py"])
        waiting = store.get_run(run["id"])
        assert waiting["status"] == "waiting_permission"
        assert waiting["pending_command"]["argv"] == ["python", "a.py"]
        engine.commands.execute.assert_not_awaited()
        runtime._post.assert_not_called()
    asyncio.run(scenario())


@pytest.mark.parametrize("usage_known", [True, False])
def test_dispatch_failure_enters_serial_only_after_known_settlement(tmp_path, monkeypatch, usage_known):
    async def scenario():
        _, store, run, runtime, engine = environment(tmp_path, lambda _: response(usage=usage_known))
        definitions = [task("a", writes=("a.py",)), task("b", writes=("b.py",))]
        store.update_run(run["id"], tasks=engine._validate_graph(store.get_run(run["id"]), definitions))
        real_create = asyncio.create_task
        dispatched = 0

        def fail_second_worker(coroutine, *args, **kwargs):
            nonlocal dispatched
            if coroutine.cr_code.co_name == "_worker":
                dispatched += 1
                if dispatched == 2:
                    coroutine.close()  # The injected factory owns its rejected coroutine.
                    raise RuntimeError("QA injected recoverable dispatch failure")
            return real_create(coroutine, *args, **kwargs)

        monkeypatch.setattr(asyncio, "create_task", fail_second_worker)
        if usage_known:
            await engine._dispatch(run["id"])
            assert store.get_run(run["id"])["serial_fallback"] is True
            monkeypatch.setattr(asyncio, "create_task", real_create)
            await engine._dispatch(run["id"])
            assert [item["id"] for item in store.get_run(run["id"])["tasks"]] == ["a", "b"]
            assert all(item["status"] == "succeeded" for item in store.get_run(run["id"])["tasks"])
            assert runtime._post.call_count == 2
        else:
            with pytest.raises(LocalPaused):
                await engine._dispatch(run["id"])
            current = store.get_run(run["id"])
            assert current["unknown_settlement"] is True
            assert not current.get("serial_fallback")
            assert current["tasks"][1]["status"] == "pending"
            assert runtime._post.call_count == 1
        assert not engine.scheduler.reservations
    asyncio.run(scenario())


def test_cancel_before_first_coroutine_step_releases_capacity(tmp_path):
    async def scenario():
        _, store, run, runtime, engine = environment(tmp_path)
        engine.start(run["id"])
        assert engine.admission.active == 1
        engine.tasks[run["id"]].cancel()
        await asyncio.gather(engine.tasks[run["id"]], return_exceptions=True)
        await asyncio.sleep(0)  # Allow the finalizer callback its event-loop turn.
        assert engine.admission.active == 0
        assert not engine.leases
        assert store.get_run(run["id"])["status"] not in ("running", "queued")
        runtime._post.assert_not_called()
    asyncio.run(scenario())


def test_resume_persistence_failure_cannot_leak_capacity(tmp_path, monkeypatch):
    _, store, run, runtime, engine = environment(tmp_path)
    store.update_run(run["id"], status="stopped", stop_requested=True)
    real_update = store.update_run

    def failed_resume(run_id, **fields):
        if fields.get("status") == "queued":
            raise OSError("QA injected resume record failure")
        return real_update(run_id, **fields)

    monkeypatch.setattr(store, "update_run", failed_resume)
    with pytest.raises(OSError):
        engine.resume(run["id"])
    assert engine.admission.active == 0 and not engine.leases
    assert store.get_run(run["id"])["status"] == "stopped"
    runtime._post.assert_not_called()


def test_independent_reviewer_cannot_edit_and_tools_identify_reviewer(tmp_path):
    async def scenario():
        scripted = iter([
            response("edit", {"operations": [{"op": "create", "path": "forged.py", "content": "FORGED"}]}),
            response("read", {"path": "a.py", "limit": 1}),
            response("finish", {"passed": True, "summary": "QA substitute review", "issues": []}),
        ])
        _, store, run, runtime, engine = environment(tmp_path, lambda _: next(scripted))
        before = store.diff(run["id"])["fingerprint"]
        review = await engine._review(run["id"], store.diff(run["id"]), [])
        assert review["passed"] is True
        assert review["source"] == "independent_readonly_model_review"
        assert not (Path(run["candidate_path"]) / "forged.py").exists()
        assert store.diff(run["id"])["fingerprint"] == before
        tools = [event for event in store.events(run["id"]) if event["type"] in ("tool_started", "tool_result")]
        assert tools and all(event["agent_id"] == "reviewer" for event in tools)
        second_context = json.loads(runtime._post.call_args_list[1].args[0]["messages"][1]["content"])
        assert "只读" in str(second_context["observations"][-1])
    asyncio.run(scenario())


def test_user_supplement_during_review_requires_new_main_and_reviewer_context(tmp_path):
    async def scenario():
        main_calls = review_calls = 0
        holder = {}

        def post(payload):
            nonlocal main_calls, review_calls
            if "independent read-only final reviewer" in payload["messages"][0]["content"]:
                review_calls += 1
                if review_calls == 1:
                    holder["store"].update_run(holder["id"], messages=[
                        {"id": "late-message", "message": "Keep previous behavior"}])
            else:
                main_calls += 1
            return response("finish", {"passed": True, "summary": "QA substitute result", "issues": []})

        _, store, run, runtime, engine = environment(tmp_path, post)
        holder.update(store=store, id=run["id"])
        delta = store.diff(run["id"])
        store.update_run(run["id"], commands=[{"status": "passed", "candidate_fingerprint": delta["fingerprint"],
                                              "source": "QA substitute; NOT EXECUTED"}],
                         observations=[{"action": "diff", "result": delta}])
        engine.start(run["id"])
        await asyncio.wait_for(engine.tasks[run["id"]], 10)
        saved = store.get_run(run["id"])
        assert saved["status"] == "needs_review"
        assert saved["review"]["consumed_message_ids"] == ["late-message"]
        assert main_calls == review_calls == 2
        assert any(event["type"] == "action_rejected" and "补充" in str(event)
                   for event in store.events(run["id"]))
        assert engine.admission.active == 0
    asyncio.run(scenario())


def test_coroutine_cancellation_after_observed_send_keeps_usage_unknown_and_resume_blocked(tmp_path):
    async def scenario():
        entered, release = threading.Event(), threading.Event()

        def post(_):
            boundary = model_request_boundary.get()
            boundary.begin_send()  # Explicit observed transport handoff in this substitute.
            entered.set()
            assert release.wait(5)
            boundary.finish_send()
            return response()

        _, store, run, runtime, engine = environment(tmp_path, post)
        engine.start(run["id"])
        try:
            assert await asyncio.wait_for(asyncio.to_thread(entered.wait, 3), 4)
            engine.tasks[run["id"]].cancel()
            await asyncio.gather(engine.tasks[run["id"]], return_exceptions=True)
            await asyncio.sleep(0)
            interrupted = store.get_run(run["id"])
            assert interrupted["status"] == "interrupted"
            assert interrupted["unknown_settlement"] is True
            assert interrupted["model_calls"][0]["status"] == "outcome_unknown"
            assert interrupted["model_calls"][0]["provider_send_observed"] is True
            with pytest.raises(ValueError, match="未知"):
                engine.resume(run["id"])
            assert runtime._post.call_count == 1
        finally:
            release.set()
    asyncio.run(scenario())


def test_full_drive_delegates_tools_and_receipts_then_real_command_diff_and_readonly_review(tmp_path):
    """Scripted model protocol, real FS edits and real Python assertion command."""
    async def scenario():
        counts = {}
        lock = threading.Lock()

        def post(payload):
            context = json.loads(payload["messages"][1]["content"])
            scoped = context.get("task")
            reviewer = "independent read-only final reviewer" in payload["messages"][0]["content"]
            identity = scoped["id"] if scoped else "reviewer" if reviewer else "main"
            with lock:
                counts[identity] = counts.get(identity, 0) + 1
                step = counts[identity]
            if scoped:
                path = scoped["write_paths"][0]
                if step == 1:
                    return response("read", {"path": path, "limit": 5})
                if step == 2:
                    observed = context["observations"][-1]["result"]
                    return response("edit", {"operations": [{"op": "replace", "path": path,
                        "old": "VALUE=1", "new": "VALUE=" + ("2" if path == "a.py" else "3"),
                        "expected_sha256": observed["sha256"]}]})
                return response("finish", {"passed": True, "summary": "QA worker applied scoped patch"})
            if reviewer:
                return response("read", {"path": "a.py", "limit": 5}) if step == 1 else response(
                    "finish", {"passed": True, "summary": "QA independent substitute review", "issues": []})
            if step == 1:
                return response("delegate", {"tasks": [task("worker-a", writes=("a.py",), reads=("a.py",)),
                                                         task("worker-b", writes=("b.py",), reads=("b.py",))]})
            if step == 2:
                return response("command", {"argv": ["python", "-c",
                    "import a,b;assert a.VALUE==2;assert b.VALUE==3;print('QA ACTUAL COMMAND PASSED')"], "timeout": 10})
            if step == 3:
                return response("diff", {})
            return response("finish", {"passed": True, "summary": "QA current candidate verified", "issues": []})

        source, store, run, runtime, engine = environment(tmp_path, post)
        store.update_run(run["id"], allow_commands=True)
        engine.start(run["id"])
        await asyncio.wait_for(engine.tasks[run["id"]], 15)
        saved = store.get_run(run["id"])
        assert saved["status"] == "needs_review", saved.get("summary")
        assert saved["unknown_settlement"] is False
        assert all(item["status"] == "succeeded" for item in saved["tasks"])
        assert counts == {"main": 4, "worker-a": 3, "worker-b": 3, "reviewer": 2}
        assert runtime._post.call_count == 12
        assert saved["commands"][-1]["status"] == "passed"
        assert "QA ACTUAL COMMAND PASSED" in saved["commands"][-1]["output"]
        assert saved["commands"][-1]["candidate_fingerprint"] == saved["verified_fingerprint"]
        assert saved["review"]["source"] == "independent_readonly_model_review"
        assert saved["review"]["fingerprint"] == saved["verified_fingerprint"]
        assert any(isinstance(o.get("result"), list) for o in saved["observations"] if o["action"] == "delegate")
        kinds = {event["type"] for event in store.events(run["id"])}
        assert {"dispatch", "task_result", "tool_result", "command_result", "review_result", "review"} <= kinds
        assert (source / "a.py").read_text().endswith("VALUE=1\n")
        assert (source / "b.py").read_text().endswith("VALUE=1\n")
        assert engine.admission.active == 0 and not engine.scheduler.reservations
    asyncio.run(scenario())


def malformed_response(*, usage=True):
    value = response(usage=usage)
    value["choices"][0]["message"]["content"] += "\n<review_end>"
    return value


def test_known_usage_protocol_failure_retries_format_once_and_preserves_both_calls(tmp_path):
    async def scenario():
        outputs = iter([malformed_response(), response("read", {"path": "a.py"})])
        _, store, run, runtime, engine = environment(tmp_path, lambda _: next(outputs))
        output = await engine.request(run["id"], "main", PROMPT, [])
        assert output["action"] == "read"
        calls = store.get_run(run["id"])["model_calls"]
        assert [call["status"] for call in calls] == ["protocol_failed", "accepted"]
        assert calls[1]["retry_of"] == calls[0]["id"]
        assert "<review_end>" in calls[0]["content"]
        assert all(call["usage_known"] and call["usage"]["total_tokens"] == 3 for call in calls)
        assert runtime._post.call_count == 2
        assert len([event for event in store.events(run["id"]) if event["type"] == "format_retry"]) == 1
        assert "only a format retry" in str(calls[1]["sources"])
        assert store.get_run(run["id"])["commands"] == []
    asyncio.run(scenario())


def test_second_bad_protocol_response_fails_without_third_call(tmp_path):
    async def scenario():
        _, store, run, runtime, engine = environment(tmp_path, lambda _: malformed_response())
        engine.start(run["id"])
        await asyncio.wait_for(engine.tasks[run["id"]], 5)
        failed = store.get_run(run["id"])
        assert failed["status"] == "failed" and failed["unknown_settlement"] is False
        assert [call["status"] for call in failed["model_calls"]] == ["protocol_failed", "protocol_failed"]
        assert "格式" in failed["summary"]
        assert runtime._post.call_count == 2
        assert failed["commands"] == [] and engine.admission.active == 0
    asyncio.run(scenario())


def test_bad_protocol_with_unknown_usage_pauses_without_format_retry(tmp_path):
    async def scenario():
        _, store, run, runtime, engine = environment(tmp_path, lambda _: malformed_response(usage=False))
        engine.start(run["id"])
        await asyncio.wait_for(engine.tasks[run["id"]], 5)
        blocked = store.get_run(run["id"])
        assert blocked["status"] == "blocked" and blocked["unknown_settlement"] is True
        assert len(blocked["model_calls"]) == 1 and blocked["model_calls"][0]["status"] == "protocol_failed"
        assert not any(event["type"] == "format_retry" for event in store.events(run["id"]))
        assert runtime._post.call_count == 1
        with pytest.raises(ValueError, match="未知"):
            engine.resume(run["id"])
        assert engine.admission.active == 0
    asyncio.run(scenario())


def test_resume_main_context_includes_saved_task_status_without_worker_bodies(tmp_path):
    async def scenario():
        captured = []
        holder = {}

        def post(payload):
            captured.append(json.loads(payload["messages"][1]["content"]))
            holder["store"].update_run(holder["id"], stop_requested=True)
            return response()

        _, store, run, runtime, engine = environment(tmp_path, post)
        holder.update(store=store, id=run["id"])
        saved_observations = [{"action": "read", "result": {"path": "a.py", "content": "# main's prior observation"}}]
        graph = [
            {**task("done", writes=("a.py",)), "status": "succeeded", "title": "x" * 600,
             "result": {"summary": "Completed implementation " + "s" * 1400, "files": {"a.py": "OTHER_WORKER_PRIVATE_BODY"}},
             "observations": [{"result": {"content": "OTHER_WORKER_PRIVATE_BODY"}}]},
            {**task("interrupted", writes=("b.py",)), "status": "interrupted",
             "result": {"error": "stopped before completion"}, "observations": [{"result": {"content": "INTERRUPTED_PRIVATE_BODY"}}]},
        ]
        store.update_run(run["id"], status="stopped", stop_requested=True, tasks=graph, observations=saved_observations)
        engine.resume(run["id"])
        await asyncio.wait_for(engine.tasks[run["id"]], 6)
        assert len(captured) == 1 and runtime._post.call_count == 1
        context = captured[0]
        assert {item["id"]: item["status"] for item in context["task_graph"]} == {"done": "succeeded", "interrupted": "interrupted"}
        assert all(len(item["title"]) <= 400 and len(item["result_summary"]) <= 1000 for item in context["task_graph"])
        assert "OTHER_WORKER_PRIVATE_BODY" not in json.dumps(context)
        assert "INTERRUPTED_PRIVATE_BODY" not in json.dumps(context)
        assert context["observations"] == saved_observations
        assert store.get_run(run["id"])["observations"] == saved_observations
        assert engine.admission.active == 0
    asyncio.run(scenario())


def test_worker_context_does_not_receive_other_worker_task_graph_or_bodies(tmp_path):
    async def scenario():
        _, store, run, runtime, engine = environment(tmp_path)
        own = {**task("worker-a", writes=("a.py",), reads=("a.py",)),
               "status": "running", "observations": [{"result": {"content": "OWN_OBSERVATION_FROM_PREVIOUS_LOOP"}}]}
        other = {**task("worker-b", writes=("b.py",)), "status": "succeeded",
                 "result": {"summary": "OTHER_WORKER_PRIVATE_BODY"},
                 "observations": [{"result": {"content": "OTHER_WORKER_PRIVATE_BODY"}}]}
        store.update_run(run["id"], tasks=[own, other])
        await engine.request(run["id"], "worker-a", PROMPT, [], own)
        context = json.loads(runtime._post.call_args.args[0]["messages"][1]["content"])
        assert context["task"]["id"] == "worker-a"
        assert "observations" not in context["task"] and "result" not in context["task"]
        assert "task_graph" not in context
        assert "OTHER_WORKER_PRIVATE_BODY" not in json.dumps(context)
    asyncio.run(scenario())


def test_revise_can_supersede_repaired_failure_without_dispatching_new_tasks(tmp_path):
    async def scenario():
        main_calls = 0

        def post(payload):
            nonlocal main_calls
            if "independent read-only final reviewer" in payload["messages"][0]["content"]:
                return response("finish", {"passed": True, "summary": "QA read-only substitute", "issues": []})
            main_calls += 1
            if main_calls == 1:
                return response("revise", {"supersede": ["failed-original"], "tasks": [],
                    "reason": "A completed repair and real candidate assertion replace the failed original attempt"})
            return response("finish", {"passed": True, "summary": "QA repaired candidate", "issues": []})

        source, store, run, runtime, engine = environment(tmp_path, post)
        failed = {**task("failed-original", writes=("a.py",)), "status": "failed", "result": {"error": "original failure preserved"}}
        repaired = {**task("successful-repair", writes=("a.py",)), "status": "succeeded", "result": {"passed": True, "summary": "repair is complete"}}
        store.update_run(run["id"], tasks=[failed, repaired], allow_commands=True)
        command = await engine.command(run["id"], ["python", "-c", "import a;assert a.VALUE==1"], 10)
        assert command["status"] == "passed"
        delta = store.diff(run["id"])
        store.update_run(run["id"], observations=[{"action": "diff", "result": delta}])
        engine.start(run["id"])
        await asyncio.wait_for(engine.tasks[run["id"]], 10)
        saved = store.get_run(run["id"])
        assert saved["status"] == "needs_review", saved.get("summary")
        assert saved["tasks"][0]["status"] == "superseded"
        assert saved["tasks"][0]["previous_status"] == "failed"
        assert saved["tasks"][0]["result"] == failed["result"]
        assert saved["tasks"][1] == repaired
        assert not any(event["type"] == "dispatch" for event in store.events(run["id"]))
        assert len(saved["commands"]) == 1 and runtime._post.call_count == 3
        assert engine.admission.active == 0 and (source / "a.py").read_text().endswith("VALUE=1\n")
    asyncio.run(scenario())


@pytest.mark.parametrize("bad_arguments,original_status", [
    ({"supersede": ["original"], "reason": "replace", "tasks": None}, "failed"),
    ({"supersede": ["original"], "reason": "replace", "tasks": {}}, "failed"),
    ({"supersede": ["original"], "reason": "replace", "tasks": False}, "failed"),
    ({"supersede": ["original"], "reason": "replace", "tasks": ""}, "failed"),
    ({"supersede": ["original"], "reason": "replace", "tasks": [
        task("first-valid", writes=("b.py",)), task("second-invalid", dependencies=("missing",))]}, "failed"),
    ({"supersede": "original", "reason": "replace", "tasks": []}, "failed"),
    ({"supersede": ["does-not-exist"], "reason": "replace", "tasks": []}, "failed"),
    ({"supersede": ["original"], "reason": "", "tasks": []}, "failed"),
    ({"supersede": ["original"], "reason": True, "tasks": []}, "failed"),
    ({"supersede": ["original"], "reason": "x" * 4001, "tasks": []}, "failed"),
    ({"supersede": ["original"], "reason": "   ", "tasks": []}, "failed"),
    ({"supersede": ["original"], "reason": "replace", "tasks": []}, "running"),
    ({"supersede": [], "reason": "no-op", "tasks": []}, "failed"),
])
def test_invalid_revision_never_partially_changes_the_original_graph(tmp_path, bad_arguments, original_status):
    async def scenario():
        holder, calls = {}, 0

        def post(_):
            nonlocal calls
            calls += 1
            if calls == 1:
                return response("revise", bad_arguments)
            holder["store"].update_run(holder["id"], stop_requested=True)
            return response()

        _, store, run, runtime, engine = environment(tmp_path, post)
        holder.update(store=store, id=run["id"])
        graph = [{**task("original", writes=("a.py",)), "status": original_status,
                  "result": {"error": "must preserve first receipt"}},
                 {**task("successful", writes=("b.py",)), "status": "succeeded", "result": {"passed": True}}]
        store.update_run(run["id"], tasks=graph)
        engine.start(run["id"])
        await asyncio.wait_for(engine.tasks[run["id"]], 8)
        assert store.get_run(run["id"])["tasks"] == graph
        events = store.events(run["id"])
        assert any(event["type"] == "action_rejected" for event in events)
        assert not any(event["type"] in ("plan_revision", "dispatch") for event in events)
        assert engine.admission.active == 0 and runtime._post.call_count == 2
    asyncio.run(scenario())


def top_level_finish_response():
    value = response()
    value["choices"][0]["message"]["content"] = json.dumps(
        {"action": "finish", "summary": "QA misplaced finish fields", "passed": True})
    return value


def test_top_level_finish_fields_trigger_one_format_retry_before_correct_wrapper(tmp_path):
    async def scenario():
        outputs = iter([top_level_finish_response(), response("finish", {"passed": True, "summary": "wrapped correctly"})])
        _, store, run, runtime, engine = environment(tmp_path, lambda _: next(outputs))
        output = await engine.request(run["id"], "main", PROMPT, [])
        assert output["arguments"] == {"passed": True, "summary": "wrapped correctly"}
        calls = store.get_run(run["id"])["model_calls"]
        assert [call["status"] for call in calls] == ["protocol_failed", "accepted"]
        assert calls[1]["retry_of"] == calls[0]["id"]
        assert "QA misplaced finish fields" in calls[0]["content"]
        assert runtime._post.call_count == 2
        assert len([event for event in store.events(run["id"]) if event["type"] == "format_retry"]) == 1
    asyncio.run(scenario())


def test_two_finish_responses_missing_arguments_fail_without_a_third_request(tmp_path):
    async def scenario():
        _, store, run, runtime, engine = environment(tmp_path, lambda _: top_level_finish_response())
        engine.start(run["id"])
        await asyncio.wait_for(engine.tasks[run["id"]], 6)
        saved = store.get_run(run["id"])
        assert saved["status"] == "failed" and saved["unknown_settlement"] is False
        assert [call["status"] for call in saved["model_calls"]] == ["protocol_failed", "protocol_failed"]
        assert runtime._post.call_count == 2 and "格式" in saved["summary"]
        assert "尚无通过的真实测试" not in saved["summary"]
        assert engine.admission.active == 0
    asyncio.run(scenario())


@pytest.mark.parametrize("first_arguments", [
    {"summary": "missing passed field"},
    {"passed": True},
    {"passed": False, "summary": "main agent is not ready yet"},
])
def test_finish_protocol_or_review_failure_does_not_deny_a_real_passed_command(tmp_path, first_arguments):
    async def scenario():
        main_calls = 0

        def post(payload):
            nonlocal main_calls
            if "independent read-only final reviewer" in payload["messages"][0]["content"]:
                return response("finish", {"passed": True, "summary": "QA review", "issues": []})
            main_calls += 1
            return response("finish", first_arguments if main_calls == 1 else
                            {"passed": True, "summary": "QA proper main finish", "issues": []})

        _, store, run, runtime, engine = environment(tmp_path, post)
        store.update_run(run["id"], allow_commands=True)
        command = await engine.command(run["id"], ["python", "-c", "assert 2+2==4;print('QA actual test passed')"], 10)
        assert command["status"] == "passed"
        store.update_run(run["id"], observations=[{"action": "diff", "result": store.diff(run["id"])}])
        engine.start(run["id"])
        await asyncio.wait_for(engine.tasks[run["id"]], 10)
        saved = store.get_run(run["id"])
        assert saved["status"] == "needs_review", saved.get("summary")
        rejections = [event["data"]["error"] for event in store.events(run["id"]) if event["type"] == "action_rejected"]
        assert len(rejections) == 1
        assert "尚无通过的真实测试" not in rejections[0]
        assert saved["commands"][-1]["status"] == "passed"
        assert saved["commands"][-1]["candidate_fingerprint"] == saved["verified_fingerprint"]
        assert runtime._post.call_count == 3 and engine.admission.active == 0
    asyncio.run(scenario())


def test_finish_with_unclosed_tasks_reports_exact_ids_and_safe_supersede_syntax(tmp_path):
    async def scenario():
        holder, calls = {}, 0

        def post(_):
            nonlocal calls
            calls += 1
            if calls == 2:
                holder["store"].update_run(holder["id"], stop_requested=True)
            return response("finish", {"passed": True, "summary": "QA main finish", "issues": []})

        _, store, run, runtime, engine = environment(tmp_path, post)
        holder.update(store=store, id=run["id"])
        store.update_run(run["id"], allow_commands=True,
                         tasks=[{**task("failed-visible", writes=("a.py",)), "status": "failed", "result": {"error": "retained"}}])
        assert (await engine.command(run["id"], ["python", "-c", "assert True"], 10))["status"] == "passed"
        store.update_run(run["id"], observations=[{"action": "diff", "result": store.diff(run["id"])}])
        engine.start(run["id"])
        await asyncio.wait_for(engine.tasks[run["id"]], 8)
        rejection = next(event["data"]["error"] for event in store.events(run["id"]) if event["type"] == "action_rejected")
        assert "failed-visible" in rejection and "tasks:[]" in rejection
        assert "尚无通过的真实测试" not in rejection
        assert store.get_run(run["id"])["tasks"][0]["status"] == "failed"
        assert runtime._post.call_count == 2 and engine.admission.active == 0
    asyncio.run(scenario())
