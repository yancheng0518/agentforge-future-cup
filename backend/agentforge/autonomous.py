"""Version 1 model-directed orchestration, independent of the legacy task catalogue.

The controller decides the graph and its revisions. This executor only enforces
dependencies, file ownership, budgets and an independent evidence-based finish gate.
"""
from __future__ import annotations

import asyncio
from copy import deepcopy
import hashlib
import json
import logging
import os
import re
import time
from uuid import uuid4

from .autonomous_admission import AdmissionUnavailable, AutonomousAdmission
from .autonomous_model import (AutonomousModel, ModelBudgetExceeded, ModelProtocolError, ModelTransportError,
                               validate_intake, validate_web_intake, validate_review,
                               canonical_sha256, freeze_configuration, merge_acceptance, validate_project_tool,
                               OPTIONAL_TASK_FIELDS, validate_task_schedule, validate_work)
from .autonomous_scheduler import AutonomousScheduler, STRATEGY_VERSION, freeze_worker_estimates
from .collaboration_contract import (CONTRACT_FIELDS, INTELLIGENT_COLLABORATION, ROLLING_POLICY,
                                      SERIAL_FALLBACK, artifact_inputs, bind_reads, input_scope,
                                      validate_task_contract)
from .autonomous_sandbox import (AutonomousSandbox, SandboxApplyEvidenceError, SandboxIntegrityError,
                                 VerificationCancelled, _sources, _path)
from .completion_gate import (ROLES, VerificationEvidenceError, completion_gate, digest, environment_of,
                              expected_envelope, public_receipt, verification_context)
from .runtime import RuntimeErrorSafe
from .storage import now
from .web_config import validate_web_config, web_runtime_sha256
from .finishing_budget import (FinishingBudgetReached, freeze_policy, policy_for,
                               finishing_reason, remaining_budget)


DEFAULT_BUDGET = dict(max_calls=40, max_tokens=200000, max_output_tokens=4096,
                      max_steps=24, max_tasks=32, max_parallel=3,
                      max_verifications=8, wall_seconds=900)
LIMITS = dict(max_calls=(1, 100), max_tokens=(4096, 1000000),
              max_output_tokens=(512, 8192), max_steps=(1, 60),
              max_tasks=(1, 64), max_parallel=(1, 4),
              max_verifications=(1, 20), wall_seconds=(30, 3600))
LOGGER = logging.getLogger(__name__)
ACTIVE_RUN_STATES = ("queued", "running")
LEASE_FIELDS = ("lease_id", "run_id", "generation")
INTERRUPTED_STEP = "Execution interrupted; completion unconfirmed"


def budget_config(value=None):
    value = value or {}
    if not isinstance(value, dict) or set(value) - set(DEFAULT_BUDGET):
        raise ValueError("Unknown budget setting")
    result = {**DEFAULT_BUDGET, **value}
    for key, (low, high) in LIMITS.items():
        if type(result[key]) is not int or not low <= result[key] <= high:
            raise ValueError(f"{key} must be an integer between {low} and {high}")
    return result


class DecisionRejected(ValueError):
    """Recoverable controller decision, recorded separately from format retries."""


class CollaborationDispatchUnavailable(RuntimeError):
    """The host's parallel selection failed before any task could be sent."""


def _accepts_work(run):
    return run is not None and run["status"] == "running" and not run.get("cancel_requested_at")


def _set_ready_times(graph):
    committed = {task["id"] for task in graph if task["status"] == "succeeded"}
    for task in graph:
        if task["status"] == "pending" and set(task["depends_on"]) <= committed and "ready_at" not in task:
            task["ready_at"] = now()


def safe_path(path):
    try:
        return _path(path)
    except RuntimeErrorSafe as exc:
        raise DecisionRejected(str(exc)) from None


