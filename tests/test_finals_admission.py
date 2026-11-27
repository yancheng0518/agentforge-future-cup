"""AF-D1 admission and lifecycle regressions using isolated SQLite and explicit substitutes."""
import asyncio
from argparse import Namespace
from contextlib import closing
from dataclasses import replace
import hashlib
import importlib.util
import json
from pathlib import Path
import sqlite3
from unittest.mock import AsyncMock, Mock

import pytest

from test_autonomous_api import BUNDLE, FakeController, client_for, make_app
from test_projects_api import FILES, setup as project_setup
from test_web_api import imported as web_imported, setup as web_setup
from agentforge.autonomous_sandbox import _json
from agentforge.projects_api import RunInput
from agentforge.runtime import RuntimeErrorSafe


def intent_rows(path):
    with closing(sqlite3.connect(path / 'data/projects/requests.sqlite3')) as db:
        return db.execute('SELECT project_id,key,run_id,completed FROM requests ORDER BY rowid').fetchall()


async def project_import(client):
    response = await client.post('/api/projects/import', json={'name': 'Admission fixture', 'files': FILES})
    assert response.status_code == 201, response.text
    return response.json()


def project_input(project, key='admission-project-1'):
    return {'base_revision_id': project['head_revision_id'],
            'requirement': 'Implement addition with the existing interface.',
            'idempotency_key': key}


def project_url(project):
    return f'/api/projects/{project["id"]}/runs'


def start_held(engine):
    never = asyncio.Event()
    samples = []

    def start(run_id):
        task = asyncio.create_task(never.wait())
        samples.append((run_id, engine.admission.active))
        return task

    engine.start = Mock(side_effect=start)
    return samples


@pytest.mark.parametrize('preflighted', ['project', 'bundle'])
def test_a03_across_three_dynamic_posts(tmp_path, preflighted):
    async def scenario():
        app, engine, client = web_setup(tmp_path)
        samples = start_held(engine)
        entered, unblock = asyncio.Event(), asyncio.Event()

        async def web_preflight(_):
            entered.set()
            await asyncio.wait_for(unblock.wait(), 3)

        app.state.validate_web_runtime = web_preflight
        async with app.router.lifespan_context(app), client:
            project = await web_imported(client)
            plain = await project_import(client)
            other = await project_import(client)
            engine.runtime._command.reset_mock()
            if preflighted == 'project':
                blocked = (project_url(project), project_input(project))
                peers = [('/api/autonomous/requests', {'requirement': 'Explicit local fixture'}),
                         ('/api/autonomous/runs', {'bundle': BUNDLE})]
            else:
                web_revision = app.state.project_store.revision(project['id'], project['head_revision_id'])
                web_bundle = {**BUNDLE, 'provenance': {**BUNDLE['provenance'], 'web': web_revision['web']}}
                blocked = ('/api/autonomous/runs', {'bundle': web_bundle})
                peers = [(project_url(plain), project_input(plain)),
                         ('/api/autonomous/requests', {'requirement': 'Explicit local fixture'})]
            pending = asyncio.create_task(client.post(blocked[0], json=blocked[1]))
            try:
                await asyncio.wait_for(entered.wait(), 3)
                responses = [await client.post(path, json=body) for path, body in peers]
                rejected_project = await client.post(project_url(other), json=project_input(other))
                assert rejected_project.status_code == 429
            finally:
                unblock.set()
                response = await asyncio.wait_for(pending, 3)
            assert [r.status_code for r in [*responses, response]] == [201, 201, 429]
            assert [count for _, count in samples] == [1, 2]
            assert engine.admission.active == 2
            accepted = {r.json()['id'] for r in responses}
            assert {run['id'] for run in engine.store.runs()} == accepted
            assert all(row[2] in accepted for row in intent_rows(tmp_path))
            assert {row[0] for row in intent_rows(tmp_path)} == ({plain['id']} if preflighted == 'bundle' else set())
            run_root = engine.runtime._run_dir(next(iter(accepted))).parent
            assert {p.name for p in run_root.iterdir() if p.is_dir()} <= accepted
            engine.runtime._post.assert_not_called()
            engine.runtime._command.assert_not_called()
            print(json.dumps({'case': 'A03', 'preflighted': preflighted,
                              'responses': [{'status': r.status_code, 'body': r.json()}
                                            for r in [*responses, response, rejected_project]],
                              'samples': samples, 'intent_rows': intent_rows(tmp_path),
                              'events': {run_id: engine.store.events(run_id) for run_id in accepted},
                              'run_workspaces': sorted(p.name for p in run_root.iterdir() if p.is_dir()),
                              'models': engine.runtime._post.call_count,
                              'docker': engine.runtime._command.call_count}, ensure_ascii=False))
        assert engine.admission.active == 0 and not engine.finalizers
        assert all(task.done() for task in engine.tasks.values())
        assert all(row[-1] == 1 for row in intent_rows(tmp_path))
    asyncio.run(scenario())


