# AgentForge 决赛独立验收矩阵

2026-11-27 · 工单 AF-T1 · 测试负责人

覆盖当前预处理变更和决赛首批功能。本文各用例起草时均为 **待验证**。历史复验可作为样本来源，本轮须重新记录执行结果。

## 1. 运行前准备

1. 记录软件基线 `4f83e05`、待验提交、分支、`git status --short` 和变更清单。未提交差异需要有完整快照及 SHA-256，出验收签字时应能从冻结提交重建。每次变更后重新记录版本。
2. 用全新的测试工作树和单独的测试数据根。导入 `agentforge.app` 前先为模块级 `app = create_app()` 设置临时 `AGENTFORGE_DATA_DIR`。应用级测试复用 `create_app(ROOT, tmp_path / "data", StubRuntime())` 与 HTTPX ASGI 测试方式。浏览器/部署测试用独立解包目录、新端口和测试数据库。若需演示数据，只从已封存演示包复制到测试目录。启动前记录当前配置下的数据目录与服务端口。
3. 记录 Windows/主机标识、Python、Node、WSL 与 Docker 版本、Docker 镜像 ID、依赖锁文件 SHA。已装依赖时用仓库锁文件对齐。替身批次锁死模型传输和 Docker 命令，调用任一即判失败。真实 Docker 批次仅运行冻结测试或可信镜像探针。真实模型批次在取得配额、模型和预算后单独开档，先查端点及模型 ID，密钥仅留本机。
4. 在运行前冻结样本。普通项目采用 `tests/test_projects_api.py` 的 `numbers.py`，导入基线只含 `add(a,b)`，需求增加 `subtract(a,b)` 并保留加法。无项目入口用同等语义的需求和预置替身回复。低层 bundle 取 `tests/test_autonomous_api.py` 的 `BUNDLE`。Web 以现有冻结 Flask 测试样本为准，必须绑定真正或替身所代表的依赖 ID、镜像和锁。正式维护者用例按 V01 冻结，独立于开发模型输入。
5. 每条保存用例 ID、提交或差异指纹、隔离目录、样本指纹、命令、环境、运行/项目 ID、开始与终态时间、请求响应及退出码。保存请求度量和回执并脱敏。对旧记录先后比较运行 ID、事件、候选/版本指纹，不能用工作树是否干净代替数据验证。证据类型标为 **替身**、**真实 Docker**、**真实模型 + Docker**、**只读历史** 或 **UI/安装**。

### 已有定向回归入口

以下命令供执行岗在测试工作树运行。它们覆盖既有行为和 AF-R0-C 的受影响模块。第 3–6 节标明仍需补建的测试夹具和断言。

```powershell
$py = '.\.venv\Scripts\python.exe'
& $py -m pytest -q tests/test_autonomous_api.py tests/test_projects_api.py tests/test_autonomous_engine.py tests/test_engine.py tests/test_api.py
& $py -m pytest -q tests/test_autonomous_sandbox.py tests/test_autonomous_semantic_review.py tests/test_autonomous_verification_events.py tests/test_finishing_budget.py tests/test_model_contract_retry.py
& $py -m pytest -q tests/test_project_tools_adapter.py tests/test_project_tools_engine.py tests/test_project_runner.py tests/test_web_api.py tests/test_web_preview_lifecycle.py
npm --prefix frontend test
npm --prefix frontend run build
```

## 2. AF-R0-C 七文件回归

- **R01 · P0 · 后端可导入和入口不退化**。本批移除 `autonomous_sandbox.py`、`engine.py`、`project_tools.py`、`projects_api.py`、`web_api.py` 中的未用导入。运行第 1 节的 Python 命令，随后在替身 API 中依次检查 `GET /api/health`、`GET /api/workflows`、新建动态需求、导入项目及创建 Web 依赖任务路径。保存命令日志与 API 响应。模块挂载、旧模板、动态沙箱、项目和 Web 工具的正常测试无异常或新增失败才通过。
- **R02 · P1 · 前端类型与样式**。本批移除 `types.ts` 的 `ProjectFile` 接口和 `styles.css` 的两组旧选择器。在验收版本用 `rg -n 'ProjectFile|composer-settings|scope-details' frontend/src frontend/tests` 查剩余引用，随后运行前端测试和构建，并执行 U01–U02。若搜索有结果，先确认是否为有效类型或元素，再判定，不能只凭字符串通过。用前后截图确认当前输入栏、详情、移动端布局和键盘路径可用。

