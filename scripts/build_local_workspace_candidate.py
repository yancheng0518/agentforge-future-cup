"""Build a NEW local review candidate only after an engineering gate passes.

No original submission is overwritten. Personal speaking notes never enter this
package. Credentials are copied byte-for-byte only when explicitly named.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import html
import json
from pathlib import Path
import subprocess
from urllib.parse import quote
import uuid
import zipfile

from export_local_workspace_evidence import (ROOT, RUN_ID, accepted_run, copy_checked, dump,
    effective_manifests, is_link, load_gate, manifest_fingerprint, new_output, protected,
    relative_path, run_summary, safe_path, sha256, tree_hashes)


SOURCE_PREFIXES = ('acceptance/', 'backend/', 'benchmarks/', 'docs/', 'examples/',
                   'frontend/', 'knowledge/', 'sandbox/', 'scripts/', 'tests/')
SOURCE_ROOT_FILES = {'.env.example', '.gitattributes', '.gitignore', 'README.md',
                     'DESIGN.md', 'PRODUCT.md', 'pytest.ini'}
REQUIRED_SOURCE = {'backend/agentforge/app.py', 'backend/requirements-lock.txt',
                   'frontend/package-lock.json', 'scripts/start-local-workspace.ps1'}
REQUIRED_MATERIAL_SUFFIXES = {'.pptx': 1, '.pdf': 2, '.mp4': 1}
RESERVED_PACKAGE_FILES = {'index.html', 'engineering-gate.json', 'package-manifest.json'}
EVIDENCE_SUFFIXES = {'.json', '.xml', '.txt', '.log', '.md', '.html', '.png', '.jpg', '.jpeg',
                     '.py', '.mjs', '.zip', '.csv', '.sha256', '.pdf'}


def source_files(root):
    raw = subprocess.check_output(['git', '--no-optional-locks', '-C', str(root), 'ls-files', '-z'])
    selected = [value for value in raw.decode('utf-8').split('\0') if value and
                (value in SOURCE_ROOT_FILES or value.startswith(SOURCE_PREFIXES))]
    selected = [relative_path(value) for value in selected if not protected(value, private=True)]
    missing = REQUIRED_SOURCE - set(selected)
    if missing:
        raise ValueError('Required source files must be tracked before packaging: ' + ', '.join(sorted(missing)))
    dirty = subprocess.check_output(['git', '--no-optional-locks', '-C', str(root), 'diff',
        '--no-ext-diff', '--no-textconv', '--name-only', '-z', 'HEAD'])
    if set(selected) & set(dirty.decode('utf-8').split('\0')):
        raise ValueError('Selected source files differ from the gated commit')
    # dist is an explicitly approved build output, separate from the tracked tree.
    dist = safe_path(root, 'frontend/dist/index.html').parent
    built = []
    for path in dist.rglob('*'):
        if is_link(path):
            raise ValueError('A frontend build path is a link or junction')
        if path.is_file():
            relative = path.relative_to(root).as_posix()
            if protected(relative, private=True):
                raise ValueError('A frontend build contains a protected path')
            built.append(relative)
    return sorted(set(selected + built))


def verify_export(evidence, gate):
    manifest = json.loads(safe_path(evidence, 'export-manifest.json').read_text(encoding='utf-8'))
    if manifest.get('code_commit') != gate['code_commit'] or set(manifest.get('accepted_run_ids', [])) != set(gate['accepted_run_ids']):
        raise ValueError('Evidence and engineering gate do not describe the same candidate')
    expected = manifest.get('files')
    if not isinstance(expected, dict) or 'index.html' not in expected or 'gate.json' not in expected:
        raise ValueError('Evidence export is incomplete')
    actual = tree_hashes(evidence)
    if set(actual) != set(expected) | {'export-manifest.json'}:
        raise ValueError('Evidence files changed after export')
    for relative, digest in expected.items():
        if actual[relative] != digest:
            raise ValueError('Evidence SHA-256 mismatch')
    identities = manifest.get('run_ids')
    if (not isinstance(identities, list) or any(not isinstance(i, str) or not RUN_ID.fullmatch(i) for i in identities)
            or len(identities) != len(set(identities)) or not set(gate['accepted_run_ids']).issubset(identities)):
        raise ValueError('Evidence run identities are incomplete or invalid')
    summaries = manifest.get('summaries')
    if not isinstance(summaries, list) or len(summaries) != len(identities):
        raise ValueError('Evidence summaries do not match its run identities')
    for identity, summary in zip(identities, summaries):
        raw = json.loads(safe_path(evidence, 'runs/' + identity + '/run.json').read_text(encoding='utf-8'))
        if not isinstance(raw, dict) or raw.get('id') != identity:
            raise ValueError('Evidence raw identity is inconsistent')
        expected_summary = run_summary(raw, identity in gate['accepted_run_ids'])
        if not isinstance(summary, dict) or any(summary.get(key) != value for key, value in expected_summary.items()):
            raise ValueError('Evidence summary differs from its raw recorded ledger')
        if identity in gate['accepted_run_ids']:
            accepted_run(raw)
            sources = summary.get('source_files') or {}
            if sources.get('files_exported') is not True:
                raise ValueError('Accepted review cases require their verified baseline and candidate files')
            for kind, files in zip(('baseline', 'candidate'), effective_manifests(raw)):
                if sources.get(kind) != files:
                    raise ValueError('Source manifest differs from its raw run')
                for relative, digest in files.items():
                    path = safe_path(evidence, 'runs/' + identity + '/' + kind + '/' + relative_path(relative))
                    if sha256(path) != digest:
                        raise ValueError('Verified project bytes differ from their recorded candidate')
            if manifest_fingerprint(sources['candidate']) != raw['diff']['fingerprint']:
                raise ValueError('Candidate project fingerprint is inconsistent')
    return manifest


def mapped_materials(gate, materials):
    mapping = gate.get('materials')
    if not isinstance(mapping, dict) or not mapping:
        raise ValueError('gate.materials must explicitly map package paths to material paths')
    selected, counts = [], {}
    for destination, source in mapping.items():
        destination, source = relative_path(destination), relative_path(source)
        if (destination.split('/')[0] in ('04_验证与证据', '05_项目代码', '06_资质')
                or destination.casefold() in RESERVED_PACKAGE_FILES):
            raise ValueError('Materials cannot overwrite reserved package directories')
        if protected(destination, private=True) or protected(source, private=True):
            raise ValueError('Private notes or secrets cannot enter the formal candidate')
        path = safe_path(materials, source)
        suffix = path.suffix.casefold()
        counts[suffix] = counts.get(suffix, 0) + 1
        selected.append((destination, path))
    if len({destination.casefold() for destination, _ in selected}) != len(selected):
        raise ValueError('Material destination paths collide')
    if any(counts.get(suffix, 0) < minimum for suffix, minimum in REQUIRED_MATERIAL_SUFFIXES.items()):
        raise ValueError('Candidate requires a PPTX, two PDFs and an MP4 introduction')
    if not any(path.suffix.casefold() in ('.md', '.html') for _, path in selected):
        raise ValueError('Candidate requires a local installation/reproduction guide')
    return selected


def supplemental_evidence(root, mapping):
    """Only explicitly listed review evidence may cross the ignored-data edge."""
    if not isinstance(mapping, dict):
        raise ValueError('gate.evidence_files must be an explicit path mapping')
    selected = []
    for destination, relative in mapping.items():
        destination, relative = relative_path(destination), relative_path(relative)
        parts = Path(relative).parts
        # Permit the approved data directory itself, never all of its contents.
        checked = '/'.join(parts[1:]) if parts and parts[0] == '.agentforge' else relative
        if protected(destination, private=True) or protected(checked, private=True):
            raise ValueError('Private or protected supplemental evidence is forbidden')
        if Path(relative).suffix.casefold() not in EVIDENCE_SUFFIXES:
            raise ValueError('Supplemental evidence format is not allowed')
        selected.append((destination, safe_path(root, relative)))
    if len({destination.casefold() for destination, _ in selected}) != len(selected):
        raise ValueError('Supplemental evidence destination paths collide')
    return selected


def review_entry(gate, materials, credentials):
    links = ''.join('<li><a href="' + quote(destination, safe='/') + '">' + html.escape(destination) + '</a></li>'
                    for destination, _ in materials)
    proofs = ''.join('<li><a href="06_%E8%B5%84%E8%B4%A8/' + quote(path.name) + '">' + html.escape(path.name) + '</a></li>'
                     for path in credentials)
    independent = ''.join('<li><a href="' + quote('04_验证与证据/' + destination, safe='/') + '">' +
                          html.escape(destination) + '</a></li>'
                          for destination in sorted(gate.get('evidence_files', {}))
                          if destination == 'independent/engineering-acceptance-20261202.json' or
                          destination.endswith('/post-apply-independent-acceptance.json'))
    return '''<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>AgentForge 本地工作区候选评审入口</title>
<style>body{max-width:1040px;margin:40px auto;padding:0 24px;font:17px/1.7 "Microsoft YaHei",sans-serif;color:#1f2d3d;background:#f2f7fc}h1,h2{color:#0b2e5c}section{padding:22px;background:white;margin:22px 0}a{color:#036db7}code{overflow-wrap:anywhere}</style>
<h1>AgentForge 本地工作区候选评审入口</h1><p>本包为本地重构候选。历史失败、预算受阻及恢复记录保留在证据中；未对外提交。</p><p>代码提交 <code>''' + html.escape(gate['code_commit']) + '''</code></p>
<section><h2>项目材料</h2><ul>''' + links + '''</ul></section>
<section><h2>真实工单与独立验收</h2><p><a href="04_%E9%AA%8C%E8%AF%81%E4%B8%8E%E8%AF%81%E6%8D%AE/index.html">打开离线工单事件、模型来源、差异和真实命令记录</a></p><p><a href="04_%E9%AA%8C%E8%AF%81%E4%B8%8E%E8%AF%81%E6%8D%AE/export-manifest.json">导出清单与边界</a></p><ul>''' + independent + '''</ul></section>
<section><h2>部署与实跑</h2><p>先阅读随包安装与复现说明。在 <code>05_项目代码</code> 中执行 <code>powershell -ExecutionPolicy Bypass -File .\\scripts\\start-local-workspace.ps1 -Setup</code>。服务仅监听127.0.0.1，默认端口8011，数据写入包内独立的.agentforge/local-workspace-data。端口占用时指定-Port，启动器不会结束其他进程。</p><p>模型Key由部署者通过受支持的环境来源提供；本包不含Key。未配置Key时仍可查看离线证据。新本地项目命令使用明确许可的本机权限，默认启动不访问原WSL。</p></section>
<section><h2>完整性</h2><p><a href="package-manifest.json">全部文件SHA-256清单</a></p><p><a href="engineering-gate.json">独立工程门控记录</a></p></section>''' + ('<section><h2>原样保存的参赛资质</h2><ul>' + proofs + '</ul></section>' if proofs else '') + '</html>'


def build_candidate(gate_path, materials, evidence, output_dir, *, credentials=(), root=ROOT):
    root = Path(root).resolve()
    gate = load_gate(Path(gate_path), root)
    output_dir = new_output(Path(output_dir), root)
    if output_dir.relative_to(root).parts[:2] not in (('submission', 'local-workspace-20261201'), ('.agentforge', 'package-tooling-tests')):
        raise ValueError('Candidate output must stay in the dedicated release or synthetic-test directory')
    for directory in (materials, evidence):
        safe_path(root, Path(directory).absolute().relative_to(root).as_posix(), exists=False)
    materials, evidence = Path(materials).absolute(), Path(evidence).absolute()
    selected_materials = mapped_materials(gate, materials)
    exported = verify_export(evidence, gate)
    source = source_files(root)
    supplements = supplemental_evidence(root, gate.get('evidence_files', {}))
    selected_credentials = []
    for value in credentials:
        path = Path(value).absolute()
        path = safe_path(root, path.relative_to(root).as_posix())
        if path.suffix.casefold() not in ('.pdf', '.png', '.jpg', '.jpeg', '.docx') or protected(path.name):
            raise ValueError('Only explicitly named regular qualification documents/images are supported')
        selected_credentials.append(path)
    if len({p.name.casefold() for p in selected_credentials}) != len(selected_credentials):
        raise ValueError('Qualification filenames collide')
    temporary = output_dir.with_name(output_dir.name + '.building-' + uuid.uuid4().hex)
    new_output(temporary, root).mkdir(parents=True)
    package = temporary / 'AgentForge-本地工作区候选'
    package.mkdir()
    try:
        for destination, path in selected_materials:
            copy_checked(path, package / destination)
        for relative in source:
            copy_checked(safe_path(root, relative), package / '05_项目代码' / relative)
        for relative in sorted(tree_hashes(evidence)):
            copy_checked(safe_path(evidence, relative), package / '04_验证与证据' / relative)
        for destination, path in supplements:
            copy_checked(path, package / '04_验证与证据' / destination)
        for path in selected_credentials:
            copy_checked(path, package / '06_资质' / path.name)
        dump(package / 'engineering-gate.json', gate)
        (package / 'index.html').write_text(review_entry(gate, selected_materials, selected_credentials), encoding='utf-8')
        manifest = {'schema': 'agentforge-local-review-candidate@1', 'code_commit': gate['code_commit'],
            'created_at': datetime.now(timezone.utc).isoformat(), 'accepted_run_ids': gate['accepted_run_ids'],
            'included_run_ids': exported['run_ids'], 'source_selection': source,
            'credentials': {path.name: sha256(path) for path in selected_credentials}, 'files': tree_hashes(package)}
        dump(package / 'package-manifest.json', manifest)
        archive_name = 'AgentForge-本地工作区-候选-' + gate['code_commit'][:12] + '.zip'
        archive = temporary / archive_name
        with zipfile.ZipFile(archive, 'x', compression=zipfile.ZIP_DEFLATED, compresslevel=6) as stream:
            for relative in sorted(tree_hashes(package)):
                info = zipfile.ZipInfo(package.name + '/' + relative, date_time=(1980, 1, 1, 0, 0, 0))
                info.compress_type = zipfile.ZIP_DEFLATED
                info.external_attr = 0o100644 << 16
                stream.writestr(info, safe_path(package, relative).read_bytes())
        digest = sha256(archive)
        (temporary / (archive_name + '.sha256')).write_text(digest + '  ' + archive_name + '\n', encoding='utf-8')
        temporary.rename(output_dir)
        return {'archive': str(output_dir / archive_name), 'sha256': digest,
                'review_entry': str(output_dir / package.name / 'index.html'), 'files': len(manifest['files']) + 1}
    except BaseException as exc:
        dump(temporary / 'PACKAGE-FAILED.json', {'status': 'failed', 'error': type(exc).__name__, 'message': str(exc)})
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--gate', required=True, type=Path)
    parser.add_argument('--materials', required=True, type=Path)
    parser.add_argument('--evidence', required=True, type=Path)
    parser.add_argument('--output-dir', required=True, type=Path)
    parser.add_argument('--credential', action='append', default=[], type=Path)
    args = parser.parse_args()
    print(json.dumps(build_candidate(args.gate.resolve(), args.materials.resolve(), args.evidence.resolve(),
        args.output_dir.resolve(), credentials=[path.resolve() for path in args.credential]), ensure_ascii=False))


if __name__ == '__main__':
    main()