@pytest.mark.parametrize('preflight_failure', [False, True])
def test_a02_rechecks_same_key_after_preflight_at_capacity(tmp_path, preflight_failure):
    async def scenario():
        app, engine, client = web_setup(tmp_path)
        samples = start_held(engine)
        entered, unblock = asyncio.Event(), asyncio.Event()
        preflight_calls = 0

        async def web_preflight(_):
            nonlocal preflight_calls
            preflight_calls += 1
            if preflight_calls == 1:
                entered.set()
                await asyncio.wait_for(unblock.wait(), 3)
                if preflight_failure:
                    raise RuntimeErrorSafe('Synthetic delayed Web preflight failure')

        app.state.validate_web_runtime = web_preflight
        async with app.router.lifespan_context(app), client:
            project = await web_imported(client)
            path, body = project_url(project), project_input(project)
            waiting = asyncio.create_task(client.post(path, json=body))
            try:
                await asyncio.wait_for(entered.wait(), 3)
                receipt = await client.post(path, json=body)
                assert receipt.status_code == 201, receipt.text
                run_id = receipt.json()['id']
                assert (await client.post('/api/autonomous/runs', json={'bundle': BUNDLE})).status_code == 201
            finally:
                unblock.set()
                replay = await asyncio.wait_for(waiting, 3)
            assert replay.status_code == 201 and replay.json()['id'] == run_id
            different = await client.post(path, json={**body, 'requirement': 'Different request'})
            active = await client.post(path, json={**body, 'idempotency_key': 'admission-project-2'})
            assert [different.status_code, active.status_code] == [409, 409]
            engine.runtime.health.return_value = {'model': {'configured': False}, 'sandbox': {'available': False}}
            before = engine.runtime.health.await_count
            replay = await client.post(path, json=body)
            assert replay.status_code == 201 and replay.json()['id'] == run_id
            assert engine.runtime.health.await_count == before
            assert intent_rows(tmp_path) == [(project['id'], body['idempotency_key'], run_id, 0)]
            assert len(samples) == 2 and preflight_calls == 3
            engine.runtime._post.assert_not_called()
            print(json.dumps({'case': 'A02', 'delayed_preflight_failed': preflight_failure,
                              'replay_id': run_id, 'occupancy': engine.admission.active,
                              'statuses': [receipt.status_code, replay.status_code, different.status_code, active.status_code],
                              'intent_rows': intent_rows(tmp_path), 'scheduled': samples}))
    asyncio.run(scenario())


def test_a04_cancel_before_first_coroutine_step_and_reuse_slot(tmp_path):
    async def scenario():
        app, engine, client = project_setup(tmp_path)
        real_start = type(engine).start.__get__(engine)

        def cancel_immediately(run_id):
            task = real_start(run_id)
            task.cancel()
            return task

        engine.start = cancel_immediately
        async with app.router.lifespan_context(app), client:
            project = await project_import(client)
            path = project_url(project)
            first = (await client.post(path, json=project_input(project))).json()
            await asyncio.gather(engine.tasks[first['id']], return_exceptions=True)
            await asyncio.gather(*tuple(engine.finalizers.values()))
            events = engine.store.events(first['id'])
            assert [e['type'] for e in events].count('terminal') == 1
            assert any(e['type'] == 'execution_not_started' for e in events)
            assert engine.store.run(first['id'])['status'] == 'blocked'
            assert engine.admission.active == 0 and intent_rows(tmp_path)[0][-1] == 1
            start_held(engine)
            fresh = await client.post(path, json=project_input(project, key='admission-project-2'))
            assert fresh.status_code == 201 and fresh.json()['id'] != first['id']
            replay = await client.post(path, json=project_input(project))
            assert replay.status_code == 201 and replay.json()['id'] == first['id']
            engine.runtime._post.assert_not_called()
            engine.runtime._command.assert_not_called()
            print(json.dumps({'case': 'A04', 'scenario': 'pre_start_cancel', 'events': events,
                              'intent_rows': intent_rows(tmp_path)}, ensure_ascii=False))
    asyncio.run(scenario())