## 3. 动态入口、准入、幂等与恢复

主入口是 `POST /api/autonomous/requests` 和 `POST /api/projects/{project_id}/runs`。两者共用动态执行器，现代码的路由锁分开。另有 `POST /api/autonomous/runs` 接受预定义 bundle，需一并覆盖限额兼容。旧模板 `POST /api/runs` 单列。以接口落实为准，当前预定义 bundle 与无项目需求没有项目幂等键。

- **A01 · P0 · 两入口输入与环境门控**。分别发送正常需求、空字符串、仅空格、8000 字符、8001 字符、未知字段 `mode: "mock"` 和越界预算 `max_parallel: 5`。项目请求用 `base_revision_id`、合法 8–100 字符 `idempotency_key` 和测试导入 ID，并单测跨项目版本、无效/停用配置。正常输入及长度上限应受理，非法请求按合同为 422，跨项目版本为 404。再独立使模型未配置、Docker 不可用，健康合法请求为 409。证据含请求与响应、前后 run 数和调用计数。拒绝没有新增运行、模型调用、容器或版本，才能通过。
- **A02 · P0 · 同键一次执行与同项目冲突**。用两个同步请求对同项目、同 `idempotency_key`、同 payload 提交。替身让运行保持活动，同时提交同键异 payload 与新键同项目。应分别得到两个 201 且 ID 相同、409、409，项目请求行只有一条在途目标，`start` 与模型替身调用只由初次提交触发。已有键先于健康和版本闸门匹配。将原运行置终态并保存或拒绝发布，切换到新 head（如有）再重放原键，应返回旧 ID 与记录，不能重算新版本或重发调用。现有 `test_import_continue_idempotency_configuration_freeze_and_project_history` 主要为串行证据。并发重放及负载已满时同键重放需新增屏障夹具。
- **A03 · P0 · 跨入口共享两个活跃运行**。预先导入至少三个项目。用 `asyncio.Event` 同步提交新需求、普通或 Web 项目运行、另一个项目/预定义 bundle。替身 `engine.start` 登记受事件阻塞的真实 Task，确保受理后不会即时终态。为复现窄时序，在 Web 请求通过容量检查后、开始运行前挂起 `validate_web_runtime`，再从另一入口发两条请求后解除挂起。最终总共两个受理、一个 429；对该时序允许 Web 已占槽或在恢复时重新检查，任何时刻不得有三项活跃。重复调换顺序，并核对任何满载同键重放按 A02 先判。保存每次计数、响应体、事件时间、运行/请求数、被拒请求没有候选目录和资源占用的证明。同路由旧测试 `test_two_run_limit_is_atomic_across_awaiting_health_checks` 不覆盖这个跨路由时序。
- **A04 · P0 · 取消、超时、进程恢复、槽位重新使用**。分别在 C1 Worker 替身等待、C2 Docker 验收等待、C3 终态回调时触发测试宿主取消；用测试时钟/短预算模拟超时。另用同一独立测试数据目录重新创建 app 并进入 lifespan，预置一条带请求记录的未终态项目 run 和一条无需恢复的旧终态 run。检查旧在途转 `blocked` 并记录中断（正常超时按实现为 `needs_human`），未知模型用量保留，无旧任务被重发；取消/超时/重启后第三个调用可进、同项目新键可用。若旧键重放应只给旧记录。用 `test_lifespan_cancels_active_dynamic_run_and_preserves_interruption`、`test_lifespan_marks_prior_dynamic_execution_interrupted_without_replay` 和收尾测试作现有定位。并查任务、项目占位、预算预留和测试容器均已释放。

### A03 基线缺陷回执

2026-11-27，`4f83e05` 工作树，准入两条路由的版本差异仅含 `projects_api.py` 的无引用导入清理。通过 ASGI 进入当前项目和自主路由，用事件替代 Web 预检及任务等待，模型和 Docker 调用均为 0。Web 正常导入后，先挂在旧上限判断之后的 Web 预检，自主入口受理两条，再放行 Web。三条返回 **201、201、201**，实际已登记且未完成的 Task 计数依次 **1、2、3**，三条 `queued` 落库，项目有一条在途幂等记录。诊断脚本退出 0，A03 对现基线仍是失败，决赛候选须按原合同复验。

