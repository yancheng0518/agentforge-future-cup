"""Gated, read-only export of explicitly selected local-workspace evidence.

The gate is an independent engineering receipt supplied by the operator, not a
model's self-assessment. Running this utility never starts/resumes/applies a run.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import html
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
from urllib.parse import urlsplit
import uuid

import httpx


ROOT = Path(__file__).resolve().parents[1]
RUN_ID = re.compile(r'^[a-f0-9]{32}$')
SHA256 = re.compile(r'^[a-f0-9]{64}$')
SNAPSHOT_FILES = ('local_engine.py', 'local_workspace.py', 'local_execution.py', 'local_api.py')
FORBIDDEN_PARTS = {'.git', '.agentforge', '.venv', 'node_modules', '__pycache__', '.pytest_cache'}
PRIVATE_WORDS = ('个人', '彩排', '发言稿', '备答', 'rehearsal', 'personal')
WINDOWS_RESERVED = re.compile(r'^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?$', re.I)


def dump(path: Path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


def sha256(path: Path):
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def is_link(path: Path):
    try:
        info = path.lstat()
        return stat.S_ISLNK(info.st_mode) or bool(getattr(info, 'st_file_attributes', 0) & 0x400)
    except FileNotFoundError:
        return False


def relative_path(value: str):
    if not isinstance(value, str) or not value or '\x00' in value:
        raise ValueError('Expected a nonempty relative path')
    value = value.replace('\\', '/')
    parts = value.split('/')
    if value.startswith('/') or any(part in ('', '.', '..') or any(c in part for c in ':<>"|?*')
            or part.endswith(('.', ' ')) or WINDOWS_RESERVED.fullmatch(part) for part in parts):
        raise ValueError('Absolute or traversing paths are forbidden')
    return PurePosixPath(value).as_posix()


def safe_path(root: Path, relative: str, *, exists=True):
    root = root.absolute()
    current = root
    if is_link(root):
        raise ValueError('Linked roots are forbidden')
    for ancestor in root.parents:
        if is_link(ancestor):
            raise ValueError('A root ancestor is a link or junction')
    for part in PurePosixPath(relative_path(relative)).parts:
        current = current / part
        if is_link(current):
            raise ValueError('Links and junctions are forbidden')
    current.resolve().relative_to(root.resolve())
    if exists and not current.is_file():
        raise ValueError('A required file is missing or is not regular: ' + relative)
    return current


def new_output(path: Path, root=ROOT):
    root, path = Path(root).resolve(), Path(path).absolute()
    relative = path.relative_to(root).as_posix()
    safe_path(root, relative, exists=False)
    if path.exists():
        raise ValueError('Refusing to overwrite an existing output: ' + str(path))
    return path


def git_head(root=ROOT):
    return subprocess.check_output(['git', '--no-optional-locks', '-C', str(root), 'rev-parse', 'HEAD'],
                                   text=True, encoding='utf-8').strip()


def load_gate(path: Path, root=ROOT):
    root = Path(root).resolve()
    path = safe_path(root, Path(path).absolute().relative_to(root).as_posix())
    gate = json.loads(path.read_text(encoding='utf-8'))
    if gate.get('passed') is not True or gate.get('code_commit') != git_head(root):
        raise ValueError('Engineering gate is not passed for the current Git commit')
    accepted = gate.get('accepted_run_ids')
    if (not isinstance(accepted, list) or len(accepted) < 5
            or any(not isinstance(i, str) or not RUN_ID.fullmatch(i) for i in accepted)
            or len(accepted) != len(set(accepted))):
        raise ValueError('The gate must name at least five distinct accepted run IDs')
    return gate


def protected(relative: str, *, private=False):
    parts = PurePosixPath(relative_path(relative)).parts
    for part in parts:
        lowered = part.casefold()
        if lowered in FORBIDDEN_PARTS or lowered == '.env' or (lowered.startswith('.env.') and lowered != '.env.example'):
            return True
        if lowered.endswith(('.pem', '.key', '.pfx', '.p12')):
            return True
        if private and any(word in lowered for word in PRIVATE_WORDS):
            return True
    return False


def copy_checked(source: Path, target: Path, expected=None):
    if not source.is_file() or is_link(source):
        raise ValueError('Only regular files may be copied')
    before = sha256(source)
    if expected is not None and before != expected:
        raise ValueError('Input SHA-256 differs from the recorded evidence')
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        raise ValueError('A destination collision would overwrite a file')
    shutil.copyfile(source, target)
    if sha256(source) != before or sha256(target) != before:
        raise ValueError('Input changed during export or copied bytes do not match')
    return before


def tree_hashes(root: Path):
    result = {}
    for directory, names, files in os.walk(root, followlinks=False):
        for name in names:
            if is_link(Path(directory) / name):
                raise ValueError('A generated tree contains a link or junction')
        for name in files:
            source = Path(directory) / name
            relative = source.relative_to(root).as_posix()
            result[relative] = sha256(safe_path(root, relative))
    return dict(sorted(result.items()))


def loopback_server(value):
    parsed = urlsplit(value)
    if (parsed.scheme != 'http' or parsed.hostname not in ('127.0.0.1', 'localhost', '::1')
            or parsed.username or parsed.password or parsed.path not in ('', '/') or parsed.query or parsed.fragment):
        raise ValueError('Only a plain loopback HTTP API is allowed')
    return value.rstrip('/')


def read_run(client, run_id):
    chunks, size = [], 0
    with client.stream('GET', '/api/local-runs/' + run_id) as response:
        response.raise_for_status()
        for chunk in response.iter_bytes():
            size += len(chunk)
            if size > 64 * 1024 * 1024:
                raise ValueError('Evidence response exceeds the 64 MiB export limit')
            chunks.append(chunk)
    value = json.loads(b''.join(chunks))
    if value.get('id') != run_id:
        raise ValueError('The API returned another run identity')
    return value


def accepted_run(run):
    fingerprint = run.get('diff', {}).get('fingerprint')
    review = run.get('review') or {}
    calls = run.get('model_calls', [])
    valid = [c for c in run.get('commands', []) if c.get('candidate_fingerprint') == fingerprint]
    application = run.get('application') or {}
    if (run.get('status') != 'applied' or run.get('applied') is not True or run.get('unknown_settlement')
            or not run.get('baseline_ready') or run.get('verified_fingerprint') != fingerprint
            or not isinstance(fingerprint, str) or not SHA256.fullmatch(fingerprint)
            or review.get('passed') is not True or review.get('fingerprint') != fingerprint
            or application.get('state') != 'committed' or application.get('fingerprint') != fingerprint
            or not calls or any(c.get('status') in ('sending', 'outcome_unknown') or not c.get('usage_known') for c in calls)
            or not valid or valid[-1].get('status') != 'passed' or valid[-1].get('verification_eligible') is False):
        raise ValueError('An accepted run lacks settled, applied verification receipts: ' + run['id'])
    # The trusted independent gate is necessary, but substitute model ledgers
    # must still never be labelled as official DeepSeek evidence by this tool.
    sent = [call for call in calls if call.get('status') != 'not_sent']
    if not sent or any(call.get('provider_send_observed') is not True
            or type(call.get('usage', {}).get('total_tokens')) is not int
            or call['usage']['total_tokens'] < 0
            or not str(call.get('response_model', '')).startswith('deepseek') for call in sent):
        raise ValueError('An accepted official run contains unobserved or substitute model evidence')
    if any(call.get('status') == 'not_sent' and call.get('provider_send_observed') is True for call in calls):
        raise ValueError('A not-sent request conflicts with its transport receipt')


def effective_manifests(run):
    baseline = run.get('baseline_manifest', {})
    candidate = {path: meta['sha256'] for path, meta in baseline.items()}
    for change in run.get('diff', {}).get('changes', []):
        path = relative_path(change['path'])
        if change.get('after_sha256') is None:
            candidate.pop(path, None)
        else:
            candidate[path] = change['after_sha256']
    return {path: meta['sha256'] for path, meta in baseline.items()}, candidate


def manifest_fingerprint(manifest):
    return hashlib.sha256(json.dumps(dict(sorted(manifest.items())), ensure_ascii=False,
        sort_keys=True, separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def copy_run_files(run, data_root, output, *, required):
    result = {'files_exported': False, 'missing_inputs': [], 'changed_inputs': [], 'baseline': {}, 'candidate': {}}
    manifests = effective_manifests(run)
    for kind, manifest in zip(('baseline', 'candidate'), manifests):
        expected_root = data_root / 'local-runs' / run['id'] / kind
        declared = Path(run.get(kind + '_path', '')).absolute()
        if declared != expected_root.absolute():
            raise ValueError('A run file root is outside its owned data directory')
        if not expected_root.is_dir():
            if required:
                raise ValueError('Accepted run source files are missing')
            result['missing_inputs'].append(kind)
            continue
        for relative, digest in manifest.items():
            relative = relative_path(relative)
            if protected(relative) or not isinstance(digest, str) or not SHA256.fullmatch(digest):
                raise ValueError('Protected or invalid manifest entry')
            source = safe_path(expected_root, relative, exists=False)
            if not source.is_file():
                if required:
                    raise ValueError('Accepted run source files are missing')
                result['missing_inputs'].append(kind + '/' + relative)
                continue
            if sha256(source) != digest:
                if required:
                    raise ValueError('Accepted run source files changed after verification')
                result['changed_inputs'].append(kind + '/' + relative)
                continue
            copy_checked(source, output / kind / relative, digest)
            result[kind][relative] = digest
    if not result['missing_inputs'] and not result['changed_inputs']:
        actual = manifest_fingerprint(result['candidate'])
        if actual != run.get('diff', {}).get('fingerprint'):
            raise ValueError('Exported candidate fingerprint differs from the API')
        result['files_exported'] = True
    return result


def copy_implementations(runs, data_root, output):
    result = {'present': [], 'missing': [], 'segments_without_source_hash': []}
    identities = set()
    for run in runs:
        segments = run.get('execution_segments', [])
        if not segments:
            result['segments_without_source_hash'].append(run['id'])
        for segment in segments:
            digest = segment.get('implementation_sha256')
            if not isinstance(digest, str) or not SHA256.fullmatch(digest):
                raise ValueError('Invalid implementation snapshot identity')
            identities.add(digest)
    for digest in sorted(identities):
        directory = data_root / 'implementations' / digest
        if not directory.is_dir():
            result['missing'].append(digest)
            continue
        sources = [safe_path(directory, name) for name in SNAPSHOT_FILES]
        actual = hashlib.sha256(b''.join(path.read_bytes() for path in sources)).hexdigest()
        if actual != digest:
            raise ValueError('Implementation snapshot bytes do not match its identity')
        for source in sources:
            copy_checked(source, output / digest / source.name)
        result['present'].append(digest)
    return result


def run_summary(run, accepted):
    calls = run.get('model_calls', [])
    known = [c for c in calls if type(c.get('usage', {}).get('total_tokens')) is int]
    return {'id': run['id'], 'status': run['status'], 'accepted': accepted,
        'fingerprint': run.get('diff', {}).get('fingerprint'), 'request_records': len(calls),
        'provider_send_observed': sum(c.get('provider_send_observed') is True for c in calls),
        'not_sent': sum(c.get('status') == 'not_sent' for c in calls),
        'protocol_failed': sum(c.get('status') == 'protocol_failed' for c in calls),
        'unknown_settlement': bool(run.get('unknown_settlement')),
        'known_tokens': sum(c['usage']['total_tokens'] for c in known),
        'response_models': sorted({c['response_model'] for c in calls if c.get('response_model')}),
        'official_provider_evidence': bool(known) and all(str(c.get('response_model', '')).startswith('deepseek') for c in known)}


def render_offline(runs, summaries, gate):
    # Escape script delimiters before embedding untrusted code/model/event text.
    payload = json.dumps({'runs': runs, 'summaries': summaries, 'gate': gate}, ensure_ascii=False).replace('<', '\\u003c')
    return '''<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>AgentForge 实际工单证据</title>
<style>body{font:16px/1.6 "Microsoft YaHei",sans-serif;margin:0;color:#1f2d3d;background:#f2f7fc}header,main{max-width:1160px;margin:auto;padding:24px}h1,h2{color:#0b2e5c}nav{display:flex;gap:8px;flex-wrap:wrap}button,select,input{font:inherit;padding:8px}button{cursor:pointer}section{background:white;padding:20px;margin:18px 0;border:1px solid #bbd6ef}pre{white-space:pre-wrap;overflow-wrap:anywhere;background:#f5f6f8;padding:12px}small{color:#526273}a{color:#036db7}.tasks{display:flex;gap:10px;flex-wrap:wrap}.task{border-left:4px solid #036db7;padding:8px;background:#f2f7fc;max-width:300px}label{display:block}input[type=range]{width:100%}</style>
<header><h1>AgentForge 实际工单证据</h1><p>此页回看保存的真实记录，不发送模型请求、不执行命令、不再次应用文件。文件差异与源码是导出时的最终候选，事件时间轴按原始记录回放。</p><nav id="runs"></nav><p id="commit"></p></header>
<main><section><h2 id="title"></h2><p id="summary"></p><pre id="requirement"></pre><p id="receipt"></p><a id="raw">打开完整原始记录</a></section>
<section><h2>实际事件与协作</h2><label>事件位置 <input id="cursor" type="range" min="0"></label><button id="previous">上一事件</button> <button id="next">下一事件</button><p id="position"></p><div id="tasks" class="tasks"></div><pre id="event"></pre></section>
<section><h2>最终候选差异与真实命令</h2><pre id="diff"></pre><div id="commands"></div></section>
<section><h2>每次模型请求的来源与结算</h2><select id="call"></select><pre id="model"></pre></section></main>
<script type="application/json" id="evidence">''' + payload + '''</script><script>
'use strict';const data=JSON.parse(document.getElementById('evidence').textContent);const el=id=>document.getElementById(id);let selected=0;const pretty=v=>JSON.stringify(v,null,2);const show=(id,text)=>{el(id).textContent=text};
function model(){const r=data.runs[selected],c=r.model_calls||[];show('model',pretty(c[Number(el('call').value)]||{}))}
function timeline(){const r=data.runs[selected],events=r.events||[],at=Number(el('cursor').value),states=new Map();for(const event of events.slice(0,at+1)){const d=event.data||{};if(event.type==='plan_revision')for(const task of d.tasks||[])states.set(task.id,{...task});if(event.type==='dispatch'&&event.task_id){const original=(r.tasks||[]).find(t=>t.id===event.task_id)||{id:event.task_id};states.set(event.task_id,{...original,status:'running'})}if(event.type==='task_result'&&event.task_id){const task=states.get(event.task_id)||{id:event.task_id};states.set(event.task_id,{...task,status:d.status})}}el('tasks').replaceChildren();for(const task of states.values()){const node=document.createElement('div');node.className='task';node.textContent=task.id+' / '+task.status+' / 依赖 '+(task.depends_on||[]).join(', ');el('tasks').append(node)}show('position',events.length?'事件 '+(at+1)+' / '+events.length:'无事件');show('event',pretty(events[at]||{}))}
function select(index){selected=index;const r=data.runs[index],s=data.summaries[index];show('title',(s.accepted?'已签字应用工单':'保留的历史失败或停止工单')+' '+r.id);show('summary',r.summary||r.error||r.status);show('requirement',r.requirement);show('receipt','状态 '+r.status+'，请求记录 '+s.request_records+'，已知 tokens '+s.known_tokens+'，未发送 '+s.not_sent+'，协议失败 '+s.protocol_failed+'，未知结算 '+s.unknown_settlement);el('raw').href='runs/'+r.id+'/run.json';show('diff',pretty(r.diff));el('commands').replaceChildren();for(const command of r.commands||[]){const p=document.createElement('pre');p.textContent=pretty(command);el('commands').append(p)}el('cursor').max=String(Math.max(0,(r.events||[]).length-1));el('cursor').value=el('cursor').max;el('call').replaceChildren();(r.model_calls||[]).forEach((call,i)=>{const o=document.createElement('option');o.value=String(i);o.textContent=(i+1)+' '+call.agent_id+' '+call.status;el('call').append(o)});timeline();model()}
data.runs.forEach((run,i)=>{const b=document.createElement('button');b.textContent=run.id.slice(0,8)+' '+run.status;b.onclick=()=>select(i);el('runs').append(b)});show('commit','代码提交 '+data.gate.code_commit);el('cursor').oninput=timeline;el('previous').onclick=()=>{el('cursor').value=String(Math.max(0,Number(el('cursor').value)-1));timeline()};el('next').onclick=()=>{el('cursor').value=String(Math.min(Number(el('cursor').max),Number(el('cursor').value)+1));timeline()};el('call').onchange=model;if(data.runs.length)select(0);
</script></html>'''


def export_evidence(gate_path, output, run_ids, *, server='http://127.0.0.1:8011', data_root=None,
                    include_files=False, root=ROOT, transport=None):
    gate, output = load_gate(Path(gate_path), root), new_output(Path(output), root)
    if len(run_ids) != len(set(run_ids)) or any(not isinstance(i, str) or not RUN_ID.fullmatch(i) for i in run_ids):
        raise ValueError('Explicit unique 32-hex run IDs are required')
    if not set(gate['accepted_run_ids']).issubset(run_ids):
        raise ValueError('Every accepted run must be included in the evidence export')
    if include_files and data_root is None:
        raise ValueError('--include-files requires an explicit owned --data-root')
    if data_root is not None:
        data_root = Path(data_root).absolute()
        safe_path(Path(root).resolve(), data_root.relative_to(Path(root).resolve()).as_posix(), exists=False)
    with httpx.Client(base_url=loopback_server(server), timeout=60, follow_redirects=False,
                      trust_env=False, transport=transport) as client:
        runs = [read_run(client, identity) for identity in run_ids]
    accepted = set(gate['accepted_run_ids'])
    for run in runs:
        if run['id'] in accepted:
            accepted_run(run)
    temporary = output.with_name(output.name + '.building-' + uuid.uuid4().hex)
    new_output(temporary, root).mkdir(parents=True)
    try:
        summaries = []
        for run in runs:
            directory = temporary / 'runs' / run['id']
            dump(directory / 'run.json', run)
            summary = run_summary(run, run['id'] in accepted)
            if include_files:
                summary['source_files'] = copy_run_files(run, data_root, directory, required=run['id'] in accepted)
            summaries.append(summary)
        snapshots = copy_implementations(runs, data_root, temporary / 'implementations') if data_root else {
            'present': [], 'missing': [], 'not_requested': True}
        (temporary / 'index.html').write_text(render_offline(runs, summaries, gate), encoding='utf-8')
        dump(temporary / 'gate.json', gate)
        manifest = {'schema': 'agentforge-local-evidence-export@1', 'code_commit': gate['code_commit'],
            'exported_at': datetime.now(timezone.utc).isoformat(), 'run_ids': run_ids,
            'accepted_run_ids': gate['accepted_run_ids'], 'summaries': summaries,
            'implementation_snapshots': snapshots, 'files': tree_hashes(temporary)}
        dump(temporary / 'export-manifest.json', manifest)
        temporary.rename(output)
        return manifest
    except BaseException as exc:
        dump(temporary / 'EXPORT-FAILED.json', {'status': 'failed', 'error': type(exc).__name__, 'message': str(exc)})
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--gate', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--run-id', action='append', required=True)
    parser.add_argument('--server', default='http://127.0.0.1:8011')
    parser.add_argument('--data-root', type=Path)
    parser.add_argument('--include-files', action='store_true')
    args = parser.parse_args()
    value = export_evidence(args.gate.resolve(), args.output.resolve(), args.run_id, server=args.server,
        data_root=args.data_root.resolve() if args.data_root else None, include_files=args.include_files)
    print(json.dumps({'output': str(args.output), 'runs': len(value['run_ids']),
                      'accepted': len(value['accepted_run_ids'])}, ensure_ascii=False))


if __name__ == '__main__':
    main()