def test_a04_repeated_cancel_keeps_cleanup_and_publication_owner(tmp_path):
    async def scenario():
        app, engine, client = project_setup(tmp_path)
        engine.start = type(engine).start.__get__(engine)
        worker_entered, worker_clean, worker_unblock = asyncio.Event(), asyncio.Event(), asyncio.Event()
        publish_entered, publish_unblock = asyncio.Event(), asyncio.Event()

        async def running(_):
            worker_entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                worker_clean.set()
                await worker_unblock.wait()

        async def failed_publish(_):
            publish_entered.set()
            await publish_unblock.wait()
            raise RuntimeErrorSafe('Explicit test publication failure')

        engine._loop = running
        engine.completion_callback = failed_publish
        async with app.router.lifespan_context(app), client:
            project = await project_import(client)
            first = (await client.post(project_url(project), json=project_input(project))).json()
            run_id = first['id']
            await asyncio.wait_for(worker_entered.wait(), 3)
            task, lease = engine.tasks[run_id], engine.admission.get(run_id)
            assert not engine.admission.release(replace(lease, generation='wrong-generation'))
            task.cancel()
            await asyncio.wait_for(worker_clean.wait(), 3)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            assert engine.admission.get(run_id) == lease
            assert intent_rows(tmp_path)[0][-1] == 0
            worker_unblock.set()
            await asyncio.wait_for(publish_entered.wait(), 3)
            assert engine.admission.active == 1
            assert (await client.post(project_url(project), json=project_input(project, 'admission-project-2'))).status_code == 409
            publish_unblock.set()
            await asyncio.gather(*tuple(engine.finalizers.values()))
            assert engine.admission.active == 0 and not engine.admission.release(lease)
            assert not engine.running and intent_rows(tmp_path)[0][-1] == 1
            result = engine.store.run(run_id)
            assert result['status'] == 'blocked' and result['publication']['status'] == 'failed'
            events = engine.store.events(run_id)
            kinds = [event['type'] for event in events]
            assert kinds.count('admission_released') == kinds.count('terminal') == 1
            assert kinds.index('publication_failed') < kinds.index('admission_released')
            assert len(app.state.project_store.revisions(project['id'])) == 1
            print(json.dumps({'case': 'A04', 'scenario': 'repeated_cancel_publish_exception', 'events': events,
                              'intent_rows': intent_rows(tmp_path)}, ensure_ascii=False))
    asyncio.run(scenario())


def test_a04_wall_deadline_settles_then_allows_new_run(tmp_path):
    async def scenario():
        app, engine = make_app(tmp_path)
        cleanup = AsyncMock()

        async def waiting(_):
            try:
                await asyncio.Event().wait()
            finally:
                await cleanup()

        async def short_deadline(run_id, _):
            await type(engine)._run_with_deadline(engine, run_id, 0.05)

        engine._loop = waiting
        engine._run_with_deadline = short_deadline
        async with app.router.lifespan_context(app), client_for(app) as client:
            first = await client.post('/api/autonomous/runs', json={'bundle': BUNDLE})
            run_id = first.json()['id']
            await asyncio.wait_for(engine.tasks[run_id], 3)
            assert engine.store.run(run_id)['status'] == 'needs_human'
            assert engine.admission.active == 0
            cleanup.assert_awaited_once()
            start_held(engine)
            assert (await client.post('/api/autonomous/runs', json={'bundle': BUNDLE})).status_code == 201
            assert (await client.post('/api/autonomous/requests', json={'requirement': 'Local fixture'})).status_code == 201
    asyncio.run(scenario())


