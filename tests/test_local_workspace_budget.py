"""Independent budget pressure and explicit-resume contracts; model is fake."""
from __future__ import annotations

import asyncio
from copy import deepcopy
import json

import pytest

from agentforge.local_engine import LocalPaused, PROMPT
from test_local_workspace_engine import environment, response
from test_local_workspace_api import setup as api_setup, register


def prior_call(tokens=190000):
    return {"id": "qa-previous-billed-request", "agent_id": "main", "status": "accepted",
            "usage_known": True, "usage": {"total_tokens": tokens}, "budget_charge_tokens": tokens,
            "sources": {"requirement": "previous frozen context"}}


@pytest.mark.parametrize("ledger_form", ["charged", "usage_only", "undercharged"])
def test_remaining_budget_compacts_whole_old_observations_below_normal_context_limit(tmp_path, ledger_form):
    async def scenario():
        _, store, run, runtime, engine = environment(tmp_path)
        previous = prior_call()
        if ledger_form == "usage_only":
            previous.pop("budget_charge_tokens")
        elif ledger_form == "undercharged":
            previous["budget_charge_tokens"] = 0
        observations = [{"index": index, "content": str(index) + "x" * 16000} for index in range(4)]
        messages = [{"id": "qa-budget-message", "message": "Preserve the latest user supplement"}]
        store.update_run(run["id"], model_calls=[previous], observations=deepcopy(observations), messages=messages)
        assert len(json.dumps(observations).encode()) < 80000
        await engine.request(run["id"], "main", PROMPT, observations)
        saved = store.get_run(run["id"])
        latest = saved["model_calls"][-1]
        sent = json.loads(runtime._post.call_args.args[0]["messages"][1]["content"])
        assert latest["removed_observations"] > 0
        assert latest["omission_reason"] == "remaining_token_budget"
        assert sent["observations"] == observations[-len(sent["observations"]):]
        assert sent["observations"][-1] == observations[-1]
        assert sent["requirement"] == run["requirement"] and sent["messages"] == messages
        assert sent["task_graph"] == []
        assert len(json.dumps(sent, ensure_ascii=False).encode()) + 12288 <= 50000
        assert latest["budget_tokens_limit"] == 240000
        assert saved["observations"] == observations and observations[0]["index"] == 0
        assert saved["model_calls"][0] == previous
        assert sum(call["usage"]["total_tokens"] for call in saved["model_calls"]) == 190003
        assert runtime._post.call_count == 1
    asyncio.run(scenario())


def test_uncompressible_requirement_messages_and_latest_fragment_block_before_sending(tmp_path):
    async def scenario():
        _, store, run, runtime, engine = environment(tmp_path)
        previous = prior_call(220000)
        messages = [{"id": "qa-budget-metadata", "message": "must preserve " + "m" * 10000}]
        observations = [{"action": "read", "result": {"path": "a.py", "content": "latest fragment"}}]
        store.update_run(run["id"], model_calls=[previous], messages=messages, observations=deepcopy(observations))
        with pytest.raises(LocalPaused, match="预算"):
            await engine.request(run["id"], "main", PROMPT, observations)
        saved = store.get_run(run["id"])
        assert saved["model_calls"] == [previous]
        assert saved["messages"] == messages and saved["observations"] == observations
        runtime._post.assert_not_called()
    asyncio.run(scenario())


@pytest.mark.parametrize("value", [15999, 1000001, 0, True, 480000.0, "480000"])
def test_resume_rejects_invalid_budget_without_occupying_capacity(tmp_path, value):
    _, store, run, runtime, engine = environment(tmp_path)
    previous = prior_call(1000)
    store.update_run(run["id"], status="blocked", model_calls=[previous])
    with pytest.raises(ValueError):
        engine.resume(run["id"], max_tokens=value)
    assert engine.admission.active == 0 and not engine.tasks and not engine.leases
    assert store.get_run(run["id"])["model_calls"] == [previous]
    assert not any(event["type"] == "budget_adjusted" for event in store.events(run["id"]))
    runtime._post.assert_not_called()


@pytest.mark.parametrize("limit", [16000, 1000000])
def test_resume_accepts_exact_budget_bounds_and_preserves_historical_usage(tmp_path, limit):
    async def scenario():
        holder = {}

        def post(_):
            holder["store"].update_run(holder["id"], stop_requested=True)
            return response()

        _, store, run, runtime, engine = environment(tmp_path, post)
        holder.update(store=store, id=run["id"])
        previous = prior_call(1000)
        store.update_run(run["id"], status="blocked", model_calls=[previous])
        engine.resume(run["id"], max_tokens=limit)
        await asyncio.wait_for(engine.tasks[run["id"]], 5)
        saved = store.get_run(run["id"])
        assert saved["budget_tokens_limit"] == limit
        assert saved["model_calls"][0] == previous
        assert sum(call["usage"]["total_tokens"] for call in saved["model_calls"]) == 1003
        adjusted = [event for event in store.events(run["id"]) if event["type"] == "budget_adjusted"]
        assert len(adjusted) == 1 and adjusted[0]["agent_id"] == "user"
        assert adjusted[0]["data"]["previous_limit"] == 240000
        assert adjusted[0]["data"]["new_limit"] == limit
        assert adjusted[0]["data"]["previous_usage_tokens"] == 1000
        assert adjusted[0]["data"]["reason"] == "explicit_resume_input"
        assert engine.admission.active == 0 and not engine.leases
    asyncio.run(scenario())


