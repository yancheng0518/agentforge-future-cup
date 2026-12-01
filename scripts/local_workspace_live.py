"""Reproducible official-model runs against pre-registered local fixtures.

Only project/ is copied. Maintainer-private contents never enter the development
workspace or model context. No automatic retry of failed/unknown model requests.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import shutil
import sys
import time

import httpx


ROOT = Path(__file__).resolve().parents[1]
CASES = ('python-symptom', 'node-feature', 'python-cross-file', 'node-large')


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')
    temporary.replace(path)


def request(client, method, path, **kwargs):
    response = client.request(method, path, **kwargs)
    response.raise_for_status()
    return response.json()


def prepare(output, fixtures):
    manifest = {'schema': 'agentforge-local-live@1', 'created_at': datetime.now(timezone.utc).isoformat(),
                'model': 'deepseek-flash', 'base_url': 'https://api.deepseek.com', 'cases': {}}
    for case in CASES:
        registration = json.loads((fixtures / case / 'preregister.json').read_text(encoding='utf-8'))
        source = fixtures / case / 'project'
        destination = output / 'projects' / 'local projects' / case
        if destination.exists():
            raise ValueError('Refusing to overwrite an existing live fixture: ' + str(destination))
        shutil.copytree(source, destination)
        actual = {p.relative_to(destination).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                  for p in destination.rglob('*') if p.is_file()}
        if actual != registration['baseline_files']:
            raise ValueError('Fixture differs from pre-registration: ' + case)
        manifest['cases'][case] = {'requirement': registration['requirement'], 'path': str(destination),
            'baseline_files': actual, 'source_bytes': registration['source_bytes'],
            'source_file_count': len(actual), 'preregister_path': str(fixtures / case / 'preregister.json'),
            'status': 'prepared', 'idempotency_key': 'live-' + output.name + '-' + case}
    save(output / 'manifest.json', manifest)
    return manifest


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=('prepare', 'start', 'status', 'watch', 'resume', 'apply'))
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--fixtures', type=Path, default=ROOT / '.agentforge/local-refactor-qa/real-fixtures-v2')
    parser.add_argument('--server', default='http://127.0.0.1:8011')
    parser.add_argument('--case', choices=CASES, action='append')
    args = parser.parse_args()
    output = args.output.resolve()
    output.relative_to(ROOT / '.agentforge')
    if args.action == 'prepare':
        if (output / 'manifest.json').exists():
            raise ValueError('Manifest already exists; use start/status to continue')
        manifest = prepare(output, args.fixtures.resolve())
        print(json.dumps({'prepared': list(manifest['cases']), 'manifest': str(output / 'manifest.json')}))
        return
    manifest = json.loads((output / 'manifest.json').read_text(encoding='utf-8'))
    selected = args.case or list(CASES)
    with httpx.Client(base_url=args.server, timeout=60) as client:
        for case in selected:
            entry = manifest['cases'][case]
            if args.action == 'start':
                workspace = request(client, 'POST', '/api/local-workspaces', json={'path': entry['path'], 'name': case})
                entry['workspace_id'] = workspace['id']
                try:
                    run = request(client, 'POST', f"/api/local-workspaces/{workspace['id']}/runs",
                        json={'requirement': entry['requirement'], 'idempotency_key': entry['idempotency_key'], 'allow_commands': True})
                    entry.update(run_id=run['id'], status=run['status'])
                    save(output / case / 'created.json', run)
                except httpx.HTTPStatusError as exc:
                    entry.update(start_error={'http_status': exc.response.status_code, 'body': exc.response.json()})
                save(output / 'manifest.json', manifest)
            elif args.action == 'resume':
                run = request(client, 'GET', f"/api/local-runs/{entry['run_id']}")
                if run.get('unknown_settlement') or any(c['status'] == 'sending' for c in run.get('model_calls', [])):
                    raise ValueError('Unknown or in-flight requests must not be replayed')
                if run['status'] not in ('failed', 'blocked', 'stopped', 'interrupted', 'waiting_permission'):
                    raise ValueError('This run is not resumable')
                sequence = len(entry.get('resumes', [])) + 1
                save(output / case / f'before-resume-{sequence}.json', run)
                result = request(client, 'POST', f"/api/local-runs/{run['id']}/resume", json={})
                entry.setdefault('resumes', []).append({'sequence': sequence, 'previous_status': run['status'],
                    'model_calls_before': len(run.get('model_calls', [])), 'status': result['status']})
                entry['status'] = result['status']
                save(output / 'manifest.json', manifest)
            elif args.action == 'apply':
                approval = json.loads((output / case / 'independent-acceptance.json').read_text(encoding='utf-8'))
                run = request(client, 'GET', f"/api/local-runs/{entry['run_id']}")
                if not approval.get('passed') or approval.get('fingerprint') != run['diff']['fingerprint']:
                    raise ValueError('Independent acceptance missing or candidate changed')
                receipt = request(client, 'POST', f"/api/local-runs/{run['id']}/apply", json={
                    'confirmed': True, 'expected_fingerprint': run['diff']['fingerprint'],
                    'idempotency_key': entry['idempotency_key'] + '-apply'})
                save(output / case / 'apply.json', receipt)
                entry['status'] = 'applied'
                save(output / 'manifest.json', manifest)
        if args.action in ('status', 'watch'):
            previous = None
            while True:
                status = []
                active = False
                for case in selected:
                    entry = manifest['cases'][case]
                    if not entry.get('run_id'):
                        status.append({'case': case, 'status': entry['status'], 'error': entry.get('start_error')})
                        continue
                    run = request(client, 'GET', f"/api/local-runs/{entry['run_id']}")
                    save(output / case / 'latest.json', run)
                    entry['status'] = run['status']
                    status.append({'case': case, 'id': run['id'], 'status': run['status'],
                        'model_calls': len(run.get('model_calls', [])), 'tasks': [(t['id'], t['status']) for t in run.get('tasks', [])],
                        'commands': [c['status'] for c in run.get('commands', [])], 'unknown': run.get('unknown_settlement'),
                        'summary': run.get('summary')})
                    active |= run['status'] in ('queued', 'running', 'stopping')
                save(output / 'manifest.json', manifest)
                rendered = json.dumps(status, ensure_ascii=False)
                if rendered != previous:
                    print(rendered, flush=True)
                    previous = rendered
                if args.action != 'watch' or not active:
                    break
                time.sleep(3)
        else:
            print(json.dumps([{'case': case, 'status': manifest['cases'][case]['status'],
                'run_id': manifest['cases'][case].get('run_id'), 'error': manifest['cases'][case].get('start_error')} for case in selected], ensure_ascii=False))


if __name__ == '__main__':
    main()