def test_a04_restarts_at_both_database_boundaries_without_replay(tmp_path):
    async def scenario():
        first_app, first, client = project_setup(tmp_path)
        projects = first_app.state.project_store
        async with client:
            projects_to_recover = [await project_import(client) for _ in range(4)]

        lease_without_record = first.admission.acquire('project')
        assert first.store.run(lease_without_record.run_id) is None

        def simulate(project, *, intent=False):
            lease = first.admission.acquire('project')
            revision = projects.revision(project['id'], project['head_revision_id'])
            body = project_input(project)
            run = first.create_run_from_project(body['requirement'], revision, run_id=lease.run_id)
            if intent:
                digest = hashlib.sha256(_json(RunInput.model_validate(body).model_dump()).encode()).hexdigest()
                with closing(sqlite3.connect(tmp_path / 'data/projects/requests.sqlite3')) as db, db:
                    db.execute('INSERT INTO requests(project_id,key,request_hash,run_id) VALUES (?,?,?,?)',
                               (project['id'], body['idempotency_key'], digest, run['id']))
            # Each fixture is an isolated crash state in the same on-disk store.
            assert first.admission.release(lease)
            return run

        no_intent, pre_start, in_flight, version_committed = [
            simulate(project, intent=index != 0) for index, project in enumerate(projects_to_recover)]
        metrics = dict(model_calls=3, tokens=100, budget_tokens=100, in_flight=2, reserved_tokens=900,
                       unknown_usage_calls=0, metrics_complete=False, contract_retries=0)
        first.store.update_run(in_flight['id'], status='running', model_metrics=metrics,
                               admission={**in_flight['admission'], 'execution_started': True})
        fingerprint = hashlib.sha256(_json(FILES).encode()).hexdigest()
        acceptance = 'Frozen synthetic suite recorded separately.'
        test = dict(status='passed', isolated=True, exit_code=0, test_count=1, candidate_sha256=fingerprint,
                    acceptance_sha256=hashlib.sha256(acceptance.encode()).hexdigest())
        receipt = dict(status='passed', candidate_sha256=fingerprint, verified_hash=fingerprint, test=test,
                       review={'passed': True, 'candidate_hash': fingerprint})
        first.store.update_run(version_committed['id'], status='succeeded', verified_hash=fingerprint,
                               admission={**version_committed['admission'], 'execution_started': True})
        committed = projects.promote(version_committed['project_id'], version_committed['base_revision_id'],
                                     version_committed['id'], FILES, acceptance, receipt)['revision']
        terminal = first.create_run(BUNDLE)
        first.store.update_run(terminal['id'], status='needs_human')
        previous_terminal = first.export(terminal['id'])
        before = intent_rows(tmp_path)
        assert len(before) == 3 and all(row[-1] == 0 for row in before)

        app, engine, restarted_client = project_setup(tmp_path)
        samples = start_held(engine)
        async with app.router.lifespan_context(app), restarted_client:
            assert engine.admission.active == 0
            assert not engine.admission.release(lease_without_record)
            assert engine.store.run(lease_without_record.run_id) is None
            assert not samples and engine.export(terminal['id']) == previous_terminal
            assert engine.store.run(version_committed['id'])['publication']['revision_id'] == committed['id']
            assert len(app.state.project_store.revisions(committed['project_id'])) == 2
            assert len(intent_rows(tmp_path)) == 3 and all(row[-1] == 1 for row in intent_rows(tmp_path))
            for failed in (no_intent, pre_start, in_flight):
                assert engine.store.run(failed['id'])['status'] == 'blocked'
            recovered = {
                run['id']: next(event['data'] for event in engine.store.events(run['id'])
                                if event['type'] == 'interrupted_recovery')
                for run in (no_intent, pre_start, in_flight)
            }
            assert recovered[no_intent['id']]['project_intent'] == 'missing'
            assert recovered[pre_start['id']]['project_intent'] == 'committed'
            assert recovered[no_intent['id']]['model_request_state'] == recovered[pre_start['id']]['model_request_state'] == 'not_sent'
            assert recovered[in_flight['id']]['model_request_state'] == 'completion_unknown'
            assert recovered[in_flight['id']]['metrics_after'] == {
                **metrics, 'in_flight': 0, 'reserved_tokens': 0, 'unknown_usage_calls': 2, 'budget_tokens': 1000}
            engine.runtime.health.return_value = {'model': {'configured': False}, 'sandbox': {'available': False}}
            for project, original in zip(projects_to_recover[1:], [pre_start, in_flight, version_committed]):
                reply = await restarted_client.post(project_url(project), json=project_input(project))
                assert reply.status_code == 201 and reply.json()['id'] == original['id']
            engine.runtime.health.return_value = {'model': {'configured': True}, 'sandbox': {'available': True}}
            for index, project in enumerate(projects_to_recover[:2]):
                fresh_body = project_input(project, 'admission-fresh-1' if index else 'admission-project-1')
                fresh = await restarted_client.post(project_url(project), json=fresh_body)
                assert fresh.status_code == 201
            assert len(samples) == 2 and engine.admission.active == 2
            engine.runtime._post.assert_not_called()
            engine.runtime._command.assert_not_called()
            print(json.dumps({'case': 'A04', 'scenario': 'database_restart_boundaries', 'intents_before': before,
                              'intents_after': intent_rows(tmp_path), 'recovered': recovered,
                              'confirmed_revision': committed['id'], 'no_replay_count': engine.runtime._post.call_count},
                             ensure_ascii=False))
    asyncio.run(scenario())