从仓库根目录在 PowerShell 运行以下替身复现。导入阶段的模块级 app 与实测 app 均写到各自独立临时数据根。

```powershell
$env:PYTHONDONTWRITEBYTECODE = '1'
$env:PYTHONIOENCODING = 'utf-8'
@'
import asyncio, gc, json, os, sqlite3, sys
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path('tests').resolve()))

async def main(root):
    from test_web_api import setup, imported
    app, engine, client = setup(root)
    engine.runtime._command = AsyncMock(side_effect=AssertionError("Docker forbidden"))
    entered, release, keep = asyncio.Event(), asyncio.Event(), asyncio.Event()
    samples = []
    async def block_web(_):
        entered.set()
        await asyncio.wait_for(release.wait(), 5)
    def start(run_id):
        task = engine.tasks[run_id] = asyncio.create_task(keep.wait())
        samples.append(sum(not item.done() for item in engine.tasks.values()))
        return task
    app.state.validate_web_runtime, engine.start = block_web, start
    async with client:
        project = await imported(client)
        body = {"base_revision_id": project["head_revision_id"], "requirement": "QA capacity probe", "idempotency_key": "qa-a03-probe"}
        pending = asyncio.create_task(client.post(f"/api/projects/{project['id']}/runs", json=body))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            first = await client.post("/api/autonomous/requests", json={"requirement": "QA capacity probe one"})
            second = await client.post("/api/autonomous/requests", json={"requirement": "QA capacity probe two"})
            release.set()
            web = await asyncio.wait_for(pending, 5)
            response = await client.get("/api/autonomous/runs")
            codes = [item.status_code for item in (first, second, web)]
            states = [item["status"] for item in response.json()]
            with closing(sqlite3.connect(root / "data/projects/requests.sqlite3")) as db:
                active_project = db.execute("select count(*) from requests where completed = 0").fetchone()[0]
            engine.runtime._post.assert_not_called()
            engine.runtime._command.assert_not_called()
            print(json.dumps({"case":"A03","statuses_autonomous1_autonomous2_web":codes,"engine_active_samples":samples,"peak":max(samples, default=0),"persisted_states":states,"active_project_rows":active_project,"model_requests":0,"docker_commands":0,"violates_cap":max(samples, default=0)>2}))
        finally:
            release.set()
            await asyncio.gather(pending, return_exceptions=True)
            tasks = tuple(engine.tasks.values())
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            assert all(task.done() for task in tasks)

with TemporaryDirectory(prefix="agentforge-qa-a03-") as folder:
    os.environ["AGENTFORGE_DATA_DIR"] = str(Path(folder) / "import-app")
    asyncio.run(main(Path(folder)))
    gc.collect()
'@ | .\.venv\Scripts\python.exe -
```

## 4. DAG 与写集

- **D01 · P0 · 依赖可行与非法图原子拒绝**。用替身控制器从正常入口下发任务。根任务 A、B 分别写 `numbers.py`、`format.py`，C 依赖 A、B，写 `report.py`。记录 Worker 开始、结束及调用上下文，A、B 同批，C 只在两个节点都成功后开始。分别注入环、未知依赖、重复 ID、指向已失败/已取消任务的依赖与越界任务数。非法派发整批拒绝并保留诊断，不能部分落库或调用 Worker。再验证取消失败下游后用不同 ID 重派，旧任务和失败仍在历史。
- **D02 · P0 · 写集保护、角色资格和权限**。两任务分别声明 `numbers.py` 和 `Numbers.py`，必须分批。再让一个 Worker 尝试写另一个任务的分配文件、未授权路径或冻结验收，确保失败记录完整且候选/验收指纹不被意外污染。测试未知/停用角色的拒绝和原冻结角色版本保持可读。启用决赛能力/权限约束后再跑显式的能力不匹配、工具未授权和两个合格角色竞争夹具，要求硬约束先于排序、低负载符合契约、无角色时给出可定位原因。能力交集和排序属新增行为，当前既有角色配置测试不提供这部分证明。
- **D03 · P0 · 动态优先级可重复**。把无依赖的低权任务 L 放在 DAG 列表首，再放长链根 H，后接 H2、H3，`max_parallel=1`。分别使用旧图序与决赛策略，冻结优先级、时钟、任务时长，记录 H 的首开始事件和关键路径等待。再加入已久候任务、同分任务与两个合格角色在不同负载的组合。预期决赛版本按架构约定分数、老化和固定平局顺序分派，事件解释每次选择，批界限和写集不突破。只证明调度顺序与指定替身条件下的时序，性能结论引用正式对照。

