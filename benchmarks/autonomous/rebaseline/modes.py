"""Adapters for the controlled comparisons on the normal project API.

Every role that needs model output delegates to the provided model. The fixed
controller decisions and seeded public intake are frozen experiment inputs.
"""

from __future__ import annotations

from plan import check


STRATEGY_LABELS = {"single": "main-direct-edit", "fixed-serial": "frozen-plan-one-worker-at-a-time",
                   "dynamic": "native-dynamic-decomposition"}
SERIAL_INPUTS = {
    "coupled-arithmetic": [("arithmetic", "arithmetic.py", [], "在原文件增加 subtract 并保留 add。")],
    "invoice-chain": [
        ("parse", "invoice_parse.py", [], "解析并验证三列输入。"),
        ("lines", "invoice_lines.py", ["parse"], "冻结 SKU 标准化行为。"),
        ("totals", "invoice_totals.py", ["lines"], "返回发票统计。"),
        ("report", "invoice_report.py", ["totals"], "通过公开 API 串联前三步。"),
    ],
    "shared-interface": [
        ("priority", "priority.py", [], "实现 normalize_priority 的整数接口。"),
        ("inbox", "inbox.py", ["priority"], "适配 inbox_label 以保持 P数字 输出。"),
        ("queue", "sort_queue.py", ["priority"], "适配 sort_tickets 以使用公共接口和稳定排序。"),
    ],
}


def serial_tasks(fixture):
    if "graph" in fixture:
        fields = ("id", "title", "instructions", "depends_on", "write_paths")
        return [{field: node[field] for field in fields} for node in fixture["graph"]]
    return [{"id": identity, "title": instructions, "instructions": instructions, "depends_on": dependencies,
             "write_paths": [path]} for identity, path, dependencies, instructions in SERIAL_INPUTS[fixture["id"]]]


class DelegatingModel:
    def __init__(self, model):
        self.model = model

    def __getattr__(self, name):
        return getattr(self.model, name)


class StrategyModel(DelegatingModel):
    def __init__(self, model, fixture, arm):
        super().__init__(model)
        check(arm in STRATEGY_LABELS, "Unknown product strategy")
        self.arm = arm
        self.fixture = fixture

    async def decide(self, run, context):
        if self.arm == "dynamic":
            return await self.model.decide(run, context)
        if self.arm == "single":
            return await self.direct_edit(run, context)
        actions = run["controller_decisions"]
        if not actions:
            return {"action": "dispatch", "summary": "按事前固定的工单链顺序实施", "tasks": serial_tasks(self.fixture)}
        if actions[-1]["action"] == "dispatch":
            return {"action": "verify", "summary": "对串行结果执行冻结验收"}
        if run.get("verified_hash") and run["verified_hash"] == context["candidate_hash"]:
            return {"action": "finish", "summary": "对已验证候选执行语义审查和发布门控"}
        return {"action": "stop", "summary": "固定串行候选未按冻结任务链通过验收"}

    async def direct_edit(self, run, context):
        from agentforge.autonomous_model import PROJECT_CONTROLLER_PROMPT, repair_prompt, validate_decision

        allowed_paths = self.fixture.get("allowed_write_paths") or list(self.fixture["base_files"])
        prompt = PROJECT_CONTROLLER_PROMPT + (
            "\n本实验主 Agent 是唯一开发执行者。不得委派 Worker。使用 edit 直接改写允许文件，"
            "或用 verify、finish、只读工具、stop。允许写入：" + ", ".join(allowed_paths))
        value = {**context, "configuration": self.model._configuration(run, run["requirement"], "main")}

        def valid(result):
            result = validate_decision(result)
            if result["action"] not in {"edit", "verify", "finish", "tool", "stop"}:
                raise ValueError("Single execution may not dispatch a Worker")
            if result["action"] == "edit" and not set(result["files"]) <= set(allowed_paths):
                raise ValueError("The direct edit exceeds the frozen write paths")
            if result["action"] == "tool" and result.get("tool") not in {"read_project", "knowledge_search", "candidate_diff"}:
                raise ValueError("Single execution only permits the common read tools")
            return result

        return await self.model._invoke(run, "main", None, repair_prompt(prompt, value), value, valid)


class RepairModel(DelegatingModel):
    def __init__(self, model, fixture, arm):
        super().__init__(model)
        check(arm in {"fixed", "adaptive"}, "Unknown feedback strategy")
        self.arm = arm
        self.fixture = fixture

    async def prepare(self, run, feedback=None):
        return {"status": "ready", "summary": "共用的事前冻结公开需求和验收", "specification": self.fixture["requirement"],
                "assumptions": [], "files": {}, "acceptance": self.fixture["public_acceptance"]}

    async def review_contract(self, run, proposed):
        return {"passed": True, "summary": "受控修复对照使用相同的预注册公开合约", "issues": []}

    async def decide(self, run, context):
        actions = run["controller_decisions"]
        if not actions or actions[-1]["action"] == "dispatch":
            return {"action": "verify", "summary": "执行独立验收以保留失败或复验回执"}
        if run.get("verified_hash") and run["verified_hash"] == context["candidate_hash"]:
            return {"action": "finish", "summary": "复验通过后执行语义审查和发布门控"}
        repair = run.get("repair") or {}
        if repair.get("status") == "pending" and repair.get("repair_round", 0) < 2:
            return {"action": "dispatch", "summary": "启动已获准的修复轮次", "tasks": [
                {"id": f'repair-{repair["repair_round"] + 1}', "title": "修复受控候选",
                 "instructions": "在已批准范围内修复原需求并保留原有行为。",
                 "depends_on": [], "write_paths": repair["write_paths"]}]}
        return {"action": "stop", "summary": "候选仍未通过，按预注册保留失败结果"}

    async def work(self, run, task, context):
        if self.arm == "fixed":
            context = dict(context)
            context.pop("repair", None)
            context["feedback"] = {"kind": "generic_verification_failure", "summary": "验收未通过，按原需求和公开验收修正候选。"}
        return await self.model.work(run, task, context)


def experiment_model(model, slot, task, budget):
    """Return the explicit study adapter, matching worker limit and report label."""
    phase, arm = slot["phase"], slot["arm"]
    if phase == "decomposition":
        limits = {**budget, "max_parallel": 1} if arm == "fixed-serial" else budget
        return StrategyModel(model, task, arm), limits, STRATEGY_LABELS[arm]
    if phase == "repair":
        return RepairModel(model, task, arm), {**budget, "max_parallel": 1}, "feedback-" + arm
    return model, budget, "native-entry"
