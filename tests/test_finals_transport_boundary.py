import asyncio
import io
import json
import threading
import time
from unittest.mock import Mock
from urllib.error import HTTPError

import pytest

from agentforge import runtime as transport
from agentforge.autonomous_model import AutonomousModel, ModelBudgetExceeded, ModelTransportError
from agentforge.storage import Store


@pytest.fixture
def model_and_run(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "UNIT-KEY-NEVER-VALID")
    runtime = transport.Runtime(tmp_path, tmp_path / "data")
    runtime.settings.update(base_url="https://example.invalid", min_request_interval=0)
    store = Store(tmp_path / "state.sqlite3")
    run = {"id": "test-transport", "status": "running", "requirement": "Fixture"}
    store.create_run(run)
    opener = Mock(side_effect=AssertionError("Test must replace native transport"))
    monkeypatch.setattr(transport.urllib.request.OpenerDirector, "open", opener)
    monkeypatch.setattr(transport, "_last_request_started", 0.0)
    return AutonomousModel(runtime, store), run, opener


async def request(model, run, task_id="work"):
    return await model._request(run, "worker", task_id, [{"role": "user", "content": "fixture"}], 0)


def records(model, run):
    root = model.runtime._run_dir(run["id"]) / "model_requests"
    return [json.loads(path.read_text(encoding="utf-8")) for path in sorted(root.glob("*.json"))]


def fake_success():
    return io.BytesIO(json.dumps({"choices": [], "usage": {"total_tokens": 9}}).encode())


def test_stop_at_pacing_wait_prevents_send_and_releases_reservation(model_and_run, monkeypatch):
    model, run, opener = model_and_run
    model.runtime.settings["min_request_interval"] = 60
    monkeypatch.setattr(transport, "_last_request_started", time.monotonic())
    entered_wait = threading.Event()
    wait = transport.ModelRequestBoundary.wait

    def tracked_wait(self, delay):
        entered_wait.set()
        return wait(self, delay)

    monkeypatch.setattr(transport.ModelRequestBoundary, "wait", tracked_wait)

    async def exercise():
        pending = asyncio.create_task(request(model, run))
        assert await asyncio.to_thread(entered_wait.wait, 2)
        model.cancel_pending(run["id"])
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(pending, 2)
        with pytest.raises(asyncio.CancelledError):
            await request(model, run, "new-work-after-stop")
        model.release_send_fence(run["id"])

    asyncio.run(exercise())
    opener.assert_not_called()
    record, = records(model, run)
    assert record["transport_state"] == "cancelled_before_send"
    assert record["provider_send_observed"] is False
    assert record["budget_charge_tokens"] == 0
    assert "provider_sent_at" not in record
    totals = model.store.run(run["id"])["model_metrics"]
    assert totals["model_calls"] == totals["unsent_calls"] == 1
    assert totals["provider_calls_started"] == totals["unknown_usage_calls"] == totals["budget_tokens"] == 0
    assert totals["reserved_tokens"] == totals["in_flight"] == 0
    assert totals["metrics_complete"] is True
    names = [event["type"] for event in model.store.events(run["id"])]
    assert names == ["model_request", "model_request_queued", "model_response"]


def test_stop_after_native_handoff_keeps_unknown_and_never_repeats(model_and_run):
    model, run, opener = model_and_run
    entered_http, finish_http = threading.Event(), threading.Event()

    def transfer(*args, **kwargs):
        entered_http.set()
        assert finish_http.wait(3)
        return fake_success()

    opener.side_effect = transfer

    async def exercise():
        pending = asyncio.create_task(request(model, run))
        try:
            assert await asyncio.to_thread(entered_http.wait, 2)
            model.cancel_pending(run["id"])
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
        finally:
            finish_http.set()

    asyncio.run(exercise())
    assert opener.call_count == 1
    record, = records(model, run)
    assert record["transport_state"] == "outcome_unknown"
    assert record["provider_send_observed"] is True
    assert record["budget_charge_tokens"] == record["reserved_budget_tokens"]
    assert record["usage_known"] is False
    assert "provider_finished_at" not in record
    totals = model.store.run(run["id"])["model_metrics"]
    assert totals["in_flight"] == totals["reserved_tokens"] == totals["unsent_calls"] == 0
    assert totals["provider_calls_started"] == totals["unknown_usage_calls"] == 1
    assert totals["metrics_complete"] is False


def test_wall_deadline_prevents_send_even_without_event_loop_cancellation(model_and_run, monkeypatch):
    model, run, opener = model_and_run
    model.runtime.settings["min_request_interval"] = 60
    now = time.monotonic()
    monkeypatch.setattr(transport, "_last_request_started", now)
    model.set_send_deadline(run["id"], now + 0.1)
    with pytest.raises(ModelBudgetExceeded, match="wall-time budget exhausted"):
        asyncio.run(request(model, run))
    opener.assert_not_called()
    record, = records(model, run)
    assert record["send_block_reason"] == "wall_deadline"
    assert record["transport_state"] == "cancelled_before_send"
    assert record["budget_charge_tokens"] == 0
    totals = model.store.run(run["id"])["model_metrics"]
    assert totals["unsent_calls"] == 1 and totals["unknown_usage_calls"] == 0