## 5. 验证门控与 Repair

- **V01 · P0 · 维护者独立验收分离和校准**。以第 1 节三个入口样本为起点，维护者在候选生成前记录参考、输入基线及带缺陷候选的源码和套件 SHA。普通样本用 `subtract(5,2)=3`、`subtract(-3,4)=-7` 及旧 `add` 行为校准，坏候选用 `abs(a-b)`。Web 样本沿用看板保留新增/修改/筛选的冻结用例，控制候选使按状态筛选返回全部列表。真 Docker 分别跑参考基线、故障及正确参考，要求独立套件全发现，正确参考通过，缺功能/坏候选确实在事先登记的断言失败。Web 可复用 `scripts/verify_web_candidate.py --candidate-json <冻结候选> --web-json <冻结配置> --acceptance <冻结套件> --output <独立路径> --label <控制类型>`。标准库样本如新套件入口尚未接入，用现有沙箱适配器增加维护者夹具后再验。冻结源/预期由验收岗保管，开发模型只能看脱敏失败类别与允许公开的差异。
- **V02 · P0 · 交叉结果与伪通过**。经入口制造 AI 验收通过但维护者独立验收失败，以及 AI 与独立验收通过但语义审查拒绝。另逐项替换缺失/重复回执、容器错误、超时、运行期间候选变化、过期候选 SHA、发现数不符、验收套件 SHA 不符和 Web 环境/镜像不符。对失败与中断须有明确原始证据和状态，不得标成功、授予验收通过或发布项目。通过对照要求所有约定门控通过且指向同候选、冻结验收与运行环境。缺 Docker 时明确阻断及无宿主执行。先运行既有验收/语义测试，再补独立门控与版本发布的 API 夹具。回执数据由替身构造，需与真实 Docker 正反控制证据区分。
- **V03 · P0 · 项目发布与下载一致性**。从项目入口提交，在通过全部启用门控后 GET 项目详情、指定版本、动态运行详情，以及 `/api/projects/{project_id}/revisions/{revision_id}/download`。对照 run ID、candidate SHA、版本源 SHA、回执 SHA 与 ZIP manifest 和源文件，当前版本仅前进一版。用过期 head、同一回调重进、候选改变、审查失败依次测试，预期分别拒绝覆盖、无第二版本、新候选要求新验收或拒绝发布、失败证据保留。在无项目入口另验 `/api/autonomous/runs/{run_id}/candidate.zip` 中未验证候选的标识，以及候选尚未准备时 409。可下载不代表已通过。
- **F01 · P0 · 可修复业务反例**。预置坏候选 `abs(a-b)` 或筛选恒返全表，先真实触发维护者冻结断言。让开发替身在首轮收到脱敏反馈后改为正确实现。最少证据链为第一次运行验收失败与候选 A SHA → 反馈分类、模板/版本与允许写集 → 候选 B SHA → 冻结同一套件复验与审查 → 终态/发布。候选 SHA 必须变化，权限、任务目标与验收 SHA 保持。预设实验使用既有缺陷分类。自然样本从未植入的候选真实失败后才可记为自然修复。
- **F02 · P0 · 不应自动修复的反例**。同一故障两次产出同 SHA/相同无改进失败、预算触发收尾、损坏回执、Docker 故障、供应商 429、格式错误、语义拒绝逐一注入。预期按决赛契约停止、重试传输/格式或提供人工提示，业务修复轮数及总预算不可越过既定上限，预算、基础设施和格式错误不计业务修复。相同候选的审查拒绝不能通过反复抽样抹掉，进入人工时不保存通过版本。需额外核对准备验收的事件与真正获得容器回执的证据，区分“中断”“失败”“完成”。

## 6. 历史、浏览器、安装与压力

