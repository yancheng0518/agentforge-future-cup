"""Synthetic packaging only: no model, real project, or formal material is used.

All Git repositories, API ledgers, credentials and material bytes below are
maintainer-created fixtures under pytest's explicitly isolated temporary root.
"""
from __future__ import annotations

from copy import deepcopy
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import zipfile

import httpx
import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
sys.path.insert(0, str(SCRIPTS))
import export_local_workspace_evidence as export
import build_local_workspace_candidate as package


def git(root, *arguments):
    return subprocess.check_output(['git', '--no-optional-locks', '-C', str(root), *arguments],
                                   stderr=subprocess.STDOUT).decode('utf-8', errors='replace').strip()


def write(root, relative, value):
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(value if isinstance(value, bytes) else value.encode('utf-8'))
    return path


def test_explicit_node_maintainer_evidence_is_copied_without_execution(tmp_path):
    root = tmp_path / 'synthetic-node-evidence'
    root.mkdir()
    relative = '.agentforge/frozen/node/maintainer-private/acceptance.mjs'
    content = b'throw new Error("SYNTHETIC EVIDENCE MUST NOT EXECUTE");\n'
    original = write(root, relative, content)
    selected = package.supplemental_evidence(root, {'independent/node/acceptance.mjs': relative})
    assert selected == [('independent/node/acceptance.mjs', original)]
    destination = tmp_path / 'export' / selected[0][0]
    export.copy_checked(selected[0][1], destination)
    assert destination.read_bytes() == content
    assert export.sha256(destination) == export.sha256(original)


@pytest.fixture
def fixture(tmp_path):
    root = tmp_path / 'synthetic repository 中文'
    root.mkdir()
    for relative in package.REQUIRED_SOURCE:
        write(root, relative, 'SYNTHETIC SOURCE ONLY\n')
    write(root, 'README.md', 'Synthetic packaging fixture. Zero model calls.\n')
    write(root, '.env.example', 'DEEPSEEK_API_KEY=\n')
    write(root, '.env', 'SYNTHETIC-MUST-NOT-BE-PACKAGED\n')
    write(root, 'frontend/node_modules/leak.txt', 'SYNTHETIC DEPENDENCY')
    write(root, 'docs/个人发言稿.md', 'SYNTHETIC PRIVATE NOTE')
    write(root, 'frontend/dist/index.html', '<!doctype html><title>Synthetic UI</title>')
    write(root, 'frontend/dist/assets/main.js', 'console.log("synthetic")')
    git(root, 'init', '-q')
    git(root, 'add', '--', 'README.md', '.env.example', '.env', 'backend', 'frontend/package-lock.json',
        'frontend/node_modules/leak.txt', 'scripts', 'docs')
    git(root, '-c', 'user.name=Packaging QA', '-c', 'user.email=qa@example.invalid',
        'commit', '-qm', 'Synthetic fixture, not a product release')
    identities = [f'{index:032x}' for index in range(1, 6)]
    data_root = root / '.agentforge/test-data'
    runs = {}
    for identity in identities + [f'{6:032x}']:
        baseline = {'module.py': b'VALUE = 1\n', 'binary.bin': b'\x00\xff\x11',
                    'old-encoding.txt': '中文\r\n'.encode('gb18030')}
        candidate = {**baseline, 'module.py': b'VALUE = 2\n'}
        base = data_root / 'local-runs' / identity
        for kind, files in (('baseline', baseline), ('candidate', candidate)):
            for name, value in files.items():
                write(base / kind, name, value)
        before = {name: export.sha256(base / 'baseline' / name) for name in baseline}
        after = {name: export.sha256(base / 'candidate' / name) for name in candidate}
        fingerprint = export.manifest_fingerprint(after)
        runs[identity] = {'id': identity, 'status': 'applied', 'applied': True, 'baseline_ready': True,
            'unknown_settlement': False, 'requirement': 'SYNTHETIC FIXTURE, ZERO MODEL REQUESTS',
            'baseline_path': str(base / 'baseline'), 'candidate_path': str(base / 'candidate'),
            'baseline_manifest': {name: {'sha256': value} for name, value in before.items()},
            'diff': {'fingerprint': fingerprint, 'changes': [{'path': 'module.py', 'kind': 'edit',
                'before_sha256': before['module.py'], 'after_sha256': after['module.py'], 'diff': '-1\n+2\n'}]},
            'verified_fingerprint': fingerprint, 'review': {'passed': True, 'fingerprint': fingerprint},
            'application': {'state': 'committed', 'fingerprint': fingerprint},
            'commands': [{'status': 'passed', 'exit_code': 0, 'candidate_fingerprint': fingerprint,
                          'verification_eligible': True, 'output': 'SYNTHETIC RECEIPT'}],
            'model_calls': [{'status': 'accepted', 'usage_known': True, 'usage': {'total_tokens': 3},
                'provider_send_observed': True, 'response_model': 'deepseek-synthetic-declared-fixture'}],
            'events': [], 'tasks': [], 'execution_segments': []}
    failed = runs[f'{6:032x}']
    failed.update(status='failed', applied=False, review={}, commands=[])
    failed['model_calls'][0]['status'] = 'protocol_failed'
    materials = root / 'materials'
    mapping = {'01_项目介绍/项目介绍.pptx': 'deck.pptx', '02_文档/白皮书.pdf': 'whitepaper.pdf',
               '02_文档/技术方案.pdf': 'technical.pdf', '03_演示/介绍视频.mp4': 'video.mp4',
               '02_文档/安装与复现.md': 'install.md'}
    for name in mapping.values():
        write(materials, name, 'SYNTHETIC MATERIAL BYTES, NOT A REAL DELIVERABLE\n')
    gate = {'passed': True, 'code_commit': git(root, 'rev-parse', 'HEAD'),
            'accepted_run_ids': identities, 'materials': mapping, 'synthetic_fixture': True}
    gate_path = root / 'gate.json'
    export.dump(gate_path, gate)
    requests = []

    def handler(request):
        requests.append((request.method, request.url.path))
        assert request.method == 'GET'
        identity = request.url.path.rsplit('/', 1)[-1]
        return httpx.Response(200, json=runs[identity])

    return {'root': root, 'gate': gate, 'gate_path': gate_path, 'ids': identities, 'runs': runs,
            'data': data_root, 'materials': materials, 'requests': requests,
            'transport': httpx.MockTransport(handler)}