class AutonomousEngine:
    revision = "model-directed-v1"

    def __init__(self, store, runtime, model=None, sandbox=None):
        self.store, self.runtime = store, runtime
        self.model = model or AutonomousModel(runtime, store)
        self.sandbox = sandbox or AutonomousSandbox(runtime, store=store)
        self.tasks = {}
        self.running = set()
        self.deadlines = {}
        self.admission = AutonomousAdmission()
        self.scheduler = AutonomousScheduler(self.admission.generation)
        self.finalizers = {}
        self._close_task = None
        self.completion_callback = None
        self.request_completion_callback = None
        self.project_tool_callback = None
        self.project_cleanup_callback = None
        self.maintainer_suites = None

    def create_run(self, bundle, budget=None, *, run_id=None):
        frozen = self.sandbox.validate_bundle(bundle)
        limits = budget_config(budget)
        run = dict(id=run_id or uuid4().hex, engine=self.revision, mode="live", status="queued",
                   execution_policy=ROLLING_POLICY, collaboration_mode=INTELLIGENT_COLLABORATION,
                   requirement=frozen["requirement"], bundle=deepcopy(frozen), budget=limits,
                   finishing_budget=freeze_policy(limits),
                   created_at=now(), updated_at=now(), applied=False,
                   summary="等待主 Agent 分解任务", model_config=(self.model.config(limits)
                   if hasattr(self.model, "config") else self.runtime.model_config()),
                   controller_decisions=[], task_graph=[], verifications=[],
                   feedback=None, candidate_origin="baseline", verified_hash=None,
                   model_metrics=dict(model_calls=0, tokens=0, metrics_complete=True,
                                      contract_retries=0, in_flight=0, reserved_tokens=0))
        run["bundle_sha256"] = hashlib.sha256(json.dumps(frozen, ensure_ascii=False,
                                                         sort_keys=True).encode()).hexdigest()
        self._persist_new_run(run)
        self.store.event(run["id"], "created", "已建立多 Agent 智能协同运行", data={
            "engine": self.revision, "bundle_sha256": run["bundle_sha256"],
            "provenance": frozen["provenance"], "budget": limits})
        if frozen['provenance'].get('web'):
            self._snapshot_implementation(run['id'])
        return run

    def create_run_from_requirement(self, requirement, budget=None, *, run_id=None, project_fields=None):
        """Persist the user's request before any paid preparation call is sent."""
        if not isinstance(requirement, str) or not 1 <= len(requirement.strip()) <= 8000:
            raise ValueError("需求必须为 1 至 8000 字符")
        limits = budget_config(budget)
        run = dict(id=run_id or uuid4().hex, engine=self.revision, mode="live", status="queued",
                   execution_policy=ROLLING_POLICY, collaboration_mode=INTELLIGENT_COLLABORATION,
                   requirement=requirement.strip(), bundle=None, bundle_sha256=None, budget=limits,
                   finishing_budget=freeze_policy(limits),
                   created_at=now(), updated_at=now(), applied=False,
                   summary="准备理解需求并生成可检查的验收标准",
                   model_config=(self.model.config(limits) if hasattr(self.model, "config") else self.runtime.model_config()),
                   controller_decisions=[], task_graph=[], verifications=[], feedback=None,
                   candidate_origin="baseline", verified_hash=None,
                   intake={"status": "pending", "acceptance_origin": "model_generated"},
                   intake_proposals=[], contract_reviews=[], contract_review=None,
                   quality_reviews=[], quality_review=None,
                   model_metrics=dict(model_calls=0, tokens=0, metrics_complete=True,
                                      contract_retries=0, in_flight=0, reserved_tokens=0))
        if project_fields is not None:
            run.update(project_fields)
        self._persist_new_run(run)
        self.store.event(run["id"], "created", "已保存需求，等待真实模型整理接口与验收",
                         data={"engine": self.revision, "input_origin": "requirement",
                               "acceptance_origin": "model_generated", "budget": limits})
        try:
            self._snapshot_implementation(run["id"])
        except (OSError, RuntimeErrorSafe) as exc:
            self._save(run["id"], status="failed", summary="无法保存本次运行的实现快照：" + type(exc).__name__)
            self.store.event(run["id"], "error", "实现快照保存失败，未发送模型请求")
        return self.store.run(run["id"])

    def create_run_from_project(self, requirement, revision, budget=None, profiles=None, knowledge=None, *, run_id=None):
        """Freeze a selected project revision and versioned reference configuration."""
        if not isinstance(revision, dict) or not {"id", "project_id", "number", "files", "source_sha256"} <= set(revision):
            raise ValueError("Project revision needs id,project_id,number,files,source_sha256")
        frozen = json.loads(json.dumps(revision, ensure_ascii=False))
        for field in ("id", "project_id"):
            if not isinstance(frozen[field], str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", frozen[field]):
                raise ValueError("Invalid project revision identity")
        if type(frozen["number"]) is not int or frozen["number"] < 0:
            raise ValueError("Invalid project revision number")
        files = _sources(frozen["files"], allow_empty=True)
        if canonical_sha256(files) != frozen["source_sha256"]:
            raise ValueError("Project source differs from its immutable revision hash")
        acceptance = frozen.get("acceptance")
        if acceptance is None:
            acceptance = ""
        if not isinstance(acceptance, str) or len(acceptance.encode()) > 65536:
            raise ValueError("Project regression acceptance exceeds 64 KiB or is invalid")
        frozen.update(files=files, acceptance=acceptance)
        if frozen.get('web') is not None:
            frozen['web'] = validate_web_config(frozen['web'], files)
        profile_snapshot, knowledge_snapshot = freeze_configuration(profiles, knowledge)
        configuration_sha256 = canonical_sha256({"profiles": profile_snapshot, "knowledge": knowledge_snapshot})
        maintenance = (self.maintainer_suites.freeze(frozen) if self.maintainer_suites is not None
                       else {"required": False})
        ranking = {}
        if os.getenv("AGENTFORGE_ROLLING_RANKING") == "elapsed":
            settings = self.runtime.settings
            ranking["rolling_worker_estimates_ms"] = freeze_worker_estimates(
                self.store.runs(), settings.get("model"), settings.get("base_url"))
        run = self.create_run_from_requirement(requirement, budget, run_id=run_id, project_fields=dict(
            project_context=frozen, project_id=frozen["project_id"], base_revision_id=frozen["id"],
            profile_snapshot=profile_snapshot, knowledge_snapshot=knowledge_snapshot,
            configuration_sha256=configuration_sha256, verification_policy=maintenance,
            candidate_origin="imported_baseline",
             summary="已冻结项目版本与配置，准备按现有源码实施需求", **ranking))
        self.store.event(run["id"], "project_revision_frozen", "已冻结项目基线、Agent配置和知识资料",
                         data={"project_id": frozen["project_id"], "revision_id": frozen["id"], "number": frozen["number"],
                               "source_sha256": frozen["source_sha256"], "configuration_sha256": configuration_sha256,
                               "profiles": [{k: p[k] for k in ("id", "version", "sha256", "enabled")} for p in profile_snapshot],
                               "knowledge": [{k: d[k] for k in ("id", "version", "sha256")} for d in knowledge_snapshot],
                               **({'web_runtime_sha256': web_runtime_sha256(frozen['web']),
                                   'dependency_id': frozen['web']['dependency_id']} if frozen.get('web') else {})})
        return self.store.run(run["id"])

    def _persist_new_run(self, run):
        lease = self.admission.get(run["id"])
        if lease:
            run["admission"] = {**lease.receipt(), "execution_started": False}
        self.store.create_run(run)
        if lease:
            self.store.event(run["id"], "admission_acquired", "已占用动态运行槽位", data=lease.receipt())

    def _snapshot_implementation(self, run_id):
        root, base = self.runtime.root, self.runtime._run_dir(run_id)
        manifest = {}
        files = [*sorted((root / "backend/agentforge").glob("*.py")),
                 *sorted((root / "sandbox/autonomous").glob("*.py")),
                 *sorted(path for path in (root / "sandbox/web").glob('*') if path.is_file())]
        for source in files:
            relative = source.relative_to(root)
            target = base / "implementation" / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            data = source.read_bytes()
            with target.open("xb") as stream:
                stream.write(data)
            manifest[relative.as_posix()] = hashlib.sha256(data).hexdigest()
        with (base / "implementation-manifest.json").open("x", encoding="utf-8") as stream:
            json.dump(manifest, stream, indent=2)

    def start(self, run_id):
        if run_id not in self.tasks or self.tasks[run_id].done():
            self.tasks[run_id] = asyncio.create_task(self.execute(run_id))
        return self.tasks[run_id]

    def submit_admitted(self, entry, create, persist_intent=None):
        # There is no await between reserving a slot and registering an owner.
        # The project caller retains its own lock through the intent commit.
        try:
            lease = self.admission.acquire(entry)
        except AdmissionUnavailable as exc:
            LOGGER.info("Dynamic admission rejected: %s (entry=%s active=%d)", exc.reason, entry, exc.active)
            raise
        try:
            run = create(lease.run_id)
            if persist_intent is not None:
                persist_intent(lease.run_id)
            task = self.start(lease.run_id)
            if not isinstance(task, asyncio.Task):
                raise TypeError("Dynamic start must register an execution task")
            self.tasks[lease.run_id] = task
            task.add_done_callback(lambda finished: self._execution_done(lease, finished))
        except BaseException:
            try:
                persisted = self.store.run(lease.run_id) is not None
            except Exception:
                # The write may have committed before the error was reported.
                persisted = True
            if persisted:
                self._queue_finalizer(lease.run_id, lease, start_failed=True)
            else:
                self.admission.release(lease)
            raise
        return run

    def _execution_done(self, lease, task):
        error = None if task.cancelled() else task.exception()
        if self.admission.get(lease.run_id) == lease:
            self._queue_finalizer(lease.run_id, lease, start_failed=error is not None)

    async def close(self):
        self.admission.close()
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._drain())
        await asyncio.shield(self._close_task)

    async def _drain(self):
        active = [(run_id, task) for run_id, task in self.tasks.items() if not task.done()]
        for run_id, task in active:
            self._fence_model(run_id)
            task.cancel()
        await asyncio.gather(*(task for _, task in active), return_exceptions=True)
        # The done callbacks are registered before the gather callbacks.
        await asyncio.gather(*tuple(self.finalizers.values()), return_exceptions=True)
        await self.reconcile_validation_containers("shutdown")

    def _fence_model(self, run_id):
        fence = getattr(self.model, "cancel_pending", None)
        if callable(fence):
            fence(run_id)

    def cancel_run(self, run_id):
        run = self.store.run(run_id)
        if run is None:
            raise KeyError(run_id)
        if run.get("cancel_requested_at"):
            return run
        task = self.tasks.get(run_id)
        if run["status"] not in ACTIVE_RUN_STATES or task is None or task.done():
            raise DecisionRejected("运行已经结束或当前进程没有执行租约。")
        self._fence_model(run_id)
        try:
            timestamp = now()
            event = dict(type="cancel_requested", message="用户请求停止，已封住待发模型请求",
                         data={"requested_at": timestamp})
            self.store.commit_run_transition(run_id, lambda current: (
                {"status": "blocked", "summary": "用户已请求停止；正在保留并结算已有证据。",
                 "cancel_requested_at": timestamp}, [], [event])
                if current["status"] in ACTIVE_RUN_STATES else None)
        finally:
            task.cancel()
        return self.store.run(run_id)

    def note_task(self, run_id, task_id, message_id, text):
        """Store a clarification without changing ownership, permissions or sending a request."""
        text = text.strip()
        if not text:
            raise ValueError("任务说明不能为空。")
        record = {"task_id": task_id, "message_id": message_id, "text": text, "accepted_at": now()}
        outcome = record

        def transition(current):
            nonlocal outcome
            notes = current.get("task_notes", [])
            old = next((note for note in notes if note["message_id"] == message_id), None)
            if old:
                if old["task_id"] != task_id or old["text"] != text:
                    raise DecisionRejected("此说明标识已用于不同的内容或任务。")
                outcome = old
                return {}, [], []
            if current.get("execution_policy") != ROLLING_POLICY or not _accepts_work(current):
                raise DecisionRejected("只有正在运行的补位任务可接收说明。")
            if not any(task["id"] == task_id for task in current["task_graph"]):
                raise KeyError(task_id)
            if len(notes) >= 32:
                raise DecisionRejected("该运行的任务说明已达到上限。")
            event = dict(type="task_note_added", node_id=task_id, message="已保存追加说明",
                         data={"message_id": message_id})
            return {"task_notes": [*notes, record]}, [], [event]

        if not self.store.commit_run_transition(run_id, transition):
            raise KeyError(run_id)
        return {key: outcome[key] for key in ("task_id", "message_id", "accepted_at")}

    async def reconcile_validation_containers(self, phase):
        reconcile = getattr(self.sandbox, "reconcile_validation_containers", None)
        if reconcile is not None:
            outcome = await reconcile(phase)
            if outcome and outcome["status"] == "unknown":
                LOGGER.warning("Validation container cleanup unconfirmed during %s: %s", phase, outcome["reason"])

    def _save(self, run_id, **fields):
        return self.store.update_run(run_id, **fields)

    def recover_interrupted(self, project_intents=None):
        """A process restart cannot establish remote completion; never replay it."""
        with self.store.connect() as db:
            runs = [json.loads(row[0]) for row in db.execute("SELECT body FROM runs")]
        for run in runs:
            if (run.get("engine") != self.revision or run["status"] not in ACTIVE_RUN_STATES
                    or self._stored_admission(run) is not None):
                continue
            graph = deepcopy(run["task_graph"])
            for task in graph:
                if task["status"] == "running":
                    task.update(status="failed", error="Process interrupted; completion unconfirmed", finished_at=now())
                    self.store.step(run["id"], task)
            previous = run["model_metrics"]
            metrics = self._settle_interrupted_metrics(previous)
            admission = run.get("admission")
            started = admission.get("execution_started") if isinstance(admission, dict) else None
            unsent = started is False and not metrics.get("model_calls", 0)
            data = {"metrics_before": previous, "metrics_after": metrics,
                    "model_request_state": "not_sent" if unsent else "completion_unknown"}
            if run.get("project_id") and project_intents is not None:
                data["project_intent"] = "committed" if run["id"] in project_intents else "missing"
            summary = ("进程中断，本次运行尚未发送模型请求；记录已保留。"
                       if unsent else "进程中断，未确认远端请求是否完成；证据已保留，不自动重放。需新建运行。")
            self._save(run["id"], status="blocked", task_graph=graph, model_metrics=metrics,
                       summary=summary)
            self.store.event(run["id"], "interrupted_recovery", "恢复运行记录，未重新发送请求",
                             data=data)

    @staticmethod
    def _settle_interrupted_metrics(previous):
        metrics = deepcopy(previous)
        if metrics.get("in_flight", 0) or metrics.get("reserved_tokens", 0):
            metrics["budget_tokens"] = metrics.get("budget_tokens", 0) + metrics.get("reserved_tokens", 0)
            metrics["unknown_usage_calls"] = metrics.get("unknown_usage_calls", 0) + metrics.get("in_flight", 0)
            metrics.update(in_flight=0, reserved_tokens=0, metrics_complete=False)
        return metrics

    @staticmethod
    def _stored_admission(run):
        receipt = run.get("admission")
        if (isinstance(receipt, dict) and receipt.get("run_id") == run["id"]
                and all(isinstance(receipt.get(key), str) and receipt[key] for key in LEASE_FIELDS)):
            return receipt
        return None

    def recover_admitted(self, project_intents):
        """Seal interrupted leases using stored evidence after version recovery."""
        with self.store.connect() as db:
            runs = [json.loads(row[0]) for row in db.execute("SELECT body FROM runs")]
        for run in runs:
            receipt = self._stored_admission(run)
            if (run.get("engine") == self.revision and receipt is not None
                    and receipt["generation"] != self.admission.generation):
                self._seal_run(run["id"], receipt, project_intents=project_intents)

    @staticmethod
    def _end_interrupted_steps(run, steps, events):
        graph = {task["id"]: task for task in run["task_graph"]}
        saved = {step["id"]: step for step in steps}
        interruptions = {event["node_id"]: event["data"] for event in events if event["type"] == "task_interrupted"}
        updates, notices = [], []
        for node_id in dict.fromkeys([*graph, *saved]):
            task, step = graph.get(node_id, {}), saved.get(node_id, {})
            task_running, step_running = task.get("status") == "running", step.get("status") == "running"
            if not (task_running or step_running):
                continue
            terminal = next((item for item in (step, task, interruptions.get(node_id, {}))
                             if item.get("status") in ("failed", "succeeded", "cancelled")), None)
            if terminal is None:
                terminal = {"status": "failed", "error": INTERRUPTED_STEP, "finished_at": now()}
            settled = {**task, **step, **terminal}
            if task and (task_running or task["status"] == "pending"):
                graph[node_id] = settled
            if step_running or not step:
                updates.append(settled)
            if settled.get("error") == INTERRUPTED_STEP and node_id not in interruptions:
                notices.append(dict(type="task_interrupted", message="子任务未获完成确认",
                                    node_id=node_id, data=settled))
        return list(graph.values()), updates, notices

    def _seal_run(self, run_id, receipt, *, duration=None, project_intents=None):
        recovering = receipt is not None and project_intents is not None

        def plan(run, steps, events):
            if receipt is not None:
                persisted = self._stored_admission(run)
                if persisted is None or any(persisted[key] != receipt[key] for key in LEASE_FIELDS):
                    if recovering:
                        return {}, [], []
                    raise RuntimeErrorSafe("Dynamic lease differs from the persisted admission identity")
            has_terminal = any(event["type"] == "terminal" for event in events)
            has_release = receipt is None or any(
                event["type"] == "admission_released"
                and all(event["data"].get(key) == receipt[key] for key in LEASE_FIELDS) for event in events)
            graph, updated_steps, notices = self._end_interrupted_steps(run, steps, events)
            previous_metrics = run["model_metrics"]
            metrics = self._settle_interrupted_metrics(previous_metrics)
            fields = {}
            if graph != run["task_graph"]:
                fields["task_graph"] = graph
            if metrics != previous_metrics:
                fields["model_metrics"] = metrics
            if duration is not None and "duration_seconds" not in run:
                fields["duration_seconds"] = duration
            if recovering:
                was_active = run["status"] in ACTIVE_RUN_STATES
                unsent = persisted.get("execution_started") is False and not metrics.get("model_calls", 0)
                if was_active:
                    fields.update(status="blocked", summary=(
                        "进程中断，本次运行尚未发送模型请求；记录已保留。" if unsent
                        else "进程中断，未确认远端请求是否完成；证据已保留，不自动重放。需新建运行。"))
                if not has_terminal or fields or updated_steps:
                    detail = {"metrics_before": previous_metrics, "metrics_after": metrics,
                              "model_request_state": "not_sent" if unsent else "completion_unknown",
                              "business_status_before": run["status"], "business_already_terminal": not was_active,
                              **{key: receipt[key] for key in LEASE_FIELDS}}
                    if run.get("project_id"):
                        detail["project_intent"] = "committed" if run_id in project_intents else "missing"
                    notices.append(dict(type="interrupted_recovery",
                                        message="补齐前代运行收尾，未重新发送请求", data=detail))
            if not has_terminal:
                notices.append(dict(type="terminal", message="开发运行结束", data={
                    "status": fields.get("status", run["status"]), "summary": fields.get("summary", run["summary"]),
                    "publication": run.get("publication")}))
            if not has_release:
                data = {**receipt, "active": self.admission.active - int(not recovering)}
                data.pop("execution_started", None)
                if recovering:
                    data.update(recovered=True, prior_generation_expired=True)
                notices.append(dict(type="admission_released", message="释放动态运行槽位", data=data))
            return fields, updated_steps, notices

        self.store.commit_run_evidence(run_id, plan)

    async def _context(self, run_id):
        run = self.store.run(run_id)
        return dict(requirement=run["bundle"]["requirement"], project=await self.sandbox.read(run_id),
                    original_requirement=run["requirement"], quality_review=run.get("quality_review"),
                    tasks=run["task_graph"], last_verification=(run["verifications"][-1]
                    if run["verifications"] else None), feedback=run.get("feedback"),
                    decisions=run["controller_decisions"][-6:], budget=run["budget"],
                    **({"finishing_budget": run["finishing_budget"],
                        "finishing_state": run.get("finishing_state")} if policy_for(run) else {}),
                    usage=run["model_metrics"], provenance=run["bundle"]["provenance"],
                    project_revision=({k: run["project_context"][k] for k in ("id", "project_id", "number", "source_sha256")}
                                      if run.get("project_context") else None),
                    project_actions={"edit": run.get("project_context") is not None,
                                     "tools": ["read_file", "search_project", "http_request" if (run.get('project_context') or {}).get('web') else "run_application"]
                                     if run.get("project_context") is not None and callable(self.project_tool_callback) else []},
                    **({"repair": self._repair_context(run["repair"])}
                       if run.get("repair", {}).get("status") in ("pending", "editing") else {}),
                    **({"plan_revision": run.get("plan_revision", 0), "task_notes": run.get("task_notes", [])}
                       if run.get("execution_policy") == ROLLING_POLICY else {}),
                    candidate_hash=await self.sandbox.fingerprint(run_id))

    async def _prepare_requirement(self, run_id):
        run = self.store.run(run_id)
        revision = run.get("project_context")
        web = (revision or {}).get('web')
        self._save(run_id, summary="主 Agent 正在整理接口和 AI 生成验收标准")
        self.store.event(run_id, "intake_started", "真实模型正在理解需求；尚未创建执行任务")
        review_feedback = None
        for proposal_index in range(1, 3):
            current = self.store.run(run_id)
            proposed = (await self.model.prepare(current) if review_feedback is None
                        else await self.model.prepare(current, feedback=review_feedback))
            result = (validate_web_intake if web else validate_intake)(proposed, baseline_files=revision["files"] if revision is not None else None)
            proposals = current.get("intake_proposals", []) + [{"index": proposal_index, "timestamp": now(), **deepcopy(result)}]
            self._save(run_id, intake_proposals=proposals)
            if result["status"] == "needs_input":
                self._save(run_id, intake={**result, "acceptance_origin": "model_generated"},
                           status="needs_human", summary=result["summary"])
                self.store.event(run_id, "intake_needs_input", result["summary"], data=result)
                return False
            self._save(run_id, summary="正在独立审查生成验收与原需求是否一致")
            self.store.event(run_id, "contract_review_started", "检查具体预期值、排序边界和函数组合一致性",
                             data={"proposal_index": proposal_index})
            review = validate_review(await self.model.review_contract(self.store.run(run_id), result))
            record = {**review, "index": proposal_index, "timestamp": now(), "origin": "model_contract_review",
                      "proposal_sha256": hashlib.sha256(json.dumps(result, ensure_ascii=False, sort_keys=True).encode()).hexdigest()}
            reviews = self.store.run(run_id).get("contract_reviews", []) + [record]
            self._save(run_id, contract_review=record, contract_reviews=reviews)
            self.store.event(run_id, "contract_review", "AI 验收契约一致性审查已记录", data=record)
            if review["passed"]:
                break
            review_feedback = {"original_requirement": run["requirement"], "review": record,
                               "previous_proposal": deepcopy(result),
                               "instruction": "修正生成的接口和验收，保留原需求语义；不要修改原需求以迎合错误测试。"}
            if proposal_index == 2:
                self._save(run_id, status="needs_human", summary="两次契约审查仍有冲突，未冻结测试或启动开发。" + review["summary"],
                           intake={"status": "needs_input", "acceptance_origin": "model_generated",
                                   "summary": review["summary"], "questions": review["issues"][:3]},
                           feedback={"kind": "contract_review", "review": record})
                return False
            self._save(run_id, summary="契约审查发现冲突，正在按原需求修订验收")
            self.store.event(run_id, "intake_revision", "保留首版契约与审查意见，重新生成一次", data=review_feedback)
        requirement = run["requirement"] + "\n\n主 Agent 整理的接口与验收约定：\n" + result["specification"]
        if result["assumptions"]:
            requirement += "\n\n补充假设：\n" + "\n".join(result["assumptions"])
        acceptance, suite_manifest = (merge_acceptance(revision.get("acceptance", ""), result["acceptance"])
                                      if revision is not None else (result["acceptance"], None))
        files = {**revision["files"], **result["files"]} if revision is not None else result["files"]
        provenance = {
                        "kind": "natural", "input_origin": "project_revision" if revision else "requirement", "acceptance_origin": "model_generated",
                        "description": "冻结项目源码与回归验收；新增AI函数验收不证明CLI或持久化交付" if revision else
                                       "真实模型根据用户需求生成的未实现脚手架与冻结验收；测试覆盖未经人工独立审定"}
        if web:
            provenance.update(web=deepcopy(web), description='冻结 Web 源码、依赖环境和真实 HTTP 验收；浏览器交互另行核验')
        frozen = self.sandbox.validate_bundle({'requirement': requirement, 'files': files, 'acceptance': acceptance, 'provenance': provenance})
        bundle_hash = hashlib.sha256(json.dumps(frozen, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        intake = {"status": "completed", "summary": result["summary"], "specification": result["specification"],
                  "assumptions": result["assumptions"], "acceptance_origin": "model_generated",
                  "coverage_notice": "AI 生成的验收已冻结；通过这些测试不等于所有需求均经人工验证。"}
        if revision is not None:
            intake.update(coverage_notice="新增 AI 验收通过 JSON 函数接口执行，保留旧验收作为回归；CLI与/data持久化需单独受控交付验证。",
                          regression_manifest=suite_manifest, imported_source_sha256=revision["source_sha256"])
        if web:
            intake.update(coverage_notice='新增 AI HTTP 验收与旧回归在冻结依赖 Docker 内执行；浏览器交互和安全范围需另行验证。',
                          verification_kind='http', web_runtime_sha256=web_runtime_sha256(web))
        self._save(run_id, bundle=frozen, bundle_sha256=bundle_hash, intake=intake,
                   acceptance_manifest=suite_manifest,
                   summary="接口与验收已冻结，正在用 Docker 检查导入基线" if revision else "接口与验收已冻结，正在用 Docker 检查未实现基线")
        self.store.event(run_id, "intake_completed", "接口与 AI 生成验收已冻结", data={**intake, "bundle_sha256": bundle_hash})
        await self.sandbox.prepare(run_id, frozen)
        # A generated test suite must distinguish a scaffold from working code.
        # This is input validation, not a model-produced implementation failure.
        await self._verify(run_id, calibration=True)
        baseline = self.store.run(run_id)["verifications"][-1]
        valid_baseline = (baseline["status"] in ("passed", "failed") if revision is not None else baseline["status"] == "failed")
        if not valid_baseline or baseline.get("test_count", 0) < 3 or baseline.get("discovery_mismatch"):
            self._save(run_id, status="needs_human", verified_hash=None,
                       summary="生成的验收未能完成至少三项有效基线检查，已停止开发。请补充具体输入输出和边界条件。",
                       intake={**intake, "status": "needs_input", "questions": ["请补充具体输入输出示例和必须满足的边界条件。"]})
            self.store.event(run_id, "intake_rejected", "生成验收未能可靠区分未实现脚手架，不能据此宣称功能完成", data=baseline)
            return False
        self._save(run_id, summary="基线检查已记录，主 Agent 正在动态拆分任务")
        return True

    async def _review_quality(self, run_id, fingerprint, verification_context_sha256=None):
        """AI-generated tests cannot be the sole completion authority for chat runs."""
        run = self.store.run(run_id)
        reviews = run.get("quality_reviews", [])
        existing = next((review for review in reversed(reviews) if review["candidate_hash"] == fingerprint
                         and review.get("verification_context_sha256") == verification_context_sha256), None)
        if existing is not None:
            self._save(run_id, quality_review=existing,
                       feedback={"kind": "quality_review", "review": existing, "cached": True})
            if not existing["passed"]:
                raise DecisionRejected("当前候选已被原需求语义审查拒绝；请修正或停止，不重复抽样审查同一候选。")
            return True
        max_reviews = 3 if verification_context_sha256 is not None else 2
        if len(reviews) >= max_reviews:
            limit = "三个" if verification_context_sha256 is not None else "两个"
            raise ModelBudgetExceeded(f"最终语义审查最多覆盖{limit}不同候选；仍有问题时需要人工处理。")
        self._save(run_id, summary="Docker 测试通过，正在核查代码是否符合原始需求")
        self.store.event(run_id, "quality_review_started", "测试通过后继续核查原始需求，不以测试结果代替语义正确性",
                         data={"candidate_hash": fingerprint})
        context = await self._context(run_id)
        context.update(specification=run.get("intake", {}).get("specification"),
                       assumptions=run.get("intake", {}).get("assumptions", []),
                       frozen_acceptance=run["bundle"]["acceptance"])
        review = validate_review(await self.model.review_final(self.store.run(run_id), context))
        record = {**review, "candidate_hash": fingerprint, "index": len(reviews) + 1,
                  "origin": "model_semantic_review", "timestamp": now()}
        if verification_context_sha256 is not None:
            record["verification_context_sha256"] = verification_context_sha256
        web = run['bundle']['provenance'].get('web')
        if web:
            record['web_runtime_sha256'] = web_runtime_sha256(web)
        self._save(run_id, quality_review=record, quality_reviews=reviews + [record],
                   feedback={"kind": "quality_review", "review": record})
        self.store.event(run_id, "quality_review", "对照原始需求的语义审查已记录", data=record)
        if await self.sandbox.fingerprint(run_id) != fingerprint:
            self._save(run_id, verified_hash=None)
            if verification_context_sha256 is not None:
                return False  # The paired finish gate records the changed candidate after review.
            raise DecisionRejected("候选在语义审查期间变化，旧审查不能作为完成依据；请重新验收。")
        if not review["passed"]:
            self._save(run_id, summary="测试已通过，但原需求语义审查发现问题；主 Agent 将调整计划")
            return False
        return True

    def _dispatch(self, run, decision):
        self._require_development(self.store.run(run["id"]))
        graph = deepcopy(run["task_graph"])
        additions = decision.get("tasks")
        if not isinstance(additions, list) or not additions:
            raise DecisionRejected("dispatch requires nonempty tasks")
        if len(graph) + len(additions) > run["budget"]["max_tasks"]:
            raise DecisionRejected("Total task budget exceeded")
        rolling = run.get("execution_policy") == ROLLING_POLICY
        optional = OPTIONAL_TASK_FIELDS | CONTRACT_FIELDS if rolling else OPTIONAL_TASK_FIELDS
        replaced = self._replace_pending(run, decision, graph) if rolling else []
        known = {t["id"] for t in graph}
        for task in additions:
            required = {"id", "title", "instructions", "depends_on", "write_paths"}
            if not isinstance(task, dict) or not required <= set(task) or set(task) - required - optional:
                raise DecisionRejected("Task fields must be id,title,instructions,depends_on,write_paths")
            try:
                validate_task_schedule(task)
            except ValueError as exc:
                raise DecisionRejected(str(exc)) from None
            selected_profile = None
            if "profile_id" in task:
                if not isinstance(task["profile_id"], str):
                    raise DecisionRejected("profile_id must refer to a frozen enabled profile")
                selected_profile = next((p for p in run.get("profile_snapshot", []) if p["id"] == task["profile_id"] and p["enabled"]), None)
                if selected_profile is None:
                    raise DecisionRejected("Unknown or disabled frozen profile_id")
            identity = task["id"]
            if not isinstance(identity, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,60}", identity) or identity in known:
                raise DecisionRejected("Task IDs must be unique, bounded and cannot be reused")
            if any(not isinstance(task[k], str) or not task[k].strip() or len(task[k]) > cap
                   for k, cap in (("title", 200), ("instructions", 12000))):
                raise DecisionRejected("Task title/instructions missing or too long")
            for key in ("depends_on", "write_paths"):
                if not isinstance(task[key], list) or any(not isinstance(x, str) for x in task[key]) or len(set(task[key])) != len(task[key]):
                    raise DecisionRejected(f"{key} must contain unique strings")
            for path in task["write_paths"]:
                safe_path(path)
            if rolling:
                try:
                    validate_task_contract(task)
                except ValueError as exc:
                    raise DecisionRejected(str(exc)) from None
            self._check_repair_scope(run, task["write_paths"])
            known.add(identity)
            graph.append({"priority": 0, "required_capabilities": [], **deepcopy(task),
                          "status": "pending", "agent_id": "worker-" + uuid4().hex[:12],
                          **({"profile_version": selected_profile["version"], "profile_sha256": selected_profile["sha256"]} if selected_profile else {})})
        by_id = {t["id"]: t for t in graph}
        new_ids = {t["id"] for t in additions}
        visiting, visited = set(), set()

        def visit(identity):
            if identity in visiting:
                raise DecisionRejected("Dependency cycle")
            if identity in visited:
                return
            visiting.add(identity)
            for dependency in by_id[identity]["depends_on"]:
                if dependency not in by_id:
                    raise DecisionRejected("Unknown dependency: " + dependency)
                if identity in new_ids and by_id[dependency]["status"] in ("failed", "cancelled"):
                    raise DecisionRejected("Cannot depend on a failed or cancelled task")
                visit(dependency)
            visiting.remove(identity)
            visited.add(identity)

        for identity in by_id:
            visit(identity)
        if rolling:
            try:
                for identity in new_ids:
                    task = by_id[identity]
                    task["effective_reads"] = bind_reads(task, by_id)
                    if task.get("followup_of"):
                        previous = by_id.get(task["followup_of"])
                        if (not previous or previous["status"] not in {"succeeded", "failed"} or not previous.get("ticket")
                                or previous.get("failure_category") in {"provider_transport", "integrity_failure"}):
                            raise ValueError("Follow-up requires a settled, safely repeatable prior task")
                        task["assignment_attempt"] = previous["ticket"]["attempt"] + 1
                    task["contract_sha256"] = canonical_sha256({key: value for key, value in task.items()
                                                                if key not in {"agent_id", "status"}})
            except ValueError as exc:
                raise DecisionRejected(str(exc)) from None
            revision = run.get("plan_revision", 0) + 1
            previous_objectives = {item for task in replaced for item in task.get("objective_ids", [])}
            remaining_objectives = {item for task in graph if task["status"] in {"pending", "running", "succeeded"}
                                    for item in task.get("objective_ids", [])}
            if not previous_objectives <= remaining_objectives:
                raise DecisionRejected("Replacement leaves a prior objective without an active task or verified result")
            _set_ready_times(graph)
            event = dict(type="plan_revision", message="主 Agent 增加实际执行任务",
                         data={"added": additions, "summary": decision["summary"], "plan_revision": revision,
                               "replaced_task_ids": [task["id"] for task in replaced]})
            if not self.store.commit_run_transition(run["id"], lambda current: (
                    {"task_graph": graph, "plan_revision": revision}, replaced, [event])
                    if _accepts_work(current) and current.get("plan_revision", 0) == revision - 1
                    and current.get("candidate_snapshot_sha256") == run.get("candidate_snapshot_sha256") else None):
                raise DecisionRejected("The active plan changed before dispatch")
            return
        self._save(run["id"], task_graph=graph)
        self.store.event(run["id"], "plan_revision", "主 Agent 增加实际执行任务",
                         data={"added": additions, "summary": decision["summary"]})

    @staticmethod
    def _replace_pending(run, decision, graph):
        if "replace_pending_ids" not in decision:
            return []
        identities = decision["replace_pending_ids"]
        if (not isinstance(identities, list) or not identities or len(identities) > 24
                or any(not isinstance(identity, str) for identity in identities)
                or len(identities) != len(set(identities))):
            raise DecisionRejected("Replacement requires distinct pending task IDs")
        revision = decision.get("expected_plan_revision")
        if type(revision) is not int or revision != run.get("plan_revision"):
            raise DecisionRejected("Observed plan revision is stale")
        deleted = set(identities)
        previous = [task for task in graph if task["id"] in deleted and task["status"] == "pending"]
        if len(previous) != len(identities):
            raise DecisionRejected("Replacement may only change pending tasks")
        if any(task["status"] == "pending" and task["id"] not in deleted and deleted.intersection(task["depends_on"])
               for task in graph):
            raise DecisionRejected("Include pending dependents in the replacement")
        for task in previous:
            task.update(status="cancelled", reason="plan_replacement", finished_at=now())
        return previous

    async def _rolling(self, run_id):
        """Settle completed workers, then fill the slots that their commits unlock."""
        active = {}
        budget_stop = None
        dispatch_failure = None
        try:
            while True:
                run = self.store.run(run_id)
                if not _accepts_work(run):
                    raise asyncio.CancelledError()
                reason = budget_stop or finishing_reason(run, self._seconds_left(run_id))
                if not reason and dispatch_failure is None:
                    try:
                        if await self._start_ready_rolling(run, active):
                            continue  # Invalid inputs can leave capacity for another ready task.
                    except CollaborationDispatchUnavailable as exc:
                        dispatch_failure = exc
                if not active:
                    if reason:
                        raise FinishingBudgetReached(str(reason))
                    pending = [task["id"] for task in run["task_graph"] if task["status"] == "pending"]
                    if dispatch_failure is not None and pending:
                        await self._activate_serial_fallback(run_id, dispatch_failure)
                        dispatch_failure = None
                        continue
                    if pending and run.get("collaboration_mode") == SERIAL_FALLBACK:
                        summary = "单行模式下原计划暂无可执行任务，已暂停并保留进度。"
                        event = dict(type="collaboration_stopped", message=summary,
                                     data={"plan_version": run["plan_revision"], "pending_task_ids": pending})
                        if not self.store.commit_run_transition(run_id, lambda current: (
                                {"status": "needs_human", "summary": summary}, [], [event]
                        ) if _accepts_work(current) else None):
                            raise asyncio.CancelledError()
                    return
                done, _ = await asyncio.wait(active, return_when=asyncio.FIRST_COMPLETED)
                for future in list(active):
                    if future not in done:
                        continue
                    task, reservation = active.pop(future)
                    try:
                        try:
                            result = future.result()
                        except Exception as exc:
                            result = exc
                        await self._settle_rolling(run_id, task, result)
                        if isinstance(result, FinishingBudgetReached):
                            budget_stop = result
                    finally:
                        self.scheduler.release([reservation])
        finally:
            for future in active:
                future.cancel()
            try:
                if active:
                    await asyncio.gather(*active, return_exceptions=True)
            finally:
                self.scheduler.release_run(run_id)

    async def _activate_serial_fallback(self, run_id, dispatch_failure):
        run = self.store.run(run_id)
        if not _accepts_work(run):
            raise asyncio.CancelledError()
        if any(item.run_id == run_id for item in self.scheduler.reservations):
            raise SandboxIntegrityError("无法确认原协同派发已释放，暂停本次运行。")

        def settled(current):
            metrics = current["model_metrics"]
            return (not any(task["status"] == "running" for task in current["task_graph"])
                    and not any(metrics.get(key, 0) for key in ("in_flight", "reserved_tokens", "unknown_usage_calls"))
                    and metrics.get("metrics_complete", True))

        if not settled(run):
            raise RuntimeErrorSafe("无法确认在途任务或模型调用已结算，暂停本次运行。")
        candidate_sha256 = await self.sandbox.fingerprint(run_id)
        plan_version = run["plan_revision"]
        failure_type = type(dispatch_failure.__cause__).__name__

        def transition(current):
            if (not _accepts_work(current) or not settled(current)
                    or current.get("collaboration_mode") != INTELLIGENT_COLLABORATION
                    or current["plan_revision"] != plan_version
                    or current.get("candidate_snapshot_sha256") != run.get("candidate_snapshot_sha256")):
                return None
            graph = current["task_graph"]
            event = dict(type="collaboration_fallback", message="并行派发不可用，已进入单行模式", data={
                "reason": "parallel_dispatch_unavailable", "error_type": failure_type,
                "plan_version": plan_version, "candidate_sha256": candidate_sha256,
                "completed_task_ids": [task["id"] for task in graph if task["status"] == "succeeded"],
                "pending_task_ids": [task["id"] for task in graph if task["status"] == "pending"],
            })
            return {"collaboration_mode": SERIAL_FALLBACK}, [], [event]

        if not self.store.commit_run_transition(run_id, transition):
            if not _accepts_work(self.store.run(run_id)):
                raise asyncio.CancelledError()
            raise SandboxIntegrityError("切换单行模式前，原计划或候选状态已变化。")

    def _reserve_collaboration(self, run, graph, number, profile_tokens):
        if run.get("collaboration_mode") == SERIAL_FALLBACK:
            return self.scheduler.reserve_serial(run, graph, number, profile_tokens)
        if run.get("collaboration_mode") != INTELLIGENT_COLLABORATION:
            return self.scheduler.reserve_ready(run, graph, number, profile_tokens)
        prior_reservations = self.scheduler.reservations.copy()
        try:
            return self.scheduler.reserve_ready(run, graph, number, profile_tokens)
        except (RuntimeError, ValueError) as exc:
            self.scheduler.release(item for item in self.scheduler.reservations - prior_reservations
                                   if item.run_id == run["id"])
            if isinstance(exc, RuntimeErrorSafe):
                raise
            raise CollaborationDispatchUnavailable() from exc

    async def _start_ready_rolling(self, run, active):
        run_id = run["id"]
        number = run.get("rolling_dispatches", 0) + 1
        graph = deepcopy(run["task_graph"])
        if not any(task["status"] == "pending" for task in graph):
            return False
        schedulable = [{**task, "status": "repair_scope"}
                       if task["status"] == "pending" and not self._repair_paths_allowed(run, task["write_paths"])
                       else task for task in graph]
        tokens = getattr(self.model, "profile_reserved_tokens", None)
        selected, decisions = self._reserve_collaboration(run, schedulable, number, tokens() if callable(tokens) else None)
        data = {"schema_version": 1, "run_id": run_id, "wave": number,
                "strategy_version": ROLLING_POLICY, "decisions": decisions}
        if "collaboration_mode" in run:
            data["collaboration_mode"] = run["collaboration_mode"]
        if not selected:
            if not active and decisions:
                self.store.event(run_id, "schedule_decision", "未找到可派发的任务", data=data)
            return False
        planned = []
        rejected = []
        try:
            current_context = await self._context(run_id)
            by_id = {task["id"]: task for task in graph}
            for task, reservation in selected:
                manifest, project = input_scope(current_context["project"], task["effective_reads"])
                try:
                    inputs = artifact_inputs(task, by_id, manifest)
                except ValueError as exc:
                    task.update(status="failed", reason="artifact_mismatch", error=str(exc), finished_at=now())
                    self.scheduler.release([reservation])
                    rejected.append(task)
                    next(row for row in decisions if row["task_id"] == task["id"]).update(
                        outcome="deferred", reason="artifact_mismatch")
                    continue
                ticket = dict(assignment_id=uuid4().hex, run_id=run_id, task_id=task["id"],
                              attempt=task.get("assignment_attempt", 1), generation=reservation.generation,
                              plan_revision=run["plan_revision"], contract_sha256=task["contract_sha256"],
                              input_manifest_sha256=canonical_sha256(manifest), input_files=manifest, artifact_inputs=inputs,
                              candidate_sha256=current_context["candidate_hash"],
                              resolved_profile_sha256=task.get("profile_sha256"))
                task.update(status="running", ticket=ticket, wave=number, scheduled_at=now(),
                            strategy_version=ROLLING_POLICY)
                # Worker prompts see the scoped project, never other workers' full context or histories.
                keys = ("requirement", "original_requirement", "project_revision", "budget", "repair", "candidate_hash")
                context = {key: current_context[key] for key in keys if key in current_context}
                context.update(project=project, project_actions={"edit": False, "tools": []}, task_inputs=manifest)
                planned.append((task, reservation, context))
            events = [dict(type="task_blocked", node_id=task["id"], message="任务输入产物未通过核对", data=task)
                      for task in rejected]
            if planned:
                data["tasks"] = [{"id": task["id"], "agent_id": task["agent_id"],
                                  "write_paths": task["write_paths"], "assignment_id": task["ticket"]["assignment_id"]}
                                 for task, _, _ in planned]
                message = ("单行模式按原计划派发任务" if run.get("collaboration_mode") == SERIAL_FALLBACK
                           else "智能分工：向就绪任务分配子 Agent")
                events.append(dict(type="dispatch", message=message, data=data))
            work = [task for task, _, _ in planned]
            def transition(current):
                if (not _accepts_work(current) or current.get("plan_revision") != run["plan_revision"]
                        or current.get("candidate_snapshot_sha256") != run.get("candidate_snapshot_sha256")):
                    return None
                for task, _, context in planned:
                    targets = {task["id"], task.get("followup_of")}
                    notes = [note for note in current.get("task_notes", []) if note["task_id"] in targets]
                    task["ticket"]["note_ids"] = [note["message_id"] for note in notes]
                    context["task_notes"] = notes
                return {"task_graph": graph, "rolling_dispatches": number}, work + rejected, events

            applied = self.store.commit_run_transition(run_id, transition)
            if not applied:
                raise asyncio.CancelledError()
            for task, reservation, context in planned:
                future = asyncio.create_task(self._scheduled_work(run, task, context))
                active[future] = (task, reservation)
            return bool(rejected)
        except BaseException:
            # Active reservations are released by the rolling loop after their workers settle.
            active_reservations = {reservation for _, reservation in active.values()}
            self.scheduler.release([reservation for _, reservation in selected if reservation not in active_reservations])
            raise

    async def _settle_rolling(self, run_id, task, result):
        run = self.store.run(run_id)
        ticket = task["ticket"]
        task["finished_at"] = now()
        patch = None
        if not _accepts_work(run) or ticket["generation"] != self.scheduler.generation:
            raise asyncio.CancelledError()
        try:
            if isinstance(result, BaseException):
                raise result
            result = validate_work(result)
            self._check_repair_scope(run, result["files"])
            sources = await self.sandbox.read(run_id)
            manifest, _ = input_scope(sources, task["effective_reads"])
            if canonical_sha256(manifest) != ticket["input_manifest_sha256"]:
                raise DecisionRejected("Stale task input; candidate was not modified")
            artifact_inputs(task, {node["id"]: node for node in run["task_graph"]}, manifest)
            patch = await self.sandbox.stage_candidate(run_id, result["files"], task["write_paths"])
            if patch["before_sha256"] != canonical_sha256(sources):
                raise SandboxIntegrityError("Rolling candidate changed while staging the patch")
            outputs = task.get("produces", [])
            output_manifest, _ = input_scope(sources, [item["path"] for item in outputs])
            output_manifest.update({entry["path"].casefold(): entry for entry in patch["changed_files"]})
            proposed_paths = {path.casefold() for path in result["files"]}
            artifacts = {}
            for item in outputs:
                path = item["path"].casefold()
                actual = output_manifest.get(path)
                if not actual or path not in proposed_paths:
                    raise DecisionRejected("Worker did not provide a declared output artifact")
                artifacts[item["id"]] = {**actual, "contract_version": item.get("contract_version", "1")}
            task.update(status="succeeded", artifacts=artifacts, result={"summary": result["summary"],
                        "changed_paths": sorted(result["files"]), "patch": patch})
        except (SandboxIntegrityError, OSError):
            raise
        except Exception as exc:
            message = str(exc) if isinstance(exc, (RuntimeErrorSafe, ValueError)) else type(exc).__name__
            task.update(status="failed", error=message, failure_category=self._failure_category(exc))
        event = dict(type="task_result", message="子 Agent 结果已结算", node_id=task["id"], data=task)

        def transition(current):
            if not _accepts_work(current) or current.get("candidate_snapshot_sha256") != run.get("candidate_snapshot_sha256"):
                return None
            graph = current["task_graph"]
            persisted = next((item for item in graph if item["id"] == task["id"]), None)
            if persisted is None or persisted.get("ticket") != ticket or persisted["status"] != "running":
                return None
            graph = [task if item["id"] == task["id"] else item for item in graph]
            _set_ready_times(graph)
            result_summary = {"id": task["id"], "status": task["status"],
                              "result": task.get("result"), "error": task.get("error")}
            fields = {"task_graph": graph, "feedback": {"kind": "execution_results", "results": [result_summary]}}
            if task["status"] == "succeeded" and patch is not None and patch["changed_files"]:
                fields.update(candidate_snapshot_sha256=patch["candidate_sha256"], candidate_origin="natural_candidate",
                              verified_hash=None, verified_runtime_sha256=None)
            return fields, [task], [event]

        if not self.store.commit_run_transition(run_id, transition):
            if not _accepts_work(self.store.run(run_id)):
                raise asyncio.CancelledError()
            raise SandboxIntegrityError("Rolling task receipt or candidate changed before commit")

    async def _wave(self, run_id):
        run = self.store.run(run_id)
        self._require_development(run)
        graph = deepcopy(run["task_graph"])
        wave = run.get("completed_dag_waves", 0) + 1
        token_source = getattr(self.model, "profile_reserved_tokens", None)
        profile_tokens = token_source() if callable(token_source) else None
        schedule_graph, repair_deferred = [], []
        for index, task in enumerate(graph):
            if task["status"] == "pending" and not self._repair_paths_allowed(run, task["write_paths"]):
                schedule_graph.append({**task, "status": "repair_scope"})
                repair_deferred.append({"task_id": task["id"], "ready": False, "dependencies": task["depends_on"],
                                        "graph_order": index, "outcome": "deferred", "reason": "repair_scope"})
            else:
                schedule_graph.append(task)
        chosen, reservations, decisions = self.scheduler.reserve(run, schedule_graph, wave, profile_tokens)
        decisions = sorted(decisions + repair_deferred, key=lambda item: item["graph_order"])
        data = {"schema_version": 1, "run_id": run_id, "wave": wave, "strategy_version": STRATEGY_VERSION,
                "token_load_scope": "profile" if profile_tokens is not None else "run_only", "decisions": decisions}
        if not chosen:
            self.store.event(run_id, "schedule_decision", "本轮暂无可派发任务", data=data)
            reasons = ", ".join(f"{item['task_id']}:{item['reason']}" for item in decisions)
            raise DecisionRejected("No ready tasks: cancel/replace failed dependencies or dispatch new tasks"
                                   + (f" ({reasons})" if reasons else ""))
        phase = "context"
        result_write_fault = {}
        try:
            context = await self._context(run_id)
            phase = "dispatch_persistence"
            selected_at = now()
            for task in chosen:
                task.update(status="running", wave=wave, strategy_version=STRATEGY_VERSION, scheduled_at=selected_at)
            data["tasks"] = [{"id": task["id"], "agent_id": task["agent_id"], "write_paths": task["write_paths"]}
                             for task in chosen]
            dispatch = dict(type="dispatch", message="向本次任务创建的子 Agent 分配就绪任务", data=data)
            self.store.commit_run_evidence(run_id, lambda *_: ({"task_graph": graph}, chosen, [dispatch]))
            phase = "worker_execution"
            # Workers see the same frozen candidate; their independent scopes are occupied until result settlement.
            results = await asyncio.gather(*(self._scheduled_work(run, task, context) for task in chosen),
                                           return_exceptions=True)
            for result in results:
                if isinstance(result, asyncio.CancelledError):
                    raise result
            phase = "result_persistence"
            reserve_blocked = await self._apply_wave_results(run, graph, chosen, results, wave,
                                                            result_write_fault=result_write_fault)
        except BaseException as exc:
            try:
                self._interrupt_wave(run_id, wave, chosen, phase, exc, result_write_fault)
            except Exception as evidence_error:
                # The finalizer reconciles any durable running steps if the immediate evidence write failed.
                LOGGER.error("DAG wave interruption evidence failed: %s", type(evidence_error).__name__)
            raise
        finally:
            self.scheduler.release(reservations)
        if reserve_blocked is not None:
            raise reserve_blocked

    async def _scheduled_work(self, run, task, context):
        task["started_at"] = now()
        started = time.monotonic()
        try:
            return await self.model.work(run, deepcopy(task), deepcopy(context))
        finally:
            task["worker_finished_at"] = now()
            if task.get("strategy_version") == ROLLING_POLICY:
                task["worker_elapsed_ms"] = round((time.monotonic() - started) * 1000)

    def _interrupt_wave(self, run_id, wave, chosen, phase, exc, result_write_fault):
        data = {"schema_version": 1, "run_id": run_id, "wave": wave, "strategy_version": STRATEGY_VERSION,
                "phase": phase, "error_type": type(exc).__name__, "task_ids": [task["id"] for task in chosen]}
        active = {task["id"]: task for task in chosen}

        def plan(run, _steps, events):
            task_id = result_write_fault.get("task_id")
            persisted = task_id is not None and any(
                event["type"] in {"task_result", "integrity_failure"} and event["node_id"] == task_id
                and event["data"].get("wave") == wave for event in events)
            interruption_data = dict(data)
            if task_id is not None:
                interruption_data["result_receipt"] = {"task_id": task_id,
                                                       "state": "confirmed" if persisted else "unconfirmed"}
            interrupted = dict(type="wave_interrupted", message="调度批次中断，已停止提交本批剩余结果",
                               data=interruption_data)
            changes, notices = [], [interrupted]
            graph = run["task_graph"]
            uncertain_patch = False
            for index, task in enumerate(graph):
                if task["id"] not in active or task["status"] != "running" or task.get("wave") != wave:
                    continue
                observed = active[task["id"]]
                timing = {key: observed[key] for key in ("started_at", "worker_finished_at") if key in observed}
                settled = {**task, **timing, "status": "failed", "error": INTERRUPTED_STEP, "finished_at": now()}
                message = "子任务未获完成确认"
                if not persisted and task["id"] == task_id and (patch := result_write_fault.get("patch")):
                    settled["patch_application"] = patch
                    message = ("子任务补丁已写入候选，应用凭证未获确认" if patch["state"] == "applied_evidence_unconfirmed"
                               else "子任务补丁已写入候选，结果回执未获确认")
                    uncertain_patch = True
                graph[index] = settled
                changes.append(settled)
                notices.append(dict(type="task_interrupted", node_id=task["id"], data=settled, message=message))
            fields = {"task_graph": graph} if changes else {}
            if phase == "result_persistence" and changes:
                fields.update(verified_hash=None, verified_runtime_sha256=None)
            if uncertain_patch:
                fields["candidate_origin"] = "natural_candidate" if run.get("project_context") else "model"
            return fields, changes, notices

        self.store.commit_run_evidence(run_id, plan)

    async def _apply_wave_results(self, run, graph, chosen, results, wave, *, result_write_fault=None):
        run_id = run["id"]
        summaries = []
        reserve_blocked = None
        for task, result in zip(chosen, results):
            fields = {"task_graph": graph}
            applied = None
            try:
                if isinstance(result, BaseException):
                    raise result
                current = self.store.run(run_id)
                self._check_repair_scope(current, task["write_paths"])
                self._check_repair_scope(current, result["files"])
                patch = await self.sandbox.apply(run_id, result["files"], task["write_paths"])
                if changed_files := patch.get("changed_files"):
                    applied = {"state": "applied_result_unconfirmed", "files": changed_files,
                               "candidate_sha256": patch["candidate_sha256"],
                               "before_candidate_sha256": patch["before_sha256"]}
                task.update(status="succeeded", result={"summary": result["summary"],
                            "changed_paths": sorted(result["files"]), "patch": patch})
                if result["files"]:
                    fields.update(candidate_origin="natural_candidate" if run.get("project_context") else "model",
                                  verified_hash=None)
            except SandboxIntegrityError as exc:
                task.update(status="failed", error=str(exc), finished_at=now(), integrity_failure=True)
                fields.update(verified_hash=None, verified_runtime_sha256=None)
                if isinstance(exc, SandboxApplyEvidenceError):
                    applied = exc.patch_application
                    task["patch_application"] = applied
                    fields["candidate_origin"] = "natural_candidate" if run.get("project_context") else "model"
                failure = dict(type="integrity_failure", message="候选完整性未获确认，停止运行", node_id=task["id"], data=task)
                try:
                    self.store.commit_run_evidence(run_id, lambda *_: (fields, [task], [failure]))
                except (Exception, asyncio.CancelledError):
                    if result_write_fault is not None:
                        result_write_fault.update(task_id=task["id"], patch=applied)
                    raise
                raise
            except DecisionRejected as exc:
                task.update(status="failed", reason="repair_scope", error=str(exc))
            except Exception as exc:
                if isinstance(exc, FinishingBudgetReached):
                    reserve_blocked = exc
                    task["reason"] = "budget_reserved"
                # Safe transport exceptions never contain HTTP credentials/bodies.
                message = str(exc) if isinstance(exc, (RuntimeErrorSafe, ValueError)) else type(exc).__name__
                task.update(status="failed", error=message)
                if run.get("verification_policy", {}).get("required"):
                    task["failure_category"] = self._failure_category(exc)
            task["finished_at"] = now()
            completed = dict(type="task_result", message="子 Agent 结果已保存", node_id=task["id"], data=task)
            try:
                self.store.commit_run_evidence(run_id, lambda *_: (fields, [task], [completed]))
            except (Exception, asyncio.CancelledError):
                if result_write_fault is not None:
                    result_write_fault.update(task_id=task["id"], patch=applied)
                raise
            summaries.append({"id": task["id"], "status": task["status"],
                              "result": task.get("result"), "error": task.get("error")})
        self._save(run_id, task_graph=graph, completed_dag_waves=wave,
                   feedback={"kind": "execution_results", "results": summaries})
        self.store.snapshot(run_id, "wave", {"task_graph": graph,
                            "candidate_hash": await self.sandbox.fingerprint(run_id)})
        return reserve_blocked

    def _gate_snapshot(self, run, candidate):
        required = run.get("verification_policy", {"required": False})
        index = len(run["verifications"])
        sequence = next((item for item in reversed(run.get("verification_sequences", []))
                         if isinstance(item, dict) and item.get("sequence") == index), {})
        receipts = {}
        ids = sequence.get("receipt_ids", {})
        if required.get("required"):
            try:
                if self.maintainer_suites is None:
                    raise VerificationEvidenceError("maintenance_policy_unavailable")
                self.maintainer_suites.open_suite(required)
            except VerificationEvidenceError as exc:
                missing = completion_gate(run, candidate, {**required, "configuration_error": True}, {}, None)
                return {**missing, "reason": str(exc), "receipt_ids": ids, "failure_category": "integrity_failure"}
            try:
                if not isinstance(ids, dict) or set(ids) - set(ROLES):
                    raise VerificationEvidenceError("receipt_index_invalid")
                for role in ROLES:
                    if role in ids:
                        receipts[role] = self.maintainer_suites.read_receipt(ids[role])
            except VerificationEvidenceError:
                missing = completion_gate(run, candidate, required, {}, None)
                return {**missing, "reason": "receipt_unavailable",
                        "failure_category": "evidence_mismatch"}
        return completion_gate(run, candidate, required, receipts, run.get("quality_review"))

    def _record_gate(self, run_id, stage, result):
        self.store.event(run_id, "completion_gate", "已核对当前候选的完成条件",
                         data={"stage": stage, **result})

    @staticmethod
    def _repair_context(repair):
        return {key: repair[key] for key in ("template_id", "template_version", "failure_category",
                                            "failed_receipt_id", "repair_round", "candidate_sha256", "actual",
                                            "expected", "write_paths")}

    def _stop_repair(self, run_id, repair, reason):
        stopped = {**repair, "status": "stopped", "reason": reason}
        self._save(run_id, status="needs_human", summary="修正已停止，保留候选与验收证据。", repair=stopped)
        self.store.event(run_id, "repair_stopped", "修正停止，等待人工处理",
                         data={**{key: stopped[key] for key in ("candidate_sha256", "repair_round") if key in stopped},
                               "reason": reason})

    def _offer_repair(self, run_id, gate, template, findings):
        run = self.store.run(run_id)
        policy = run["verification_policy"]
        previous = run.get("repair", {})
        failure_sha = gate["candidate_sha256"]
        roles = gate.get("failed_roles", [])
        identity = gate["receipt_ids"].get("maintainer" if "maintainer" in roles else "ai_frozen")
        signature = digest({"category": gate["failure_category"], "findings": findings})
        round_ = previous.get("repair_round", 0)
        if run.get("finishing_state", {}).get("phase") == "finalizing":
            self._stop_repair(run_id, previous, "budget_exhausted")
            return
        if round_ >= 2:
            self._stop_repair(run_id, previous, "repair_limit")
            return
        seen = previous.get("rejected_candidates", [])
        if failure_sha in seen:
            self._stop_repair(run_id, previous, "candidate_repeated")
            return
        if previous.get("failure_signature") == signature:
            self._stop_repair(run_id, previous, "failure_not_improved")
            return
        approved = self.maintainer_suites.approved_repair(policy)
        if approved is None or (template == "repair_requirement" and not findings):
            self._stop_repair(run_id, previous, "repair_not_approved")
            return
        repair = {"status": "pending", "repair_round": round_, "template_id": template, "template_version": 1,
                  "candidate_sha256": failure_sha, "failure_category": gate["failure_category"],
                  "failed_receipt_id": identity, "failure_signature": signature,
                  "rejected_candidates": [*seen, failure_sha], **approved}
        self._save(run_id, repair=repair, feedback={"kind": "repair", **self._repair_context(repair)})
        self.store.event(run_id, "repair_feedback", "已提供经批准的最小修正说明", data=self._repair_context(repair))

    @staticmethod
    def _repair_paths_allowed(run, paths):
        repair = run.get("repair", {})
        return repair.get("status") not in ("pending", "editing") or set(paths) <= set(repair["write_paths"])

    def _check_repair_scope(self, run, paths):
        if not self._repair_paths_allowed(run, paths):
            raise DecisionRejected("Repair may edit only the approved candidate paths.")

    async def _advance_repair(self, run_id):
        run = self.store.run(run_id)
        repair = run.get("repair", {})
        if repair.get("status") not in ("pending", "editing") or run["status"] != "running":
            return
        current = await self.sandbox.fingerprint(run_id)
        if current == repair["candidate_sha256"]:
            self._stop_repair(run_id, repair, "candidate_repeated" if repair["status"] == "editing"
                              else "candidate_unchanged")
            return
        if current in repair["rejected_candidates"]:
            self._stop_repair(run_id, repair, "candidate_repeated")
            return
        if repair["status"] == "pending":
            changed = {**repair, "status": "editing", "repair_round": repair["repair_round"] + 1}
            self._save(run_id, repair=changed)
            self.store.event(run_id, "repair_candidate", "已开始一个候选修正轮次",
                             data={**self._repair_context(changed), "after_candidate_sha256": current})

    async def assess_completion(self, run_id, *, files=None, stage=None):
        """Check persisted receipts against the current bytes before completion or publication."""
        run = self.store.run(run_id)
        policy = run.get("verification_policy", {"required": False})
        current_sha = canonical_sha256(files) if files is not None else await self.sandbox.fingerprint(run_id)
        web = (run.get("bundle") or {}).get("provenance", {}).get("web")
        candidate = {"candidate_sha256": current_sha}
        if web:
            candidate["web_runtime_sha256"] = web_runtime_sha256(web)
        if policy.get("required") and not policy.get("configuration_error"):
            try:
                candidate = await self.sandbox.validation_identity(run_id, policy["image"])
            except (VerificationEvidenceError, RuntimeErrorSafe, OSError, ValueError):
                result = {**completion_gate(run, candidate, {**policy, "configuration_error": True}, {}, None),
                          "reason": "verification_environment_unavailable", "failure_category": "environment_failure"}
            else:
                result = self._gate_snapshot(run, candidate)
                if candidate["candidate_sha256"] != current_sha:
                    result.update(status="blocked", reason="candidate_changed", failure_category="evidence_mismatch")
        else:
            result = self._gate_snapshot(run, candidate)
        if files is not None and current_sha != await self.sandbox.fingerprint(run_id):
            result.update(status="blocked", reason="candidate_changed", failure_category="evidence_mismatch")
        if policy.get("required") and stage:
            self._record_gate(run_id, stage, result)
        return result, candidate

    async def _verify_paired(self, run, scope, calibration):
        run_id, sequence = run["id"], scope["index"]
        policy = run["verification_policy"]
        self._save(run_id, verified_hash=None, verified_runtime_sha256=None)
        if self.maintainer_suites is None:
            raise VerificationEvidenceError("maintenance_policy_unavailable")
        suite = self.maintainer_suites.open_suite(policy)
        try:
            candidate = await self.sandbox.validation_identity(run_id, policy["image"])
        except (RuntimeErrorSafe, OSError, ValueError):
            raise VerificationEvidenceError("verification_environment_unavailable") from None
        if (candidate["candidate_sha256"] != scope["candidate_hash"] or
                policy["runner_sha256"] != candidate["runner_sha256"] or environment_of(policy) != environment_of(candidate)):
            raise VerificationEvidenceError("maintenance_environment_mismatch")
        repair = run.get("repair") or {}
        if not calibration and repair.get("status") == "pending" and repair["candidate_sha256"] == scope["candidate_hash"]:
            self._stop_repair(run_id, repair, "candidate_unchanged")
            return
        summaries, ids = {}, {}
        window = {"role": None, "reason": "not_executed"}
        try:
            for role in ROLES:
                window.update(role=role, reason="environment_failure")
                expected = expected_envelope(run, candidate, policy, role, sequence)
                nonce = uuid4().hex

                def save_private(raw):
                    return self.maintainer_suites.save_raw(expected, nonce, raw)

                left = self._seconds_left(run_id)
                if left is not None and left <= 1:
                    identity = save_private({"status": "not_executed", "container_invoked": False})
                else:
                    try:
                        identity = await self.sandbox.test(
                            run_id, verification_role=role, suite_directory=suite if role == "maintainer" else None,
                            frozen_image=policy["image"], nonce=nonce,
                            command_timeout=min(40, left - 1) if left is not None else 40, save_private=save_private)
                    except asyncio.CancelledError as exc:
                        window["reason"] = "cancelled"
                        if isinstance(exc, VerificationCancelled) and exc.receipt_id:
                            ids[role] = exc.receipt_id
                            summaries[role] = public_receipt(self.maintainer_suites.read_receipt(exc.receipt_id), expected)
                        raise
                    except Exception:
                        # The original result and failure details belong to the executor's private sink.
                        raise VerificationEvidenceError("verification_execution_failed") from None
                summaries[role] = public_receipt(self.maintainer_suites.read_receipt(identity), expected)
                ids[role] = identity
                if left is not None and left <= 1:
                    window["reason"] = "budget_exhausted"
        finally:
            for role in ROLES:
                if role not in summaries:
                    reason = window["reason"] if role == window["role"] else "not_executed"
                    summaries[role] = {**expected_envelope(run, candidate, policy, role, sequence),
                                       "receipt_id": None, "status": "not_executed",
                                       "container_invoked": False, "test_count": 0, "reason": reason}
            sequence_record = {"sequence": sequence, "candidate_sha256": scope["candidate_hash"],
                               "receipt_ids": ids}
            ai = {**scope, **summaries["ai_frozen"], "timestamp": now()}
            self._save(run_id, verifications=run["verifications"] + [ai],
                       verification_sequences=run.get("verification_sequences", []) + [sequence_record],
                       feedback={"kind": "verification", "result": ai})
            for role in ROLES:
                self.store.event(run_id, "verification", "已记录本序次的验收角色",
                                 data={**scope, **summaries[role]})
        gate, _ = await self.assess_completion(run_id, stage="verification")
        if gate["reason"] in ("passed", "semantic_review_missing", "semantic_review_rejected"):
            fields = {"verified_hash": scope["candidate_hash"]}
            if "web_runtime_sha256" in candidate:
                fields["verified_runtime_sha256"] = candidate["web_runtime_sha256"]
            self._save(run_id, **fields)
            if repair.get("status") == "editing":
                self._save(run_id, repair={**repair, "status": "verified"})
            return
        if gate["failure_category"] == "business_assertion":
            if not calibration:
                counts = [{**{key: summaries[role].get(key) for key in ("failures", "errors")},
                           "role": role} for role in gate["failed_roles"]]
                self._offer_repair(run_id, gate, "repair_assertion", counts)
            return
        if calibration and gate["reason"] == "suite_execution_error":
            return
        if gate["failure_category"] == "budget_exhausted":
            raise ModelBudgetExceeded("双套件当前墙钟余额不足，未完成验收")
        raise VerificationEvidenceError(gate["reason"])

    async def _verify(self, run_id, *, calibration=False):
        run = self.store.run(run_id)
        if len(run["verifications"]) >= run["budget"]["max_verifications"]:
            raise ModelBudgetExceeded("Independent verification budget exhausted")
        before = await self.sandbox.fingerprint(run_id)
        baseline = run["candidate_origin"] in ("baseline", "imported_baseline")
        seeded = run["bundle"]["provenance"]["kind"] == "seeded_defect"
        classification = ("seeded_defect_baseline" if seeded else "input_baseline") if baseline else (
            "seeded_experiment_candidate" if seeded else "natural_candidate")
        if baseline and run.get("project_context"):
            classification = "imported_baseline"
        scope = {"index": len(run["verifications"]) + 1, "candidate_hash": before,
                 "candidate_origin": run["candidate_origin"], "classification": classification,
                 "acceptance_origin": "model_generated" if run.get("intake")
                     else run["bundle"]["provenance"].get("acceptance_origin", "maintainer_provided")}
        # This begins preparation, not proof that a Docker container started.
        # Only the completed runtime receipt can establish isolated execution.
        self.store.event(run_id, "verification_started", "已请求独立验收，正在准备隔离环境",
                         data={**scope, "stage": "preparing", "container_confirmed": False})
        interruption_reason = "exception"
        try:
            if run.get("verification_policy", {}).get("required"):
                await self._verify_paired(run, scope, calibration)
                return
            result = await self.sandbox.test(run_id)
            after = await self.sandbox.fingerprint(run_id)
            if before != after:
                interruption_reason = "candidate_changed"
                raise RuntimeErrorSafe("Candidate changed during independent verification")
        except asyncio.CancelledError as exc:
            cleanup = {}
            if isinstance(exc, VerificationCancelled) and not run.get("verification_policy", {}).get("required"):
                cleanup = {"cleanup": exc.cleanup, "result_record": exc.result_record}
            self.store.event(run_id, "verification_interrupted", "验收被取消，未获得可用于完成判定的完整回执",
                             data={**scope, "stage": "interrupted", "status": "blocked",
                                   "reason": "cancelled", "completion_unknown": True, **cleanup})
            raise
        except Exception as exc:
            self.store.event(run_id, "verification_interrupted", "验收异常中断，未获得可用于完成判定的完整回执",
                             data={**scope, "stage": "interrupted", "status": "blocked",
                                   "reason": interruption_reason, "error_type": type(exc).__name__,
                                   "completion_unknown": True})
            raise
        result = {**result, "candidate_hash": before, "candidate_origin": run["candidate_origin"],
                  "classification": classification, "index": len(run["verifications"]) + 1,
                  "timestamp": now()}
        web = run['bundle']['provenance'].get('web')
        if web and (result.get('web_runtime_sha256') != web_runtime_sha256(web)
                    or result.get('image') != web['image_id'] or result.get('dependency_id') != web['dependency_id']
                    or result.get('lock_sha256') != web['lock_sha256']):
            result.update(status='blocked', reason='Web 验收依赖环境与冻结配置不一致。')
        expected_tests = (run.get("acceptance_manifest") or {}).get("total_test_count")
        if expected_tests is not None:
            result["expected_test_count"] = expected_tests
            if result.get("test_count") != expected_tests and result.get("status") != "blocked":
                result.update(status="failed", discovery_mismatch=True,
                              reason="Frozen regression/new acceptance discovery count mismatch")
        if run.get("intake"):
            result["acceptance_origin"] = "model_generated"
        verifications = run["verifications"] + [result]
        passed = (result["status"] == "passed" and result["isolated"] is True
                  and result["exit_code"] == 0 and result.get("test_count", 0) > 0)
        self._save(run_id, verifications=verifications, verified_hash=before if passed else None,
                   feedback={"kind": "verification", "result": result})
        if web:
            self._save(run_id, verified_runtime_sha256=web_runtime_sha256(web) if passed else None)
        self.store.event(run_id, "verification", "独立 Docker 验收已记录", data=result)
        if result["status"] == "blocked":
            raise RuntimeErrorSafe("Docker verification blocked; no host fallback")

    async def _action(self, run_id, decision):
        run = self.store.run(run_id)
        action = decision["action"]
        if run.get("collaboration_mode") == SERIAL_FALLBACK and action in {"edit", "tool", "dispatch", "cancel"}:
            raise DecisionRejected("单行模式沿原计划执行。可以继续执行、验收、完成或停止。")
        if action in {"edit", "tool", "dispatch", "continue"}:
            self._require_development(run)
        if action == "edit":
            await self._main_edit(run, decision)
        elif action == "tool":
            await self._project_tool(run, decision)
        elif action == "dispatch":
            self._dispatch(run, decision)
            await (self._rolling(run_id) if run.get("execution_policy") == ROLLING_POLICY else self._wave(run_id))
        elif action == "continue":
            await (self._rolling(run_id) if run.get("execution_policy") == ROLLING_POLICY else self._wave(run_id))
        elif action == "cancel":
            ids = decision.get("task_ids", [])
            graph = deepcopy(run["task_graph"])
            eligible = {t["id"] for t in graph if t["status"] == "pending"}
            if not ids or not set(ids) <= eligible:
                raise DecisionRejected("Only existing pending tasks can be cancelled")
            cancelled = [task for task in graph if task["id"] in ids]
            for task in cancelled:
                task.update(status="cancelled", finished_at=now())
            fields = {"task_graph": graph, "feedback": {"kind": "cancelled", "task_ids": ids}}
            event = dict(type="plan_revision", message="主 Agent 撤销待执行任务", data=decision)
            if run.get("execution_policy") == ROLLING_POLICY:
                previous = run.get("plan_revision", 0)
                fields["plan_revision"] = previous + 1
                event["data"] = {**decision, "plan_revision": previous + 1}
                if not self.store.commit_run_transition(run_id, lambda current: (fields, cancelled, [event])
                        if _accepts_work(current) and current.get("plan_revision", 0) == previous else None):
                    raise DecisionRejected("The active plan changed before cancellation")
            else:
                for task in cancelled:
                    self.store.step(run_id, task)
                self._save(run_id, **fields)
                self.store.event(run_id, **event)
        elif action == "verify":
            await self._verify(run_id)
        elif action == "finish":
            if any(t["status"] in ("pending", "running") for t in run["task_graph"]):
                raise DecisionRejected("Pending tasks must be completed or explicitly cancelled before finishing")
            await self._finish(run, decision["summary"])
        elif action == "stop":
            self._save(run_id, status="needs_human", summary=decision["summary"])
        else:
            raise DecisionRejected("Unknown controller action")
        if action in ("edit", "dispatch", "continue"):
            await self._advance_repair(run_id)

    async def _finish(self, run, summary):
        run_id = run["id"]
        if run.get("execution_policy") == ROLLING_POLICY:
            required = {target for task in run["task_graph"] for target in task.get("objective_ids", [])}
            committed = {target for task in run["task_graph"] if task["status"] == "succeeded"
                         for target in task.get("objective_ids", [])}
            if required - committed:
                raise DecisionRejected("Delegated objectives lack committed results")
        policy = run.get("verification_policy", {"required": False})
        gate, candidate = await self.assess_completion(run_id, stage="before_review")
        if gate["status"] == "needs_review":
            context = verification_context(candidate, policy) if policy.get("required") else None
            await self._review_quality(run_id, candidate["candidate_sha256"], context)
            gate, _ = await self.assess_completion(run_id, stage="after_review")
        if gate["status"] == "passed":
            self._save(run_id, status="succeeded", summary=summary, verified_hash=gate["candidate_sha256"])
        elif gate["reason"] == "semantic_review_rejected":
            if policy.get("required"):
                review = self.store.run(run_id).get("quality_review") or {}
                self._offer_repair(run_id, gate, "repair_requirement", review.get("issues", []))
            elif gate["reason"] == "semantic_review_rejected" and run.get("quality_review"):
                raise DecisionRejected("当前候选已被原需求语义审查拒绝；请修正或停止，不重复抽样审查同一候选。")
        elif gate["reason"] == "web_runtime_mismatch":
            raise DecisionRejected("Finish requires verification of the current frozen Web dependency runtime")
        else:
            raise DecisionRejected("Finish requires current candidate to pass independent Docker verification"
                                   + (f": {gate['reason']}" if policy.get("required") else ""))

    async def _main_edit(self, run, decision):
        self._require_development(self.store.run(run["id"]))
        if run.get("project_context") is None:
            raise DecisionRejected("Direct main-Agent edits are available only for project runs")
        if any(task["status"] in ("pending", "running") for task in run["task_graph"]):
            raise DecisionRejected("Complete or cancel all active delegated tasks before a direct edit")
        try:
            files = _sources(decision.get("files"))
            for path in files:
                safe_path(path)
        except (RuntimeErrorSafe, ValueError) as exc:
            raise DecisionRejected(str(exc)) from None
        self._check_repair_scope(run, files)
        original = await self.sandbox.read(run["id"])
        try:
            _sources({**original, **files})
        except RuntimeErrorSafe as exc:
            raise DecisionRejected(str(exc)) from None
        before = await self.sandbox.fingerprint(run["id"])
        changed = sorted(path for path in files if files[path] != original.get(path))
        if run.get("execution_policy") == ROLLING_POLICY:
            patch = await self.sandbox.stage_candidate(run["id"], files, list(files))
            if patch["before_sha256"] != before:
                raise SandboxIntegrityError("Main-Agent candidate changed while staging the patch")
            changed = [entry["path"] for entry in patch["changed_files"]]
            feedback = {"kind": "main_edit", "summary": decision["summary"], "changed_paths": changed,
                        "before_sha256": before, "after_sha256": patch["candidate_sha256"], "patch": patch}
            fields = {"feedback": feedback}
            if changed:
                fields.update(candidate_snapshot_sha256=patch["candidate_sha256"], candidate_origin="natural_candidate",
                              verified_hash=None, verified_runtime_sha256=None)
            event = dict(type="main_edit", message="主 Agent 已直接修改候选源码", data=feedback)
            if not self.store.commit_run_transition(run["id"], lambda current: (fields, [], [event])
                    if _accepts_work(current) and current.get("candidate_snapshot_sha256") == run.get("candidate_snapshot_sha256")
                    else None):
                raise SandboxIntegrityError("Main-Agent candidate changed before commit")
            return
        if changed:
            # Invalidate before mutation so a cancelled/failed apply cannot retain
            # evidence for the bytes that existed before the attempted edit.
            self._save(run["id"], verified_hash=None)
        patch = await self.sandbox.apply(run["id"], files, list(files))
        after = await self.sandbox.fingerprint(run["id"])
        # Apply returns trusted evidence; model summaries cannot set verification state.
        feedback = {"kind": "main_edit", "summary": decision["summary"], "changed_paths": changed,
                    "before_sha256": before, "after_sha256": after, "patch": deepcopy(patch)}
        updates = {"feedback": feedback}
        if before != after:
            updates.update(candidate_origin="natural_candidate", verified_hash=None)
        self._save(run["id"], **updates)
        self.store.event(run["id"], "main_edit", "主 Agent 已直接修改候选源码", data=deepcopy(feedback))

    async def _project_tool(self, run, decision):
        self._require_development(self.store.run(run["id"]))
        if run.get("project_context") is None or not callable(self.project_tool_callback):
            raise DecisionRejected("Project tools require a project run and an installed host callback")
        try:
            arguments = validate_project_tool(decision.get("tool"), decision.get("arguments"))
        except ValueError as exc:
            raise DecisionRejected(str(exc)) from None
        name, run_id = decision["tool"], run["id"]
        before = await self.sandbox.fingerprint(run_id)
        scope = {"tool": name, "arguments": deepcopy(arguments), "candidate_sha256": before,
                 "verification_evidence": False}
        self.store.event(run_id, "tool_started", "主 Agent 请求受控项目工具", data={**scope, "status": "running"})
        try:
            returned = await self.project_tool_callback(run_id, name, deepcopy(arguments))
            if not isinstance(returned, dict):
                raise RuntimeErrorSafe("Project tool callback must return a result object")
            # Detach callback-owned objects and reject oversized/unserializable output.
            encoded = json.dumps(returned, ensure_ascii=False, allow_nan=False)
            if len(encoded.encode()) > 65536:
                raise RuntimeErrorSafe("Project tool result exceeds 64 KiB")
            result = json.loads(encoded)
            if result.get("cancelled") is True or result.get("status") == "cancelled":
                raise asyncio.CancelledError("Project tool reported cancellation")
            if result.get("timed_out") is True or result.get("status") in ("timeout", "timed_out"):
                raise TimeoutError("Project tool exceeded its execution deadline")
            if "candidate_sha256" in result and result["candidate_sha256"] != before:
                raise RuntimeErrorSafe("Project tool result belongs to a different candidate hash")
            after = await self.sandbox.fingerprint(run_id)
            if after != before:
                self._save(run_id, verified_hash=None)
                raise SandboxIntegrityError("Project observation tool changed candidate source; verification was invalidated")
            outcome = result.get("status")
            feedback = {"kind": "tool_result", **scope,
                        "status": outcome if outcome in ("blocked", "failed") else "completed", "result": result}
            if outcome in ("blocked", "failed"):
                feedback["recoverable"] = True
            self._save(run_id, feedback=feedback)
            self.store.event(run_id, "tool_result", "主 Agent 工具结果已记录，等待下一步判断", data=deepcopy(feedback))
        except (asyncio.CancelledError, TimeoutError, ModelBudgetExceeded) as exc:
            self._save(run_id, verified_hash=None)
            self.store.event(run_id, "tool_interrupted", "项目工具被中断，未作为普通失败继续执行",
                             data={**scope, "status": "blocked", "error_type": type(exc).__name__, "completion_unknown": True})
            raise
        except SandboxIntegrityError:
            self.store.event(run_id, "integrity_failure", "项目工具改变了候选源码，停止运行", data=scope)
            raise
        except Exception as exc:
            # Read/search/CLI failures can guide a new decision; budget/cancel cannot.
            if await self.sandbox.fingerprint(run_id) != before:
                self._save(run_id, verified_hash=None)
                self.store.event(run_id, "integrity_failure", "失败的项目工具改变了候选源码，停止运行", data=scope)
                raise SandboxIntegrityError("Failed project tool changed candidate source") from None
            message = str(exc) if isinstance(exc, (RuntimeErrorSafe, ValueError, FileNotFoundError)) else type(exc).__name__
            feedback = {"kind": "tool_result", **scope, "status": "failed", "error": message, "recoverable": True}
            self._save(run_id, feedback=feedback)
            self.store.event(run_id, "tool_result", "项目工具失败，错误已反馈给主 Agent", data=deepcopy(feedback))

    @staticmethod
    def _require_development(run):
        if policy_for(run) and run.get("finishing_state", {}).get("phase") == "finalizing":
            raise DecisionRejected("收尾阶段已停止新增任务、代码写入和应用工具。")

    def _seconds_left(self, run_id):
        deadline = self.deadlines.get(run_id)
        return max(0, deadline - time.monotonic()) if deadline is not None else None

    async def _finalize_budget(self, run_id, reason):
        """Freeze development and reuse the ordinary verification/review finish gate."""
        run = self.store.run(run_id)
        state = {"phase": "finalizing", "reason": reason, "started_at": now()}
        self._save(run_id, finishing_state=state, summary="已保留收尾预算，停止扩张并检查当前候选")
        self.store.event(run_id, "budget_finalizing", "进入预算收尾阶段；通过原有验收与审查后才可完成",
                         data={**state, "policy": run["finishing_budget"],
                               "remaining": remaining_budget(run, self._seconds_left(run_id))})
        try:
            if not run.get("bundle") or run.get("intake", {}).get("status") == "pending":
                raise ModelBudgetExceeded("收尾预算不足以完成需求和冻结验收准备。")
            if any(task["status"] in ("pending", "running") for task in run["task_graph"]):
                raise ModelBudgetExceeded("仍有未完成的委派任务，保留原状态并转人工处理。")
            gate, candidate = await self.assess_completion(run_id, stage="budget")
            fingerprint = candidate["candidate_sha256"]
            if gate["status"] == "blocked" and gate["reason"] != "semantic_review_rejected":
                previous = run["verifications"][-1] if run["verifications"] else None
                if previous and previous.get("candidate_hash") == fingerprint and previous["status"] == "failed":
                    raise ModelBudgetExceeded("当前候选已验收失败；收尾阶段不重复相同验收或追加修复。")
                if run.get("verification_policy", {}).get("required") and (
                        gate["failure_category"] in ("integrity_failure", "requirement_gap", "business_assertion")
                        or previous and previous.get("candidate_sha256") == fingerprint):
                    raise ModelBudgetExceeded("收尾不会重复使用同一候选的失败或不完整回执。")
                await self._verify(run_id)
            await self._action(run_id, {"action": "finish", "summary": "预算收尾完成：当前候选已通过冻结验收及所需语义审查。"})
            if self.store.run(run_id)["status"] != "succeeded":
                raise ModelBudgetExceeded("收尾语义审查未通过，不能将测试通过当作需求完成。")
        except (SandboxIntegrityError, VerificationEvidenceError):
            raise
        except (ModelBudgetExceeded, DecisionRejected, RuntimeErrorSafe) as exc:
            self._save(run_id, status="needs_human", summary="预算收尾未完成：" + str(exc))
            self.store.event(run_id, "budget_finalization_stopped", "收尾条件不足，保留证据并转人工处理",
                             data={"reason": str(exc), "error_type": type(exc).__name__,
                                   "remaining": remaining_budget(self.store.run(run_id), self._seconds_left(run_id))})
        else:
            self.store.event(run_id, "budget_finalized", "当前候选通过原有完成门控，预算收尾完成",
                             data={"candidate_hash": self.store.run(run_id)["verified_hash"],
                                   "remaining": remaining_budget(self.store.run(run_id), self._seconds_left(run_id))})

    async def _loop(self, run_id):
        run = self.store.run(run_id)
        if run.get("verification_policy", {}).get("required"):
            if self.maintainer_suites is None:
                raise VerificationEvidenceError("maintenance_policy_unavailable")
            self.maintainer_suites.open_suite(run["verification_policy"])
        if run.get("intake", {}).get("status") == "pending":
            if not await self._prepare_requirement(run_id):
                return
            run = self.store.run(run_id)
        await self.sandbox.prepare(run_id, run["bundle"])
        if (run['bundle']['provenance'].get('web') and run['bundle']['provenance']['kind'] == 'seeded_defect'
                and not run['verifications']):
            await self._verify(run_id, calibration=True)
            if self.store.run(run_id)['verifications'][-1]['status'] != 'failed':
                self._save(run_id, status='needs_human', summary='预设 Web 缺陷未触发冻结验收失败，不能继续作为修正控制。')
                return
        for index in range(run["budget"]["max_steps"]):
            current = self.store.run(run_id)
            reason = finishing_reason(current, self._seconds_left(run_id))
            if reason:
                await self._finalize_budget(run_id, reason)
                return
            decision = await self.model.decide(current, await self._context(run_id))
            record = {"index": index + 1, "timestamp": now(), **decision}
            self._save(run_id, controller_decisions=current["controller_decisions"] + [record])
            self.store.event(run_id, "controller_decision", "主 Agent 决策", data=record)
            reason = finishing_reason(self.store.run(run_id), self._seconds_left(run_id))
            if reason and decision["action"] in {"edit", "tool", "dispatch", "continue"}:
                await self._finalize_budget(run_id, reason)
                return
            try:
                await self._action(run_id, decision)
            except DecisionRejected as exc:
                feedback = {"kind": "decision_rejected", "reason": str(exc), "decision": record}
                self._save(run_id, feedback=feedback)
                self.store.event(run_id, "decision_rejected", str(exc), data=feedback)
            if self.store.run(run_id)["status"] != "running":
                return
        raise ModelBudgetExceeded("Controller decision budget exhausted")

    async def execute(self, run_id):
        run = self.store.run(run_id)
        if not run or run.get("engine") != self.revision:
            raise ValueError("Not an autonomous run")
        if run_id in self.running or run["status"] != "queued":
            return
        lease = self.admission.get(run_id)
        self.running.add(run_id)
        started = time.monotonic()
        business = asyncio.create_task(self._execute_running(run, started))
        try:
            await asyncio.shield(business)
        except asyncio.CancelledError:
            if not business.done():
                business.cancel()
            raise
        finally:
            finalizer = self._queue_finalizer(run_id, lease, business=business, started=started)
            await asyncio.shield(finalizer)

    async def _execute_running(self, run, started):
        run_id = run["id"]
        self.deadlines[run_id] = started + run["budget"]["wall_seconds"]
        set_deadline = getattr(self.model, "set_send_deadline", None)
        if callable(set_deadline):
            set_deadline(run_id, self.deadlines[run_id])
        try:
            fields = {"status": "running", "summary": "主 Agent 正在编排"}
            if run.get("admission") is not None:
                fields["admission"] = {**run["admission"], "execution_started": True}
            self._save(run_id, **fields)
            configuration = (self.model.config(run["budget"]) if hasattr(self.model, "config")
                             else self.runtime.model_config())
            if configuration != run["model_config"]:
                raise RuntimeErrorSafe("Frozen model configuration changed")
            await self._run_with_deadline(run_id, run["budget"]["wall_seconds"])
        except (ModelBudgetExceeded, TimeoutError) as exc:
            self._save(run_id, status="needs_human", summary=str(exc) or "Run wall-time budget exhausted")
            self._record_failure_category(run, exc)
            if self.store.run(run_id).get("finishing_state", {}).get("phase") == "finalizing":
                self.store.event(run_id, "budget_finalization_stopped", "收尾触及原有总预算或硬时限，未宣称完成",
                                 data={"reason": str(exc) or "Run wall-time budget exhausted",
                                       "error_type": type(exc).__name__,
                                       "remaining": remaining_budget(self.store.run(run_id), self._seconds_left(run_id))})
        except asyncio.CancelledError:
            self._save(run_id, status="blocked", summary="运行被中断；保留证据，不自动重放模型调用")
            raise
        except Exception as exc:
            summary = str(exc) if isinstance(exc, (RuntimeErrorSafe, ValueError)) else type(exc).__name__
            self._save(run_id, status="failed", summary=summary)
            self._record_failure_category(run, exc)

    @staticmethod
    def _failure_category(exc):
        if isinstance(exc, (ModelBudgetExceeded, FinishingBudgetReached, TimeoutError)):
            return "budget_exhausted"
        if isinstance(exc, ModelProtocolError):
            return "protocol_format"
        if isinstance(exc, ModelTransportError):
            return "provider_transport"
        if isinstance(exc, SandboxIntegrityError):
            return "integrity_failure"
        if isinstance(exc, VerificationEvidenceError):
            code = str(exc)
            if code.startswith("maintenance_"):
                return "integrity_failure"
            if code.startswith("receipt_") or code == "candidate_changed":
                return "evidence_mismatch"
        return "environment_failure"

    def _record_failure_category(self, run, exc):
        if run.get("verification_policy", {}).get("required"):
            self.store.event(run["id"], "failure_classified", "已记录停止类别",
                             data={"failure_category": self._failure_category(exc), "error_type": type(exc).__name__})

    async def _run_with_deadline(self, run_id, seconds):
        async def main():
            try:
                await self._loop(run_id)
            except FinishingBudgetReached as exc:
                await self._finalize_budget(run_id, str(exc))

        work = asyncio.create_task(main())
        try:
            async with asyncio.timeout(seconds):
                await asyncio.shield(work)
        except (TimeoutError, asyncio.CancelledError):
            # A deadline and an application cancellation may overlap. Let the
            # worker unwind exactly once and preserve its tool cleanup awaits.
            if not work.done():
                self._fence_model(run_id)
                work.cancel()
                settled = asyncio.gather(work, return_exceptions=True)
                try:
                    await asyncio.shield(settled)
                except asyncio.CancelledError:
                    await asyncio.shield(settled)
                    raise
            raise

    def _queue_finalizer(self, run_id, lease, *, business=None, started=None, start_failed=False):
        if run_id not in self.finalizers:
            task = asyncio.create_task(self._finalize(run_id, lease, business, started, start_failed))
            self.finalizers[run_id] = task
            task.add_done_callback(self._report_finalizer_failure)
        return self.finalizers[run_id]

    @staticmethod
    def _report_finalizer_failure(task):
        if not task.cancelled() and (exc := task.exception()) is not None:
            LOGGER.error("Dynamic run finalization failed: %s", type(exc).__name__)

    async def _finalize(self, run_id, lease, business, started, start_failed):
        sealed = False
        try:
            if business is not None:
                (result,) = await asyncio.gather(business, return_exceptions=True)
                start_failed = start_failed or (isinstance(result, Exception))
            self.scheduler.release_run(run_id)
            run = self.store.run(run_id)
            if run is None:
                sealed = True
                return
            if run["status"] in ACTIVE_RUN_STATES:
                status = "failed" if start_failed else "blocked"
                summary = "运行启动失败，已保留记录" if start_failed else "运行被中断；保留证据，不自动重放模型调用"
                self._save(run_id, status=status, summary=summary)
            if lease and not run["admission"]["execution_started"]:
                self.store.event(run_id, "execution_not_started", "运行未进入执行，未发送模型请求")
            duration = round(time.monotonic() - started, 3) if started is not None else None

            if self.project_cleanup_callback is not None:
                try:
                    async with asyncio.timeout(30):
                        await self.project_cleanup_callback(run_id)
                except (Exception, asyncio.CancelledError) as exc:
                    self.store.event(run_id, "tool_cleanup_failed", "工具服务清理未确认，保留 TTL 清理和记录",
                                     data={"error_type": type(exc).__name__, "completion_unknown": True})
            if self.completion_callback is not None:
                try:
                    async with asyncio.timeout(30):
                        publication = await self.completion_callback(run_id)
                    if publication is not None:
                        self._save(run_id, publication=deepcopy(publication))
                except (Exception, asyncio.CancelledError) as exc:
                    message = str(exc) if isinstance(exc, (RuntimeErrorSafe, ValueError)) else type(exc).__name__
                    publication = {"status": "failed", "error": message, "candidate_preserved": True}
                    self._save(run_id, publication=publication)
                    self.store.event(run_id, "publication_failed", "项目版本发布失败；候选与验证证据已保留", data=publication)

            if self.request_completion_callback is not None and run.get("project_id"):
                try:
                    async with asyncio.timeout(30):
                        await self.request_completion_callback(run_id)
                except (Exception, asyncio.CancelledError) as exc:
                    self.store.event(run_id, "request_completion_failed", "项目意图终态未确认，保留记录供恢复",
                                     data={"error_type": type(exc).__name__, "completion_unknown": True,
                                           **({key: value for key, value in lease.receipt().items()
                                               if key in LEASE_FIELDS} if lease else {})})
                    if lease:
                        # Withhold the terminal receipt and slot until the project
                        # intent commits. Startup can retry without publishing again.
                        raise
            self._seal_run(run_id, lease.receipt() if lease else None, duration=duration)
            sealed = True
            if run.get("intake"):
                try:
                    (self.runtime._run_dir(run_id) / "evidence.json").write_text(
                        json.dumps(self.export(run_id), ensure_ascii=False, indent=2), encoding="utf-8")
                except (OSError, RuntimeErrorSafe):
                    self.store.event(run_id, "export_error", "最终文件导出失败；SQLite 记录仍保留")
        finally:
            self.running.discard(run_id)
            self.deadlines.pop(run_id, None)
            if sealed or lease is None:
                self.finalizers.pop(run_id, None)
                release_fence = getattr(self.model, "release_send_fence", None)
                if callable(release_fence):
                    release_fence(run_id)
            if lease and sealed:
                self.admission.release(lease)

    def export(self, run_id):
        return {"run": self.store.run(run_id), "events": self.store.events(run_id),
                "steps": self.store.steps(run_id), "snapshots": self.store.snapshots(run_id, include_context=True)}
