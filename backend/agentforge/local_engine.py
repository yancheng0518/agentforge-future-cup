"""On-demand, observable multi-agent development for real local directories."""
from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
import time
import uuid

from .autonomous_scheduler import AutonomousScheduler
from .autonomous_admission import AutonomousAdmission
from .local_execution import LocalCommandRunner, command_argv
from .local_workspace import _relative
from .runtime import (ModelRequestBoundary, ModelRequestNotSent, ProviderHTTPError,
                      model_request_boundary, post_model_in_thread,
                      official_model_options, provider_response_evidence)


PROMPT = '''You are AgentForge's main software-development agent for a real local project.
Respond with one JSON object containing action and arguments. Never claim tests ran.
Always use {"action":"NAME","arguments":{...}}. Put summary and passed inside
arguments, never at the top level of the response.
Use tools to observe before editing. No full-project source is supplied. Search and
read only relevant line ranges. Respect the user's requirement and supplements.
The default is intelligent multi-agent collaboration: after investigation and BEFORE
editing, delegate concrete implementation and regression-test work to scoped workers.
Use at least two useful tasks when implementation and tests touch different files;
choose the task titles and scopes dynamically. Do not do every edit yourself.
Specify exact read_paths/write_paths and dependencies. Inspect
worker results, revise the plan when needed, and run real Python/Node regression tests.
The task_graph is persisted across stops/restarts. Do not resend succeeded work.
Explicitly supersede interrupted/failed tasks when replacing them with new tasks;
inspect the current candidate first because interrupted workers may have made edits.
Actions (arguments):
list {path:"",offset:0,limit:100}; search {q:"keyword",path:"",limit:30};
read {path:"file",start_line:1,start_column:0,limit:120}; git {}; diff {};
git {} returns original repository status metadata without source bodies.
git {path:"file",offset:0,limit:12000} reads a page of that original file's Git diff;
continue using next_cursor. diff {} instead reviews the isolated candidate changes.
For a truncated long line continue with next_start_line AND next_start_column.
delegate {tasks:[{id:"unique-id",title:"specific instruction",read_paths:["file"],
 write_paths:["file"],depends_on:[],priority:0}]};
revise {supersede:["failed-or-pending-id"],reason:"why replaced",tasks:[new tasks]};
If an existing successful repair already replaces the failed work, revise may use
tasks:[] to supersede obsolete failures without creating redundant work.
edit {operations:[{op:"replace",path:"file",old:"exact text",new:"replacement",
 expected_sha256:"hash from read"}]}; create uses op:"create",content; delete uses
op:"delete"; rename uses op:"rename",path,to. All write operations belong inside the
edit action's operations array. Example create:
{"action":"edit","arguments":{"operations":[{"op":"create","path":"test_new.py","content":"..."}]}}.
All edits need current hash except create.
command {argv:["python","-m","unittest","discover","-v"],timeout:60};
finish {summary:"actual result",passed:true,issues:[]}.
Finish only after actual commands pass for the current candidate and read the diff tool.
Failed tests need investigation and repair. Host commands require explicit user permission.
Do not execute arbitrary shell strings. Avoid dependencies unless necessary; report missing
dependencies honestly. Python/Node are supported execution entry points. Binary files and
other encodings must be preserved. Never read secrets, .env, credentials, or ignored paths.
'''

WORKER_PROMPT = '''You are AgentForge's scoped software-development worker.
Respond with one JSON object with action and arguments. Investigate the assigned
task using relevant fragments; no whole-project source is supplied. Keep existing
behavior unless the requirement changes it. Do not claim tests ran.
Only use list/search/read/edit and finish actions. Read and write ONLY the exact paths
in your task's read_paths/write_paths. Do not delegate or run commands. Make local edits
using exact replacements with current expected_sha256; create/delete/rename need the
same scope checks. Finish with {action:"finish",arguments:{summary:"actual work",passed:true}}.
Actions: read {path,start_line,limit}, search {q,path,limit}, list {path,offset,limit},
edit {operations:[{op:"replace",path,old,new,expected_sha256}]}; create {op:"create",path,content},
delete {op:"delete",path,expected_sha256}, rename {op:"rename",path,to,expected_sha256}.
'''


class LocalPaused(Exception):
    pass


def charged_tokens(call):
    """Keep legacy known usage and active reservations in the same ledger."""
    usage = call.get('usage', {}).get('total_tokens')
    known = usage if type(usage) is int and usage >= 0 else 0
    charge = call.get('budget_charge_tokens')
    if type(charge) is int and charge >= 0:
        return max(charge, known)
    if type(usage) is int and usage >= 0:
        return usage
    reserved = call.get('reserved_tokens')
    return reserved if type(reserved) is int and reserved >= 0 else 0