def evidence(fixture, name='evidence', *, include_files=True, extra=False):
    root = fixture['root']
    identities = fixture['ids'] + ([f'{6:032x}'] if extra else [])
    result = export.export_evidence(fixture['gate_path'], root / name, identities,
        data_root=fixture['data'], include_files=include_files, root=root, transport=fixture['transport'])
    return root / name, result


@pytest.mark.parametrize('value', ['../outside', '/absolute', 'C:/outside', 'a:stream', 'a/../b',
                                  'a//b', 'NUL', 'a/COM1.txt', 'a/trailing.', 'a/trailing ', 'a/*.py'])
def test_portable_relative_paths_reject_escape_and_windows_aliases(value):
    with pytest.raises(ValueError):
        export.relative_path(value)


@pytest.mark.parametrize('url', ['https://localhost:8011', 'http://example.com', 'http://u:p@localhost',
                                'http://localhost/path', 'http://localhost?secret=1'])
def test_remote_or_credentialled_api_is_never_contacted(url):
    with pytest.raises(ValueError):
        export.loopback_server(url)


def test_gate_is_commit_bound_and_validated_before_any_api_request(fixture):
    fixture['gate']['code_commit'] = '0' * 40
    export.dump(fixture['gate_path'], fixture['gate'])
    with pytest.raises(ValueError, match='current Git commit'):
        evidence(fixture)
    assert fixture['requests'] == [] and not (fixture['root'] / 'evidence').exists()


