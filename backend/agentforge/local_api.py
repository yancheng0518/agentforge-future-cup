"""Local project APIs. Historical snapshot APIs keep their original contracts."""
from __future__ import annotations

import asyncio
from pathlib import Path

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from .local_engine import LocalWorkspaceEngine, LocalPaused
from .local_workspace import LocalWorkspaceStore, WorkspaceError
from .autonomous_admission import AdmissionUnavailable
from .autonomous_api import admission_error


class Input(BaseModel):
    model_config = ConfigDict(extra='forbid')


class RegisterInput(Input):
    path: str = Field(min_length=1, max_length=32000)
    name: str | None = Field(default=None, max_length=100)
    exclude_patterns: list[str] | None = None


class RulesInput(Input):
    exclude_patterns: list[str] = Field(max_length=100)


class RunInput(Input):
    requirement: str = Field(min_length=1, max_length=8000)
    idempotency_key: str = Field(min_length=8, max_length=100, pattern=r'^[a-zA-Z0-9_-]+$')
    allow_commands: StrictBool = False


class MessageInput(Input):
    message: str = Field(min_length=1, max_length=8000)
    message_id: str | None = Field(default=None, min_length=8, max_length=100, pattern=r'^[a-zA-Z0-9_-]+$')


class ResumeInput(Input):
    allow_commands: StrictBool | None = None
    max_tokens: int | None = Field(default=None, ge=16000, le=1000000, strict=True)


class CommandInput(Input):
    argv: list[str] = Field(min_length=1, max_length=80)
    timeout: int = Field(default=60, ge=1, le=300)
    confirmed: StrictBool


class ApplyInput(Input):
    confirmed: StrictBool
    idempotency_key: str = Field(min_length=8, max_length=100, pattern=r'^[a-zA-Z0-9_-]+$')
    expected_fingerprint: str = Field(pattern=r'^[a-f0-9]{64}$')


class ChangeInput(Input):
    operations: list[dict] = Field(min_length=1, max_length=40)