def test_native_throttle_is_distinct_from_unknown_transport_failure(model_and_run):
    model, run, opener = model_and_run
    provider_text = "PRIVATE-PROVIDER-BODY"
    opener.side_effect = HTTPError("https://example.invalid", 429, provider_text, {}, io.BytesIO(provider_text.encode()))
    with pytest.raises(ModelTransportError, match="HTTP 429"):
        asyncio.run(request(model, run))
    assert opener.call_count == 1
    record, = records(model, run)
    assert record["transport_state"] == "provider_throttled"
    assert record["provider_http_status"] == 429
    assert record["queued_at"] <= record["provider_sent_at"] <= record["provider_finished_at"]
    assert record["provider_duration_ms"] >= 0
    events = model.store.events(run["id"])
    started = next(event for event in events if event["type"] == "model_send_started")
    finished = next(event for event in events if event["type"] == "model_send_finished")
    assert started["data"]["provider_sent_at"] == record["provider_sent_at"]
    assert finished["data"]["provider_http_status"] == 429
    assert provider_text not in json.dumps([record, events])
    assert model.store.run(run["id"])["model_metrics"]["provider_429_calls"] == 1


def test_shared_start_interval_does_not_wait_for_first_response(model_and_run):
    model, run, opener = model_and_run
    model.runtime.settings["min_request_interval"] = 0.03
    first_entered, second_entered, finish_first = (threading.Event() for _ in range(3))
    ticks = []

    def transfer(*args, **kwargs):
        ticks.append(time.monotonic())
        if len(ticks) == 1:
            first_entered.set()
            assert finish_first.wait(3)
        else:
            second_entered.set()
        return fake_success()

    opener.side_effect = transfer

    async def exercise():
        first = asyncio.create_task(request(model, run, "first"))
        try:
            assert await asyncio.to_thread(first_entered.wait, 2)
            second = asyncio.create_task(request(model, run, "second"))
            assert await asyncio.to_thread(second_entered.wait, 2)
            assert not first.done()
            await second
        finally:
            finish_first.set()
            await first

    asyncio.run(exercise())
    assert len(ticks) == 2
    assert ticks[1] - ticks[0] >= 0.028
    totals = model.store.run(run["id"])["model_metrics"]
    assert totals["provider_calls_started"] == totals["model_calls"] == 2
    assert totals["budget_tokens"] == totals["tokens"] == 18
    assert totals["metrics_complete"] is True

def test_response_archives_actual_model_and_billing_only(model_and_run):
    model, run, opener = model_and_run
    payload = {
        "model": "observed-deepseek-build",
        "id": "private-provider-id",
        "usage": {
            "prompt_tokens": 10,
            "prompt_cache_hit_tokens": 4,
            "prompt_cache_miss_tokens": 6,
            "completion_tokens": 5,
            "total_tokens": 15,
            "completion_tokens_details": {"reasoning_tokens": 3, "private": "omit"},
            "extra": "omit",
        },
        "choices": [{"message": {"content": "ok", "reasoning_content": "private reasoning"}}],
    }
    stream = io.BytesIO(json.dumps(payload).encode())
    stream.status = 200
    opener.side_effect = None
    opener.return_value = stream

    asyncio.run(request(model, run))
    record, = records(model, run)
    assert record["request"]["model"] != record["response_model"] == "observed-deepseek-build"
    assert record["provider_http_status"] == 200
    assert record["usage"] == {
        "prompt_tokens": 10, "prompt_cache_hit_tokens": 4, "prompt_cache_miss_tokens": 6,
        "completion_tokens": 5, "total_tokens": 15, "completion_tokens_details": {"reasoning_tokens": 3},
    }
    assert len(record["response_id_sha256"]) == 64
    assert all(word not in json.dumps(record) for word in ("private reasoning", "private-provider-id", "omit"))
    event = next(event for event in model.store.events(run["id"]) if event["type"] == "model_response")
    assert event["data"]["response_model"] == record["response_model"]


def test_provider_missing_or_echoed_model_is_not_replaced_with_configured_name():
    secret = "UNIT-KEY-NEVER-VALID"
    assert transport.provider_response_evidence({}) == {"response_model": None, "usage": {}}
    assert transport.provider_response_evidence({
        "model": secret, "id": secret, "usage": {"total_tokens": True, "prompt_tokens": -1},
    }, secret) == {"response_model": None, "usage": {}}