def test_export_is_get_only_preserves_failed_history_and_raw_project_bytes(fixture):
    path, result = evidence(fixture, extra=True)
    assert len(fixture['requests']) == 6 and all(method == 'GET' for method, _ in fixture['requests'])
    assert result['accepted_run_ids'] == fixture['ids']
    assert result['summaries'][-1]['status'] == 'failed' and not result['summaries'][-1]['accepted']
    for identity in fixture['ids']:
        assert json.loads((path / 'runs' / identity / 'run.json').read_text(encoding='utf-8')) == fixture['runs'][identity]
        assert (path / 'runs' / identity / 'candidate/binary.bin').read_bytes() == b'\x00\xff\x11'
        assert (path / 'runs' / identity / 'baseline/old-encoding.txt').read_bytes() == '中文\r\n'.encode('gb18030')
    assert sorted(result['implementation_snapshots']['segments_without_source_hash']) == sorted(result['run_ids'])


@pytest.mark.parametrize('mutation', ['unknown', 'sending', 'substitute', 'not_observed', 'wrong_apply', 'old_command'])
def test_accepted_gate_never_turns_bad_or_substitute_receipts_into_success(fixture, mutation):
    run = fixture['runs'][fixture['ids'][0]]
    if mutation == 'unknown': run['unknown_settlement'] = True
    elif mutation == 'sending': run['model_calls'][0]['status'] = 'sending'
    elif mutation == 'substitute': run['model_calls'][0]['response_model'] = 'qa-substitute'
    elif mutation == 'not_observed': run['model_calls'][0]['provider_send_observed'] = False
    elif mutation == 'wrong_apply': run['application']['fingerprint'] = 'f' * 64
    else: run['commands'][0]['candidate_fingerprint'] = 'f' * 64
    with pytest.raises(ValueError): evidence(fixture)
    assert not (fixture['root'] / 'evidence').exists()


def test_script_delimiters_in_model_or_requirement_text_remain_data(fixture):
    attack = '</script><img src=x onerror="globalThis.packagingLeak=1"><script>'
    fixture['runs'][fixture['ids'][0]]['requirement'] = attack
    path, _ = evidence(fixture)
    document = (path / 'index.html').read_text(encoding='utf-8')
    payload = document.split('<script type="application/json" id="evidence">', 1)[1].split('</script>', 1)[0]
    assert json.loads(payload)['runs'][0]['requirement'] == attack
    assert attack not in document and 'innerHTML' not in document
    class Tags(HTMLParser):
        def __init__(self): super().__init__(); self.tags = []
        def handle_starttag(self, tag, attrs): self.tags.append(tag)
    parser = Tags(); parser.feed(document)
    assert 'img' not in parser.tags and parser.tags.count('script') == 2


def test_missing_failed_source_is_explicit_but_missing_accepted_source_is_rejected(fixture):
    failed = f'{6:032x}'
    Path(fixture['runs'][failed]['candidate_path']).joinpath('module.py').unlink()
    _, result = evidence(fixture, extra=True)
    receipt = result['summaries'][-1]['source_files']
    assert receipt['files_exported'] is False and 'candidate/module.py' in receipt['missing_inputs']
    Path(fixture['runs'][fixture['ids'][0]]['candidate_path']).joinpath('module.py').unlink()
    with pytest.raises(ValueError, match='missing'):
        evidence(fixture, name='accepted-missing')


def test_snapshot_hash_is_checked_and_absence_is_not_fabricated(fixture):
    sources = [b'# synthetic engine\n', b'# synthetic store\n', b'# synthetic executor\n', b'# synthetic api\n']
    digest = __import__('hashlib').sha256(b''.join(sources)).hexdigest()
    for name, value in zip(export.SNAPSHOT_FILES, sources):
        write(fixture['data'] / 'implementations' / digest, name, value)
    missing = 'e' * 64
    fixture['runs'][fixture['ids'][0]]['execution_segments'] = [{'implementation_sha256': digest}, {'implementation_sha256': missing}]
    _, result = evidence(fixture)
    assert result['implementation_snapshots']['present'] == [digest]
    assert result['implementation_snapshots']['missing'] == [missing]
    write(fixture['data'] / 'implementations' / digest, export.SNAPSHOT_FILES[0], b'changed')
    with pytest.raises(ValueError, match='snapshot bytes'):
        evidence(fixture, name='changed-snapshot')