def mount_local_workspaces(app, root, data_dir):
    store = LocalWorkspaceStore(Path(data_dir) / 'local-workspaces')
    engine = LocalWorkspaceEngine(store, app.state.runtime, app.state.autonomous_engine.admission)
    app.state.local_workspaces, app.state.local_engine = store, engine
    router = APIRouter()

    def call(fn, *args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except WorkspaceError as exc:
            raise HTTPException(exc.status, {'code': exc.code, 'message': str(exc), 'details': exc.details}) from None
        except AdmissionUnavailable as exc:
            raise admission_error(exc) from None
        except (ValueError, OSError) as exc:
            raise HTTPException(422, str(exc)) from None

    def run_or_404(run_id):
        run = call(store.get_run, run_id)
        if not run:
            raise HTTPException(404, '本地开发任务不存在')
        return run

    def detail(run_id):
        run = run_or_404(run_id)
        return {**run, 'events': call(store.events, run_id), 'diff': call(store.diff, run_id)}

    @router.get('/api/local-workspaces')
    async def list_workspaces():
        return call(store.list_workspaces)

    @router.post('/api/local-workspaces', status_code=201)
    async def register(body: RegisterInput):
        return call(store.register, body.path, name=body.name, exclusions=body.exclude_patterns)

    @router.get('/api/local-workspaces/{workspace_id}')
    async def workspace(workspace_id: str):
        return call(store.get_workspace, workspace_id)

    @router.put('/api/local-workspaces/{workspace_id}/rules')
    async def rules(workspace_id: str, body: RulesInput):
        return call(store.update_rules, workspace_id, body.exclude_patterns)

    @router.get('/api/local-workspaces/{workspace_id}/tree')
    async def tree(workspace_id: str, path: str = '', offset: int = 0, limit: int = 200):
        return call(store.tree, workspace_id, path=path, cursor=offset, limit=limit)

    @router.get('/api/local-workspaces/{workspace_id}/search')
    async def search(workspace_id: str, q: str, path: str = '', mode: str = 'content', offset: int = 0, limit: int = 50):
        return call(store.search, workspace_id, query=q, path=path, mode=mode, cursor=offset, limit=limit)

    @router.get('/api/local-workspaces/{workspace_id}/file')
    async def file(workspace_id: str, path: str, start_line: int = 1, limit: int = 200, start_column: int = 0):
        return call(store.read_file, workspace_id, path=path, start_line=start_line,
                    end_line=start_line + limit - 1, start_column=start_column)

    @router.get('/api/local-workspaces/{workspace_id}/git')
    async def git(workspace_id: str):
        return call(store.git_status, workspace_id)

    @router.get('/api/local-workspaces/{workspace_id}/git-diff')
    async def git_diff(workspace_id: str, path: str, offset: int = 0, limit: int = 12000):
        return call(store.git_diff, workspace_id, path=path, cursor=offset, limit=limit)

    @router.get('/api/local-workspaces/{workspace_id}/runs')
    async def runs(workspace_id: str):
        return call(store.list_runs, workspace_id)

    @router.post('/api/local-workspaces/{workspace_id}/runs', status_code=201)
    async def create_run(workspace_id: str, body: RunInput):
        if not body.requirement.strip():
            raise HTTPException(422, '需求不能为空')
        previous = call(store.find_run, workspace_id, body.idempotency_key)
        if previous:
            if previous['requirement'] != body.requirement.strip() or previous.get('allow_commands', False) != body.allow_commands:
                raise HTTPException(409, '请求键已用于不同需求或命令权限')
            return detail(previous['id'])
        if not app.state.runtime.settings.get('api_key'):
            raise HTTPException(409, '请配置 DeepSeek 官方 Key 后运行；目录浏览不需要 Key')
        if any(run['status'] in ('preparing', 'queued', 'running', 'stopping') for run in call(store.list_runs, workspace_id)):
            raise HTTPException(409, '该本地工作区已有活动任务，请等待或停止后再开始')
        lease = call(engine.admission.acquire, 'local_workspace')
        try:
            run = call(store.create_run, workspace_id, body.requirement.strip(), body.idempotency_key,
                       run_id=lease.run_id, allow_commands=body.allow_commands, admission=lease.receipt(),
                       budget_tokens_limit=240000)
            if run['status'] == 'queued':
                engine.start(run['id'], lease)
            else:
                engine.admission.release(lease)
        except BaseException:
            engine.admission.release(lease)
            raise
        return detail(run['id'])

    @router.get('/api/local-runs/{run_id}')
    async def get_run(run_id: str):
        return detail(run_id)

    @router.get('/api/local-runs/{run_id}/events')
    async def events(run_id: str, after: int = 0):
        run_or_404(run_id)
        return call(store.events, run_id, after=after)

    @router.get('/api/local-runs/{run_id}/diff')
    async def diff(run_id: str):
        run_or_404(run_id)
        return call(store.diff, run_id)

    @router.post('/api/local-runs/{run_id}/messages')
    async def message(run_id: str, body: MessageInput):
        run = run_or_404(run_id)
        if run['status'] == 'applied':
            raise HTTPException(409, '已应用任务请新建后续需求')
        if not body.message.strip():
            raise HTTPException(422, '补充内容不能为空')
        identity = body.message_id or __import__('uuid').uuid4().hex
        prior = next((m for m in run.get('messages', []) if m['id'] == identity), None)
        if prior:
            if prior['message'] != body.message.strip():
                raise HTTPException(409, '补充信息键已用于不同内容')
            return detail(run_id)
        messages = run.get('messages', []) + [{'id': identity, 'message': body.message.strip()}]
        call(store.update_run, run_id, messages=messages, review=None, verified_fingerprint=None)
        engine.event(run_id, 'user_message', '用户补充需求', 'user', data={'message': body.message.strip()})
        return detail(run_id)

    @router.post('/api/local-runs/{run_id}/stop')
    async def stop(run_id: str):
        run_or_404(run_id)
        await engine.stop(run_id)
        return detail(run_id)

    @router.post('/api/local-runs/{run_id}/resume')
    async def resume(run_id: str, body: ResumeInput):
        run_or_404(run_id)
        call(engine.resume, run_id, body.allow_commands, body.max_tokens)
        return detail(run_id)

    @router.post('/api/local-runs/{run_id}/commands')
    async def command(run_id: str, body: CommandInput):
        run = run_or_404(run_id)
        if not body.confirmed:
            raise HTTPException(422, '需要明确允许本机命令执行')
        if run_id in engine.tasks and not engine.tasks[run_id].done():
            raise HTTPException(409, '主 Agent 仍在执行，请等待或停止')
        if run['status'] == 'applied':
            raise HTTPException(409, '已应用任务不能继续修改')
        try:
            return await engine.command(run_id, body.argv, body.timeout, confirmed=True)
        except (ValueError, OSError, RuntimeError, LocalPaused) as exc:
            raise HTTPException(409, str(exc)) from None

    @router.post('/api/local-runs/{run_id}/changes')
    async def change(run_id: str, body: ChangeInput):
        run = run_or_404(run_id)
        if run_id in engine.tasks and not engine.tasks[run_id].done():
            raise HTTPException(409, '主 Agent 仍在执行，请等待或停止')
        if run['status'] == 'applied':
            raise HTTPException(409, '已应用任务不能继续修改')
        return call(store.change, run_id, body.operations, agent_id='user')

    @router.post('/api/local-runs/{run_id}/apply')
    async def apply(run_id: str, body: ApplyInput):
        run = run_or_404(run_id)
        return call(store.apply, run_id, body.confirmed,
                    body.expected_fingerprint, body.idempotency_key)

    app.include_router(router)