def test_legacy_template_four_slots_stay_independent_of_dynamic_slots(tmp_path):
    async def scenario():
        app, dynamic, client = project_setup(tmp_path)
        legacy = app.state.engine
        start_held(dynamic)

        def start(run_id):
            legacy.tasks[run_id] = asyncio.create_task(asyncio.Event().wait())

        legacy.start = start
        async with app.router.lifespan_context(app), client:
            for _ in range(2):
                result = await client.post('/api/autonomous/requests', json={'requirement': 'Dynamic capacity fixture'})
                assert result.status_code == 201
            statuses = [(await client.post('/api/runs', json={'requirement': 'Template capacity fixture'})).status_code
                        for _ in range(5)]
            assert statuses == [201, 201, 201, 201, 429]
            assert dynamic.admission.active == 2
            assert len(legacy.tasks) == 4
            print(json.dumps({'case': 'A04-adjacent', 'legacy_statuses': statuses, 'dynamic_active': dynamic.admission.active}))
    asyncio.run(scenario())


def test_cli_direct_execution_uses_same_engine_without_app_admission(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location('finals_admission_cli_fixture', root / 'scripts/run_autonomous.py')
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    bundle = tmp_path / 'bundle.json'
    bundle.write_text(json.dumps(BUNDLE), encoding='utf-8')
    holder = {}
    real_engine = cli.AutonomousEngine

    def engine_with_substitutes(store, runtime):
        engine = real_engine(store, runtime, model=FakeController('stop'))
        runtime.health = AsyncMock(return_value={'model': {'configured': True}, 'sandbox': {'available': True}})
        runtime._post = Mock(side_effect=AssertionError('No real model transport'))
        runtime._command = AsyncMock(side_effect=AssertionError('No real Docker transport'))
        engine.admission.close()
        holder['engine'] = engine
        return engine

    monkeypatch.setattr(cli, 'AutonomousEngine', engine_with_substitutes)
    data = tmp_path / 'cli-data'
    assert asyncio.run(cli.main(Namespace(bundle=str(bundle), data_dir=str(data)))) == 2
    (path,) = data.glob('runs/*/evidence.json')
    result = json.loads(path.read_text(encoding='utf-8'))
    engine = holder['engine']
    assert result['run']['status'] == 'needs_human'
    assert 'admission' not in result['run']
    assert engine.admission.active == 0 and engine.model.calls == 1
    assert [event['type'] for event in result['events']][-1] == 'terminal'
    assert not engine.running and not engine.finalizers
    engine.runtime._post.assert_not_called()
    engine.runtime._command.assert_not_called()