class LocalWorkspaceEngine:
    def __init__(self, store, runtime, admission=None):
        self.store, self.runtime = store, runtime
        self.tasks = {}
        self.boundaries = {}
        self.scheduler = AutonomousScheduler(uuid.uuid4().hex)
        self.commands = LocalCommandRunner()
        self.capacity = asyncio.Semaphore(3)
        self.admission = admission or AutonomousAdmission()
        self.leases = {}
        sources = [Path(__file__), Path(__file__).with_name('local_workspace.py'),
                   Path(__file__).with_name('local_execution.py'), Path(__file__).with_name('local_api.py')]
        self.implementation_sha256 = hashlib.sha256(b''.join(path.read_bytes() for path in sources)).hexdigest()
        snapshot = self.store.data_dir / 'implementations' / self.implementation_sha256
        snapshot.mkdir(parents=True, exist_ok=True)
        for path in sources:
            target = snapshot / path.name
            if not target.exists():
                target.write_bytes(path.read_bytes())

    def recover(self):
        for workspace in self.store.list_workspaces():
            for run in self.store.list_runs(workspace['id']):
                if run['status'] in ('queued', 'running', 'stopping'):
                    calls = run.get('model_calls', [])
                    unknown = run.get('unknown_settlement', False)
                    for call in calls:
                        if call['status'] == 'sending':
                            call.update(status='outcome_unknown', usage_known=False)
                            unknown = True
                    commands = run.get('commands', [])
                    for command in commands:
                        if command['status'] == 'running':
                            command['status'] = 'interrupted'
                    graph = run.get('tasks', [])
                    for task in graph:
                        if task['status'] == 'running':
                            task['status'] = 'interrupted'
                    self.store.update_run(run['id'], status='interrupted', model_calls=calls,
                        commands=commands, tasks=graph, unknown_settlement=unknown,
                        summary='服务重启中断；保留候选和记录，未重发任何请求')
                    self.event(run['id'], 'interrupted', '服务重启，已保留在途状态',
                               data={'unknown_settlement': unknown})

    def event(self, run_id, kind, message, agent_id='main', task_id=None, data=None):
        return self.store.event(run_id, kind, message, agent_id=agent_id, task_id=task_id, data=data or {})

    def start(self, run_id, lease=None):
        if run_id in self.tasks and not self.tasks[run_id].done():
            return
        lease = lease or self.admission.acquire('local_workspace')
        self.leases[run_id] = lease
        coroutine = self._drive(run_id)
        try:
            run = self.store.get_run(run_id)
            segment = {'id': uuid.uuid4().hex, 'implementation_sha256': self.implementation_sha256,
                       'prompt_version': 'local-agent@5', 'model': self.runtime.settings['model'],
                       'base_url': self.runtime.settings['base_url'], 'allow_commands': run.get('allow_commands', False),
                       'budget_tokens_limit': run.get('budget_tokens_limit', 240000)}
            self.store.update_run(run_id, execution_segments=run.get('execution_segments', []) + [segment])
            self.event(run_id, 'execution_segment', '记录本次执行实现与模型配置', data=segment)
            job = asyncio.create_task(coroutine)
        except BaseException:
            coroutine.close()
            self.leases.pop(run_id, None)
            self.admission.release(lease)
            raise
        self.tasks[run_id] = job

        def settled(done):
            if self.leases.get(run_id) == lease:
                self.leases.pop(run_id, None)
                self.admission.release(lease)
            if done.cancelled():
                self.store.update_run(run_id, status='interrupted', summary='本地执行被取消，候选和在途证据已保留')
        job.add_done_callback(settled)

    async def stop(self, run_id):
        run = self.store.get_run(run_id)
        if run['status'] in ('applied', 'stopped'):
            return run
        self.store.update_run(run_id, status='stopping', stop_requested=True)
        for boundary in self.boundaries.get(run_id, []):
            boundary.cancel()
        await self.commands.terminate(run_id)
        self.event(run_id, 'stop_requested', '收到停止请求，等待在途调用结算')
        if run_id not in self.tasks or self.tasks[run_id].done():
            self.store.update_run(run_id, status='stopped', summary='任务已停止，候选保留')
        return self.store.get_run(run_id)

    async def close(self):
        for run_id, task in list(self.tasks.items()):
            if not task.done():
                await self.stop(run_id)
        await asyncio.gather(*self.tasks.values(), return_exceptions=True)

    def resume(self, run_id, allow_commands=None, max_tokens=None):
        run = self.store.get_run(run_id)
        if run.get('unknown_settlement'):
            raise ValueError('在途模型用量或结果未知，保留现场；不能自动重发')
        if run.get('baseline_ready') is not True:
            raise ValueError('目录基线不完整，不能恢复部分候选；请新建任务')
        if run['status'] not in ('stopped', 'interrupted', 'blocked', 'failed', 'waiting_permission', 'needs_review'):
            raise ValueError('当前状态不能恢复')
        if any(other['id'] != run_id and other['status'] in ('preparing', 'queued', 'running', 'stopping')
               for other in self.store.list_runs(run['workspace_id'])):
            raise ValueError('该本地工作区已有活动任务')
        if any(item.get('status') in ('running', 'interrupted') for item in run.get('commands', [])):
            raise ValueError('存在未核对的中断命令，不能自动重跑；请检查候选并新建任务')
        if max_tokens is not None:
            if type(max_tokens) is not int or not 16000 <= max_tokens <= 1000000:
                raise ValueError('工单 token 预算须为 16000 至 1000000 的整数')
            used = sum(charged_tokens(call) for call in run.get('model_calls', []))
            if max_tokens <= used:
                raise ValueError('新预算必须高于已记账用量；历史消耗不会清零')
        changes = {'status': 'queued', 'stop_requested': False}
        if allow_commands is not None:
            changes['allow_commands'] = allow_commands
        if max_tokens is not None:
            changes['budget_tokens_limit'] = max_tokens
        lease = self.admission.acquire('local_workspace_resume')
        try:
            self.store.update_run(run_id, **changes)
            if max_tokens is not None and max_tokens != run.get('budget_tokens_limit', 240000):
                self.event(run_id, 'budget_adjusted', '用户明确调整工单预算后继续', 'user', data={
                    'previous_limit': run.get('budget_tokens_limit', 240000), 'new_limit': max_tokens,
                    'previous_usage_tokens': used, 'reason': 'explicit_resume_input'})
            self.event(run_id, 'resumed', '保留候选、成功任务和历史工具观察后继续')
            self.start(run_id, lease)
        except BaseException:
            self.admission.release(lease)
            raise
        return self.store.get_run(run_id)

    def _check(self, run_id):
        run = self.store.get_run(run_id)
        if run.get('stop_requested'):
            raise LocalPaused('任务已停止')
        if run.get('unknown_settlement'):
            raise LocalPaused('模型结算未知，已暂停')
        return run

    def _redact(self, value):
        secret = self.runtime.settings.get('api_key', '')
        content = json.dumps(value, ensure_ascii=False)
        if secret:
            content = content.replace(secret, '[REDACTED]')
        return json.loads(content)

    async def request(self, run_id, agent_id, prompt, observations, task=None, retry_of=None):
        run = self._check(run_id)
        calls = run.get('model_calls', [])
        token_limit = run.get('budget_tokens_limit', 240000)
        spent = sum(charged_tokens(call) for call in calls)
        if len(calls) >= 60 or spent >= token_limit:
            raise LocalPaused('已达到本工单模型预算，候选和全部记录保留')
        context = {'requirement': run['requirement'], 'messages': run.get('messages', []),
                   'task': {key: value for key, value in task.items() if key not in ('observations', 'result')} if task else None,
                   'observations': observations}
        if task is None:
            context['task_graph'] = [{
                'id': item['id'], 'title': item.get('title', '')[:400], 'status': item['status'],
                'read_paths': item.get('read_paths', []), 'write_paths': item.get('write_paths', []),
                'depends_on': item.get('depends_on', []),
                'result_summary': str((item.get('result') or {}).get('summary', (item.get('result') or {}).get('error', '')))[:1000]
            } for item in run.get('tasks', [])]
        # Trim complete oldest observations, never silently truncate a source fragment.
        context_budget_bytes = min(80000, max(0, token_limit - spent - 12288))
        removed = 0
        while len(json.dumps(context, ensure_ascii=False).encode('utf-8')) > context_budget_bytes and len(context['observations']) > 1:
            context['observations'] = context['observations'][1:]
            removed += 1
        if len(json.dumps(context, ensure_ascii=False).encode('utf-8')) > 80000:
            raise ValueError('单次相关片段超过 80000 字节，请减小读取范围')
        identity = uuid.uuid4().hex
        reservation = len(json.dumps(context, ensure_ascii=False).encode('utf-8')) + 12288
        if spent + reservation > token_limit:
            raise LocalPaused('模型输入和输出预算预留不足，保留候选')
        record = {'id': identity, 'agent_id': agent_id, 'task_id': task and task['id'],
                  'status': 'sending', 'usage_known': False, 'context_bytes': len(json.dumps(context, ensure_ascii=False).encode('utf-8')),
                  'removed_observations': removed, 'sources': self._redact(context), 'usage': {},
                  'reserved_tokens': reservation, 'prompt_version': 'local-agent@5', 'retry_of': retry_of,
                  'budget_tokens_limit': token_limit, 'context_budget_bytes': context_budget_bytes,
                  'omission_reason': 'remaining_token_budget' if context_budget_bytes < 80000 else 'context_byte_limit'}
        calls.append(record)
        self.store.update_run(run_id, model_calls=calls)
        self.event(run_id, 'model_request', '按需上下文已登记，准备模型调用', agent_id,
                   record['task_id'], {'id': identity, 'context_bytes': record['context_bytes'],
                                       'removed_observations': removed})
        boundary = ModelRequestBoundary()
        self.boundaries.setdefault(run_id, []).append(boundary)
        token = model_request_boundary.set(boundary)
        payload = {'model': self.runtime.settings['model'], 'messages': [
            {'role': 'system', 'content': prompt}, {'role': 'user', 'content': json.dumps(context, ensure_ascii=False)}],
            'response_format': {'type': 'json_object'}, 'max_tokens': 4096,
            **official_model_options(self.runtime.settings)}
        failure = None
        response = None
        try:
            async with self.capacity:
                self._check(run_id)
                response = await post_model_in_thread(self.runtime._post, payload)
            record.update(provider_response_evidence(response, self.runtime.settings.get('api_key', '')))
            record.update(status='response_received', usage_known='total_tokens' in record['usage'])
            choice = response['choices'][0]
            if choice.get('finish_reason') == 'length':
                raise ValueError('模型输出被本次输出上限截断')
            raw = choice['message']['content']
            record['content'] = self._redact(raw)
            output = json.loads(raw)
            if not isinstance(output, dict) or not isinstance(output.get('action'), str) or not isinstance(output.get('arguments'), dict):
                raise ValueError('模型动作必须是 action/arguments JSON 对象')
            record['status'] = 'accepted'
        except (ModelRequestNotSent, LocalPaused) as exc:
            record.update(status='not_sent', error=str(exc), usage_known=True)
            failure = LocalPaused(str(exc))
        except asyncio.CancelledError:
            boundary.cancel()
            unsent = boundary.timing().get('provider_send_observed') is False
            record.update(status='not_sent' if unsent else 'outcome_unknown',
                          usage_known=unsent, error='执行协程被取消，远端响应和用量尚未核对' if not unsent else '发送前取消')
            failure = asyncio.CancelledError(record['error'])
        except ProviderHTTPError as exc:
            record.update(status='provider_rejected', error=str(exc), http_status=exc.status)
            failure = exc
        except (ValueError, KeyError, TypeError, IndexError) as exc:
            record.update(status='protocol_failed', error=str(exc), failure_kind='model_protocol',
                          retry_scheduled=retry_of is None and record.get('usage_known') is True)
            failure = exc
        except Exception as exc:
            record.update(status='outcome_unknown', error=str(exc))
            failure = exc
        finally:
            record['budget_charge_tokens'] = record.get('usage', {}).get('total_tokens', 0 if record['status'] == 'not_sent' else reservation)
            record['reserved_tokens'] = 0
            record.update(boundary.timing())
            model_request_boundary.reset(token)
            self.boundaries[run_id].remove(boundary)
            # Merge by id because parallel workers may have registered another call.
            current = self.store.get_run(run_id).get('model_calls', [])
            current = [record if c['id'] == identity else c for c in current]
            unknown = any(not c.get('usage_known') and c['status'] not in ('sending', 'not_sent') for c in current)
            self.store.update_run(run_id, model_calls=current, unknown_settlement=unknown)
            self.event(run_id, 'model_response', '模型调用已记录', agent_id, record['task_id'],
                       {k: v for k, v in record.items() if k not in ('content', 'sources')})
        if failure:
            if record.get('retry_scheduled'):
                self._check(run_id)
                self.event(run_id, 'format_retry', '模型格式错误，用量已结算；执行一次格式重试', agent_id,
                           record['task_id'], {'previous_request_id': identity, 'error': record.get('error')})
                feedback = {'action': 'protocol_retry', 'result': {
                    'error': record.get('error'), 'previous_response': record.get('content'),
                    'instruction': 'Return exactly ONE JSON object with action and arguments. No Markdown, XML tags, trailing markers or other text. This is only a format retry, not a code repair.'}}
                return await self.request(run_id, agent_id, prompt, observations + [feedback], task, retry_of=identity)
            if record['status'] == 'protocol_failed':
                if not record.get('usage_known'):
                    raise ValueError('模型响应格式无效且用量未知，已暂停核对；保留原响应，未自动重试，候选未应用。详情：' + str(failure)) from None
                raise ValueError('模型响应格式无效，一次格式重试后仍未通过；已保留原响应和用量，候选未应用。详情：' + str(failure)) from None
            raise failure
        self._check(run_id)
        output['_message_ids'] = [message['id'] for message in context['messages']]
        return output

    def _candidate(self, run_id):
        return Path(self.store.get_run(run_id)['candidate_path'])

    def _tools(self, run_id, action, args, task=None, actor=None):
        run = self._check(run_id)
        args = dict(args)
        if action in ('create', 'replace', 'delete', 'rename'):
            args = {'operations': [{**args, 'op': action}]}
            action = 'edit'
        if 'path' in args:
            args['path'] = _relative(args['path'], empty=action in ('list', 'search'))
        if action == 'edit':
            args['operations'] = [dict(op) for op in args.get('operations', [])]
            for op in args['operations']:
                op['path'] = _relative(op['path'])
                for key in ('to', 'new_path'):
                    if key in op:
                        op[key] = _relative(op[key])
        agent = actor or (task['id'] if task else 'main')
        permitted = set(task.get('read_paths', []) + task.get('write_paths', [])) if task else None
        if task and action in ('read', 'edit'):
            paths = [args.get('path')] if action == 'read' else [p for op in args.get('operations', []) for p in [op.get('path'), op.get('to'), op.get('new_path')] if p]
            allowed = permitted if action == 'read' else set(task['write_paths'])
            if any(path.casefold() not in {p.casefold() for p in allowed} for path in paths):
                raise ValueError('子 Agent 请求超出冻结文件权限')
        self.event(run_id, 'tool_started', action, agent, task and task['id'], {'arguments': args})
        if action == 'list':
            result = self.store.tree(run['workspace_id'], run_id=run_id,
                path=args.get('path', ''), cursor=args.get('offset', args.get('cursor', 0)), limit=args.get('limit', 100))
            if task:
                result['entries'] = [item for item in result.get('entries', []) if any(
                    p == item['path'] or p.startswith(item['path'].rstrip('/') + '/') for p in permitted)]
        elif action == 'search':
            result = self.store.search(run['workspace_id'], run_id=run_id,
                query=args.get('q', args.get('query', '')), path=args.get('path', ''),
                cursor=args.get('offset', args.get('cursor', 0)), limit=args.get('limit', 30))
            if task:
                result['matches'] = [item for item in result.get('matches', []) if item['path'] in permitted]
        elif action == 'read':
            start = max(1, int(args.get('start_line', 1)))
            result = self.store.read_file(run['workspace_id'], run_id=run_id, path=args['path'],
                start_line=start, end_line=start + min(300, int(args.get('limit', 120))) - 1,
                start_column=args.get('start_column', 0))
        elif action == 'git' and not task:
            if args.get('path'):
                result = self.store.git_diff(run['workspace_id'], path=args['path'],
                    cursor=args.get('offset', args.get('cursor', 0)), limit=args.get('limit', 12000))
            else:
                result = self.store.git_status(run['workspace_id'])
        elif action == 'diff' and not task:
            result = self.store.diff(run_id)
        elif action == 'edit':
            if not task and agent == 'main' and not run.get('tasks'):
                raise ValueError('默认多 Agent 协作：请先 delegate 具体实现和测试任务，冻结文件权限后再编辑')
            operations = []
            for original in args['operations']:
                op = dict(original)
                op['type'] = op.pop('op', op.get('type', ''))
                if op['type'] == 'replace':
                    op['type'] = 'edit'
                    op['old_text'] = op.pop('old')
                    op['new_text'] = op.pop('new')
                if 'to' in op:
                    op['new_path'] = op.pop('to')
                operations.append(op)
            result = self.store.change(run_id, operations, agent_id=agent, task_id=task and task['id'])
            self.store.update_run(run_id, verified_fingerprint=None, review=None)
        else:
            raise ValueError('未知工具或权限不足；可用动作 list/search/read/git/diff/delegate/edit/command/finish，创建文件用 edit.operations:[{op:create,path,content}]')
        self.event(run_id, 'tool_result', action, agent, task and task['id'], {'output': result})
        return result

    async def command(self, run_id, argv, timeout=60, confirmed=False):
        run = self._check(run_id)
        command_argv(argv)  # Validate even before granting permission.
        if not (run.get('allow_commands') or confirmed):
            self.store.update_run(run_id, status='waiting_permission', pending_command={'argv': argv, 'timeout': timeout},
                                  summary='等待用户允许在候选目录执行本机命令')
            self.event(run_id, 'permission_wait', '等待本机命令许可', data={'argv': argv})
            raise LocalPaused('等待本机命令许可')
        fingerprint = self.store.diff(run_id)['fingerprint']
        command_id = uuid.uuid4().hex
        commands = run.get('commands', [])
        pending = {'id': command_id, 'argv': argv, 'timeout': timeout, 'status': 'running',
                   'candidate_fingerprint': fingerprint, 'cwd': str(self._candidate(run_id)), 'confirmed': bool(confirmed or run.get('allow_commands'))}
        commands.append(pending)
        self.store.update_run(run_id, commands=commands, verified_fingerprint=None, review=None)
        self.event(run_id, 'command_started', '执行真实候选命令', data=pending)
        result = await self.commands.execute(run_id, self._candidate(run_id), argv, timeout)
        after_fingerprint = self.store.diff(run_id)['fingerprint']
        result.update(id=command_id, candidate_fingerprint=fingerprint if fingerprint == after_fingerprint else None,
                      before_fingerprint=fingerprint, after_fingerprint=after_fingerprint,
                      verification_eligible=fingerprint == after_fingerprint, confirmed=True)
        commands = self.store.get_run(run_id).get('commands', [])
        commands = [result if item['id'] == command_id else item for item in commands]
        self.store.update_run(run_id, commands=commands, pending_command=None)
        self.event(run_id, 'command_result', '真实命令执行结束', data=result)
        return result

    def _validate_graph(self, run, definitions):
        graph = run.get('tasks', [])
        known = {task['id'] for task in graph}
        if not isinstance(definitions, list) or not 1 <= len(definitions) <= 12 or len(graph) + len(definitions) > 36:
            raise ValueError('每次分派 1–12 项，总任务最多 36 项')
        added = []
        for definition in definitions:
            identity = definition['id']
            if not isinstance(identity, str) or not identity or len(identity) > 80 or identity in known:
                raise ValueError('任务 id 必须唯一')
            read_paths, write_paths = definition.get('read_paths', []), definition.get('write_paths', [])
            if not all(isinstance(paths, list) and len(paths) <= 80 and all(isinstance(p, str) and p and not p.startswith(('/', '\\')) and '..' not in p.replace('\\', '/').split('/') for p in paths) for paths in (read_paths, write_paths)):
                raise ValueError('子任务文件范围必须为明确相对文件路径')
            read_paths = list(dict.fromkeys(_relative(path) for path in read_paths))
            write_paths = list(dict.fromkeys(_relative(path) for path in write_paths))
            dependencies = definition.get('depends_on', [])
            if not isinstance(dependencies, list) or any(dep not in known for dep in dependencies):
                raise ValueError('依赖必须指向先前声明的任务，禁止循环')
            known.add(identity)
            added.append({'id': identity, 'title': str(definition['title'])[:8000],
                'read_paths': read_paths, 'effective_reads': read_paths, 'write_paths': write_paths,
                'depends_on': dependencies, 'priority': int(definition.get('priority', 0)),
                'status': 'pending', 'required_capabilities': []})
        return graph + added

    async def _worker(self, run_id, task):
        identity = task['id']
        observations = task.get('observations', [])
        try:
            for _ in range(14):
                output = await self.request(run_id, identity, WORKER_PROMPT, observations, task)
                action, args = output['action'], output.get('arguments', {})
                if action == 'finish':
                    if args.get('passed') is not True:
                        raise ValueError(args.get('summary', '子任务未完成'))
                    task.update(status='succeeded', result=args)
                    break
                try:
                    result = self._tools(run_id, action, args, task)
                except (ValueError, OSError, KeyError) as exc:
                    result = {'error': str(exc)}
                observations.append({'action': action, 'arguments': args, 'result': result})
                task['observations'] = observations
                self._save_task(run_id, task)
            else:
                task.update(status='failed', result={'error': '子任务工具轮数达到上限'})
        except asyncio.CancelledError:
            task.update(status='interrupted', result={'error': '子任务协程已取消，在途结算见模型调用记录'})
            raise
        except Exception as exc:
            task.update(status='interrupted' if isinstance(exc, LocalPaused) else 'failed', result={'error': str(exc)})
        finally:
            self._save_task(run_id, task)
            self.event(run_id, 'task_result', '子 Agent 返回实际回执', identity, identity, {'status': task['status'], 'result': task.get('result', {})})
        return task

    def _save_task(self, run_id, task):
        graph = self.store.get_run(run_id).get('tasks', [])
        self.store.update_run(run_id, tasks=[task if item['id'] == task['id'] else item for item in graph])

    async def _review(self, run_id, diff, commands):
        observations = [{'action': 'diff', 'result': diff}, {'action': 'actual_tests', 'result': commands[-5:]}]
        prompt = PROMPT + '''You are an independent read-only final reviewer, not the implementing main agent.
Review the requirement, actual diff, real command results and relevant code. Use only
list/search/read/diff or finish. Never edit, delegate or execute commands. Finish with
{action:"finish",arguments:{passed:true|false,summary:"reason",issues:[]}}.
Reject incomplete requirements, regressions, removed tests, fake test evidence or unsafe changes.
'''
        for _ in range(8):
            output = await self.request(run_id, 'reviewer', prompt, observations)
            action, args = output['action'], output.get('arguments', {})
            if action == 'finish':
                return {'passed': args.get('passed') is True and not args.get('issues'),
                        'summary': str(args.get('summary', ''))[:8000], 'issues': args.get('issues', []),
                        'fingerprint': diff['fingerprint'], 'source': 'independent_readonly_model_review',
                        'consumed_message_ids': output['_message_ids']}
            if action not in ('list', 'search', 'read', 'diff'):
                result = {'error': '独立审查只允许只读工具'}
            else:
                try:
                    result = self._tools(run_id, action, args, actor='reviewer')
                except (ValueError, OSError, KeyError) as exc:
                    result = {'error': str(exc)}
            observations.append({'action': action, 'arguments': args, 'result': result})
        return {'passed': False, 'summary': '独立审查工具轮数达到上限', 'fingerprint': diff['fingerprint']}

    async def _dispatch(self, run_id):
        active = {}
        try:
            while True:
                run = self._check(run_id)
                graph = run.get('tasks', [])
                policy = {**run, 'budget': {'max_parallel': 1 if run.get('serial_fallback') else 2}, 'profile_snapshot': []}
                select = self.scheduler.reserve_serial if run.get('serial_fallback') else self.scheduler.reserve_ready
                selected, decisions = select(policy, graph, len(run.get('model_calls', [])), None)
                self.event(run_id, 'schedule_decision', '检查依赖、文件冲突和容量', data={'decisions': decisions})
                for task, reservation in selected:
                    task['status'] = 'running'
                    self._save_task(run_id, task)
                    try:
                        job = asyncio.create_task(self._worker(run_id, task))
                    except Exception as exc:
                        self.scheduler.release([reservation])
                        task['status'] = 'pending'
                        self._save_task(run_id, task)
                        # Only resume serially after all already-sent work has settled.
                        if active:
                            await asyncio.gather(*active)
                            self.scheduler.release_run(run_id)
                            active.clear()
                        self._check(run_id)
                        self.store.update_run(run_id, serial_fallback=True)
                        self.event(run_id, 'collaboration_fallback', '派发失败且已派任务均结算，沿原计划单行恢复', data={'error': str(exc)})
                        break
                    active[job] = reservation
                    self.event(run_id, 'dispatch', task['title'], task['id'], task['id'],
                               {'read_paths': task['read_paths'], 'write_paths': task['write_paths']})
                if not active:
                    break
                done, _ = await asyncio.wait(active, return_when=asyncio.FIRST_COMPLETED)
                for job in done:
                    await job
                    self.scheduler.release([active.pop(job)])
            return [{'id': task['id'], 'status': task['status'], 'result': task.get('result')} for task in self.store.get_run(run_id).get('tasks', [])]
        finally:
            if active:
                await asyncio.gather(*active, return_exceptions=True)
            self.scheduler.release_run(run_id)

    async def _drive(self, run_id):
        observations = None
        try:
            self.store.update_run(run_id, status='running', summary='主 Agent 按需分析本地候选')
            run = self._check(run_id)
            observations = run.get('observations', [])
            if not observations:
                observations = [{'action': 'list', 'result': self._tools(run_id, 'list', {'path': '', 'limit': 100})}]
            for _ in range(28):
                self._check(run_id)
                # Interrupted workers are not silently repeated.
                graph = self.store.get_run(run_id).get('tasks', [])
                if any(task['status'] == 'pending' for task in graph):
                    result = await self._dispatch(run_id)
                    observations.append({'action': 'delegate', 'result': result})
                output = await self.request(run_id, 'main', PROMPT, observations)
                action, args = output['action'], output.get('arguments', {})
                try:
                    if action in ('delegate', 'revise'):
                        current = self.store.get_run(run_id)
                        if action == 'revise':
                            graph = [dict(task) for task in current.get('tasks', [])]
                            identities = args.get('supersede', [])
                            reason = args.get('reason')
                            definitions = args.get('tasks', [])
                            if not isinstance(identities, list) or any(not isinstance(i, str) for i in identities):
                                raise ValueError('替换任务必须为任务 id 列表')
                            if not isinstance(definitions, list):
                                raise ValueError('新增任务必须为列表；纯替换使用空列表')
                            if not isinstance(reason, str) or not reason.strip() or len(reason) > 4000 or any(t['status'] == 'running' for t in graph if t['id'] in identities):
                                raise ValueError('替换计划需要理由，不能替换在途任务')
                            if set(identities) - {t['id'] for t in graph}:
                                raise ValueError('替换任务不存在')
                            for task in graph:
                                if task['id'] in identities:
                                    task.update(previous_status=task['status'], status='superseded', superseded_reason=reason)
                            if definitions:
                                graph = self._validate_graph({**current, 'tasks': graph}, definitions)
                            elif not identities:
                                raise ValueError('计划调整应替换任务或新增任务')
                        else:
                            graph = self._validate_graph(current, args['tasks'])
                        self.store.update_run(run_id, tasks=graph)
                        self.event(run_id, 'plan_revision', '主 Agent 动态调整分工', data={'tasks': graph})
                        result = await self._dispatch(run_id)
                    elif action == 'command':
                        result = await self.command(run_id, **args)
                    elif action == 'finish':
                        current = self.store.get_run(run_id)
                        if type(args.get('passed')) is not bool or not isinstance(args.get('summary'), str):
                            raise ValueError('finish 必须在 arguments 内提供 passed 布尔值和 summary 文本；顶层摘要不能代替动作参数')
                        if args['passed'] is False:
                            raise ValueError('主 Agent 审查尚未通过：' + args['summary'] + '；已记录的真实测试结果保持不变，请继续处理问题。')
                        if [message['id'] for message in current.get('messages', [])] != output['_message_ids']:
                            raise ValueError('收到新的用户补充，请读取并纳入需求后重新审查')
                        diff = self.store.diff(run_id)
                        commands = current.get('commands', [])
                        latest = next((c for c in reversed(commands) if c.get('candidate_fingerprint') == diff['fingerprint']), None)
                        if not latest or latest['status'] != 'passed':
                            raise ValueError('当前候选尚无通过的真实测试命令，不能结束交付')
                        unfinished = [{'id': t['id'], 'status': t['status']} for t in current.get('tasks', [])
                                      if t['status'] not in ('succeeded', 'superseded')]
                        if unfinished:
                            raise ValueError('子任务尚未收尾：' + json.dumps(unfinished, ensure_ascii=False)
                                + '。若已有成功修复替代旧失败，请明确 revise{supersede:[旧id],reason:替代理由,tasks:[]}；不得把旧失败改成成功。')
                        if not any(o.get('action') == 'diff' and o.get('result', {}).get('fingerprint') == diff['fingerprint'] for o in observations):
                            raise ValueError('请先通过 diff 工具审查当前候选差异')
                        if args.get('issues'):
                            raise ValueError('仍有未处理问题，保留候选继续修复')
                        review = await self._review(run_id, diff, commands)
                        self.event(run_id, 'review_result', '独立只读模型审查完成', 'reviewer', data=review)
                        if review.get('passed') is not True:
                            raise ValueError('独立审查未通过：' + json.dumps(review, ensure_ascii=False))
                        self._check(run_id)
                        if self.store.diff(run_id)['fingerprint'] != diff['fingerprint']:
                            raise ValueError('独立审查期间候选变化，须重新测试审查')
                        if [m['id'] for m in self.store.get_run(run_id).get('messages', [])] != review['consumed_message_ids']:
                            raise ValueError('独立审查期间收到补充需求，须重新审查')
                        self.store.update_run(run_id, status='needs_review', summary=str(args.get('summary', '候选待用户审查'))[:8000],
                            review=review,
                            verified_fingerprint=diff['fingerprint'], observations=observations)
                        self.event(run_id, 'review', '真实测试通过，候选等待用户审查应用', data={'fingerprint': diff['fingerprint']})
                        return
                    else:
                        result = self._tools(run_id, action, args)
                except (ValueError, OSError, KeyError, TypeError) as exc:
                    result = {'error': str(exc)}
                    self.event(run_id, 'action_rejected', '动作失败，反馈给主 Agent', data=result)
                observations.append({'action': action, 'arguments': args, 'result': result})
                self.store.update_run(run_id, observations=observations)
                if isinstance(result, dict) and result.get('error') and len(observations) >= 3:
                    recent = observations[-3:]
                    if all(o.get('action') == action and o.get('result', {}).get('error') == result['error'] for o in recent):
                        raise LocalPaused('同一动作连续三次被拒绝，暂停并保留协议失败证据：' + result['error'])
            raise LocalPaused('主 Agent 工具轮数达到上限，保留候选')
        except LocalPaused as exc:
            run = self.store.get_run(run_id)
            status = 'blocked' if run.get('unknown_settlement') else 'stopped' if run.get('stop_requested') else 'waiting_permission' if run['status'] == 'waiting_permission' else 'blocked'
            self.store.update_run(run_id, status=status, summary=str(exc),
                                  **({'observations': observations} if observations is not None else {}))
            self.event(run_id, 'paused', str(exc))
        except Exception as exc:
            self.store.update_run(run_id, status='blocked' if self.store.get_run(run_id).get('unknown_settlement') else 'failed', summary=str(exc))
            self.event(run_id, 'error', str(exc))