def test_explicit_maintainer_supplement_copies_but_private_keys_and_databases_do_not(fixture):
    root = fixture['root']
    maintainer = write(root, '.agentforge/verification-private/acceptance.py', '# synthetic public maintainer suite\n')
    selected = package.supplemental_evidence(root, {'maintainer/acceptance.py': maintainer.relative_to(root).as_posix()})
    assert selected == [('maintainer/acceptance.py', maintainer)]
    for relative in ('.agentforge/data/.env', '.agentforge/data/model.key',
                     '.agentforge/data/live.sqlite3', '.agentforge/data/个人发言稿.md'):
        write(root, relative, 'SYNTHETIC PRIVATE BYTES')
        with pytest.raises(ValueError):
            package.supplemental_evidence(root, {'unsafe/source.txt': relative})


def test_candidate_zip_has_relative_entry_hashes_exact_credentials_and_no_secrets(fixture):
    path, _ = evidence(fixture, extra=True)
    credential = write(fixture['root'], 'approved-qualification/证明.pdf', b'SYNTHETIC QUALIFICATION BYTES')
    original = write(fixture['root'], 'submission/original-formal.zip', b'KEEP ORIGINAL ZIP BYTES')
    output = fixture['root'] / '.agentforge/package-tooling-tests/candidate'
    receipt = package.build_candidate(fixture['gate_path'], fixture['materials'], path, output,
                                     credentials=[credential], root=fixture['root'])
    assert original.read_bytes() == b'KEEP ORIGINAL ZIP BYTES'
    archive = Path(receipt['archive'])
    assert export.sha256(archive) == receipt['sha256']
    with zipfile.ZipFile(archive) as stream:
        names = stream.namelist()
        prefix = names[0].split('/')[0] + '/'
        assert all(name.startswith(prefix) and '..' not in name.split('/') for name in names)
        assert stream.read(prefix + '06_资质/证明.pdf') == credential.read_bytes()
        assert any(name.endswith('/05_项目代码/.env.example') for name in names)
        assert not any('/node_modules/' in name or name.endswith('/.env') or '个人发言稿' in name for name in names)
        manifest = json.loads(stream.read(prefix + 'package-manifest.json'))
        for relative, digest in manifest['files'].items():
            assert __import__('hashlib').sha256(stream.read(prefix + relative)).hexdigest() == digest
        entry = stream.read(prefix + 'index.html').decode('utf-8')
        assert '05_项目代码' in entry and 'start-local-workspace.ps1 -Setup' in entry
    with pytest.raises(ValueError, match='overwrite'):
        package.build_candidate(fixture['gate_path'], fixture['materials'], path, output, root=fixture['root'])


@pytest.mark.parametrize('destination', ['index.html', 'INDEX.HTML', 'engineering-gate.json', '05_项目代码/README.md'])
def test_material_mapping_cannot_occupy_package_control_paths(fixture, destination):
    fixture['gate']['materials'][destination] = 'install.md'
    with pytest.raises(ValueError):
        package.mapped_materials(fixture['gate'], fixture['materials'])


def test_dirty_gated_source_or_modified_export_is_rejected(fixture):
    path, _ = evidence(fixture)
    write(fixture['root'], 'backend/agentforge/app.py', 'MODIFIED AFTER GATE')
    with pytest.raises(ValueError, match='gated commit'):
        package.build_candidate(fixture['gate_path'], fixture['materials'], path,
            fixture['root'] / '.agentforge/package-tooling-tests/dirty', root=fixture['root'])
    write(path, 'runs/' + fixture['ids'][0] + '/run.json', '{}')
    with pytest.raises(ValueError, match='SHA-256'):
        package.verify_export(path, fixture['gate'])