- **H01 · P0 · 旧记录只读回放和模板**。在独立数据目录载入已封存样本，先用只读 GET 记录旧模板、旧动态、项目历史版本各一条 ID/指纹及完成态。可用样本有记账 CLI 历史 v2/v3 和演示视频关联的 Flask 自然 run。验收版本重复读取并在 UI 打开协作图、事件与版本，再从 `/api/runs` 用替身执行旧模板一条。旧事件缺新增字段仍能渲染，旧版本源文件、事件和验收语义不变，已终态历史不会重新提交模型。证据含前后摘录、事件序列、历史下载 SHA 和 UI 截图。
- **U01 · P1 · 主操作与键盘**。使用独立服务和可信测试样本，在 1440×900、390×844 打开工作台。分别完成新需求和导入/继续一个项目，确认输入、提交中状态、显示协作图和详情、验证、修改、下载/导出、历史版本和返回项目。键盘以 Tab、Shift+Tab、Enter、Space 检查焦点顺序、详情关闭、返回焦点、按钮可达。从项目中选择历史版本，核下载与“查看开发过程”绑定同一 run。截图、可访问性快照和网络响应记录入档。视觉签字另由 UX 岗执行。
- **U02 · P1 · 失败态、旧事件和预览**。依次打开 `needs_human`、中断和缺新增事件字段的历史样本，确认实际原因可读、有相应操作且不会显示发布成功。通过已准备依赖的 Web 版本启动预览、执行正常增改与筛选、停止；并核对历史版本预览匹配、失败回执、残余容器清理。保存起止预览 ID、网络回执和截图。先用替身做状态和路由；申请并运行真实 Docker 才可记真实预览通过。
- **I01 · P0 · 评委包和换机**。执行版提交前冻结 ZIP 与 SHA，解压至新目录，检查同名唯一顶层、评审入口、版本和素材，按公开说明运行 `部署.ps1 -CheckOnly` 及 `一键启动.ps1 -SelfTest`。已有 WSL 发行版时，`-SelfTest` 中的镜像 inspect 可能调用发行版，需如实记录实际宿主行为。准备包内测试副本后以 `一键启动.ps1 -Port <独立端口> -SkipSandbox -NoBrowser` 验无 Key 历史回放，不应覆盖已存在的数据；使用另一可用机器按指南安装锁定依赖和批准的 Docker/WSL，执行 `scripts\verify.ps1`、前端 `npm test` 和 `scripts\probe_sandbox.py --output <新报告>`。经授权再走真实模型的一次动态项目闭环。记录安装、启动、环境、退出、探针和版本下载，按同机/换机分别签字。
- **C01 · P0 · 并发压测最小执行**。A03 先过。使用独立项目和同步屏障，按同时提交 1、2、4、8，每档 5 个预注册重复，冻结工作量、时钟、环境和观测窗口。先走固定时长模型和 Docker 替身。随后保留相同口径，在 1/2 个活动运行档用真实隔离执行固定候选，最后在明确配额下执行 1/2 个活动运行的真实模型复核。记录每次受理、首有效进展、终态、平台 429、供应商 429、资源峰值和回收。成功率按所有提交和已受理两个分母，P50/P95 使用固定算法及原始样本，吞吐按同一观测窗口计算。系统层通过条件是限额/拒绝正确、无资源泄漏、测试目录中没有无效版本或跨项目污染。性能数据按条件报告。

## 7. 状态、返修与签字

- 矩阵共 **19 项**。本次基线诊断只运行了 A03 的替身窄时序变体，失败 1 项，其余 18 项待验证。决赛候选尚未执行。单项下有多个变体时逐变体记录。结果可记通过、失败、待验证、阻塞，阻塞写明缺失的依赖、输入或授权。
- 每条证据按 `用例ID / 提交 / 尝试号` 保存。缺陷附严重度、入口、请求/前置状态、复现步骤、预期/实际、日志位置和建议回归用例。修后重跑失败用例、相邻入口与既有高风险项，原失败留档。
- 先放行 R01、A01–A04、D01–D03、V01–V03、F01–F02、H01、I01、C01。回执造假、错误成功/发布、第三个活动运行、重复计费、旧历史损坏或安全写集越权均阻断发布。送签需开发、测试分别确认提交及失败归因，材料使用匹配同一候选的可定位证据。