@pytest.mark.parametrize("limit", [16000, 32000])
def test_budget_cannot_be_reduced_to_or_below_already_billed_usage(tmp_path, limit):
    _, store, run, runtime, engine = environment(tmp_path)
    previous = prior_call(32000)
    store.update_run(run["id"], status="blocked", model_calls=[previous])
    with pytest.raises(ValueError, match="已记账"):
        engine.resume(run["id"], max_tokens=limit)
    assert store.get_run(run["id"])["model_calls"] == [previous]
    assert engine.admission.active == 0
    runtime._post.assert_not_called()


def test_high_budget_cannot_bypass_unknown_settlement(tmp_path):
    _, store, run, runtime, engine = environment(tmp_path)
    previous = {**prior_call(0), "status": "outcome_unknown", "usage_known": False}
    store.update_run(run["id"], status="blocked", model_calls=[previous], unknown_settlement=True)
    with pytest.raises(ValueError, match="未知"):
        engine.resume(run["id"], max_tokens=1000000)
    saved = store.get_run(run["id"])
    assert saved.get("budget_tokens_limit", 240000) == 240000
    assert saved["model_calls"] == [previous] and saved["unknown_settlement"] is True
    assert engine.admission.active == 0 and not engine.tasks
    runtime._post.assert_not_called()


def test_public_resume_budget_schema_is_strict_and_records_explicit_adjustment(tmp_path):
    async def scenario():
        holder = {}

        def post(_):
            holder["store"].update_run(holder["id"], stop_requested=True)
            return response()

        app, runtime, client = api_setup(tmp_path, post)
        engine = app.state.local_engine
        async with client:
            _, workspace = await register(client, tmp_path, "budget API project")
            store = app.state.local_workspaces
            run = store.create_run(workspace["id"], "QA budget API", idempotency_key="qa-budget-api-001")
            holder.update(store=store, id=run["id"])
            previous = prior_call(1000)
            store.update_run(run["id"], status="blocked", model_calls=[previous])
            url = "/api/local-runs/" + run["id"] + "/resume"
            for invalid in (15999, 1000001, True, 480000.0, "480000"):
                rejected = await client.post(url, json={"max_tokens": invalid})
                assert rejected.status_code == 422
                assert engine.admission.active == 0
            accepted = await client.post(url, json={"max_tokens": 480000})
            assert accepted.status_code == 200, accepted.text
            await asyncio.wait_for(engine.tasks[run["id"]], 5)
            saved = store.get_run(run["id"])
            assert saved["budget_tokens_limit"] == 480000 and saved["model_calls"][0] == previous
            assert engine.admission.active == 0
            assert any(event["type"] == "budget_adjusted" for event in store.events(run["id"]))
    asyncio.run(scenario())


def test_budget_resume_record_failure_releases_capacity_without_model_call(tmp_path, monkeypatch):
    _, store, run, runtime, engine = environment(tmp_path)
    store.update_run(run["id"], status="blocked", model_calls=[prior_call(1000)])
    original = store.update_run

    def failed_update(run_id, **fields):
        if "budget_tokens_limit" in fields:
            raise OSError("QA budget adjustment persistence failure")
        return original(run_id, **fields)

    monkeypatch.setattr(store, "update_run", failed_update)
    with pytest.raises(OSError):
        engine.resume(run["id"], max_tokens=480000)
    assert engine.admission.active == 0 and not engine.tasks and not engine.leases
    assert store.get_run(run["id"])["status"] == "blocked"
    runtime._post.assert_not_called()


def test_active_sending_reservation_blocks_another_request_without_discarding_it(tmp_path):
    async def scenario():
        _, store, run, runtime, engine = environment(tmp_path)
        active = {"id": "qa-existing-inflight", "status": "sending", "usage_known": False,
                  "usage": {}, "reserved_tokens": 230000}
        store.update_run(run["id"], model_calls=[active])
        with pytest.raises(LocalPaused, match="预算"):
            await engine.request(run["id"], "main", PROMPT, [])
        assert store.get_run(run["id"])["model_calls"] == [active]
        runtime._post.assert_not_called()
    asyncio.run(scenario())