def test_summary_cannot_drift_from_raw_ledger_even_with_unchanged_file_hashes(fixture):
    path, manifest = evidence(fixture)
    manifest['summaries'][0]['known_tokens'] = 999999
    export.dump(path / 'export-manifest.json', manifest)
    with pytest.raises(ValueError, match='summary differs'):
        package.verify_export(path, fixture['gate'])


def test_formal_package_requires_candidate_files_not_only_model_assertions(fixture):
    path, _ = evidence(fixture, include_files=False)
    with pytest.raises(ValueError, match='baseline and candidate'):
        package.verify_export(path, fixture['gate'])


def test_link_or_junction_targets_are_not_exported(fixture):
    outside = fixture['root'].parent / 'outside-owned-fixture'
    outside.mkdir()
    write(outside, 'secret.txt', 'SYNTHETIC OUTSIDE')
    link = fixture['root'] / 'linked'
    if os.name == 'nt':
        env = {**os.environ, 'QA_LINK': str(link), 'QA_TARGET': str(outside)}
        result = subprocess.run(['powershell', '-NoProfile', '-Command',
            'New-Item -ItemType Junction -Path $env:QA_LINK -Target $env:QA_TARGET | Out-Null'],
            env=env, capture_output=True)
        assert result.returncode == 0
    else:
        link.symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match='Links|link'):
        export.safe_path(fixture['root'], 'linked/secret.txt')


@pytest.fixture(scope='module')
def portable(tmp_path_factory):
    root = tmp_path_factory.mktemp('portable-launcher')
    (root / 'scripts').mkdir()
    shutil.copyfile(SCRIPTS / 'start-local-workspace.ps1', root / 'scripts/start-local-workspace.ps1')
    write(root, 'backend/agentforge/app.py', '# SYNTHETIC APPLICATION')
    write(root, 'frontend/dist/index.html', '<title>synthetic</title>')
    subprocess.run([sys.executable, '-m', 'venv', '--without-pip', str(root / '.venv')], check=True,
                   capture_output=True)
    write(root, 'uvicorn.py', """import json,os,pathlib,sys
root=pathlib.Path(__file__).parent
(root/'launcher.json').write_text(json.dumps({'cwd':str(pathlib.Path.cwd()),'data':os.environ['AGENTFORGE_DATA_DIR'],'backend':os.environ['AGENTFORGE_DOCKER_BACKEND'],'port':os.environ['AGENTFORGE_UI_PORT'],'argv':sys.argv}),encoding='utf-8')
""")
    return root


@pytest.mark.skipif(os.name != 'nt', reason='PowerShell launcher is a Windows deliverable')
def test_portable_launcher_works_without_git_from_another_cwd_and_never_calls_wsl(portable, tmp_path):
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0)); port = sock.getsockname()[1]
    env = {**os.environ, 'AGENTFORGE_DOCKER_BACKEND': 'wsl'}
    result = subprocess.run(['powershell', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File',
        str(portable / 'scripts/start-local-workspace.ps1'), '-Port', str(port), '-DataDir', '.state'],
        cwd=tmp_path, env=env, capture_output=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    value = json.loads((portable / 'launcher.json').read_text(encoding='utf-8'))
    assert value['backend'] == 'native' and Path(value['cwd']) == portable
    assert Path(value['data']) == portable / '.state'
    assert value['argv'][-4:] == ['--host', '127.0.0.1', '--port', str(port)]
    assert not (portable / '.git').exists()


@pytest.mark.skipif(os.name != 'nt', reason='PowerShell launcher is a Windows deliverable')
def test_busy_port_is_reported_without_ending_the_owned_listener(portable):
    marker = portable / 'launcher.json'
    before = marker.read_bytes() if marker.exists() else None
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0)); sock.listen(1); port = sock.getsockname()[1]
        result = subprocess.run(['powershell', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File',
            str(portable / 'scripts/start-local-workspace.ps1'), '-Port', str(port)], capture_output=True, timeout=30)
        assert result.returncode != 0 and b'already in use' in result.stderr
        assert sock.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN) == 1
    assert (marker.read_bytes() if marker.exists() else None) == before
