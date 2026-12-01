# 本地工作区重构独立验收记录

## 范围与冻结原则

- 日期：2026-12-01（Asia/Shanghai）。唯一实施根为 `D:\未来杯\重构工作区\AgentForge`。
- 接手候选：分支 `codex/local-workspace-refactor`，HEAD `cd78fc2b6206eb091ddb0f33e3db59ac1b3772ae`。接手时已有未跟踪历史材料，不作为本次新增产物或新功能证据。
- 本记录由独立测试岗位维护；不修改业务实现。模型/Docker 替身测试只证明编排行为，不证明真实模型效果或候选执行。
- 首次冻结的行为预期在下文。修订验收判据必须追加原因、影响用例和审查人，不覆盖原失败记录。
- 测试项目、数据库、日志都放在副本的 `.agentforge/local-refactor-qa` 内，显式设置 `AGENTFORGE_DATA_DIR`；pytest 使用该目录下独立 `--basetemp`。
- 本岗位未读取原项目 `.env`，未停止或更改原服务、WSL、Docker，未执行任何外部提交。

## 接手核查

- 副本 Python：3.13.5；Node：v24.14.1。使用副本 `.venv\Scripts\python.exe`。
- 2026-12-01 核查时 TCP 8000–8020 无监听；该观察不代表所有原服务均未运行，不能据此停止任何未知进程。
- `pytest.ini` 仅收集 `tests/`，`pythonpath = backend`。
- 旧项目 API 以 FastAPI `create_app(ROOT, tmp_path / 'data', StubRuntime())` 和 httpx ASGITransport 验证；显式假模型地址为 `example.invalid`，禁止模型和 Docker 调用的断言已存在。
- 旧 `ProjectTools.__call__` 在工具分支前调用 `sandbox.read(run_id)` 读取完整候选。新工作区测试必须确认按需工具及模型输入路径不依赖该全量映射。

## 旧行为回归

实际命令（PowerShell，工作目录为副本）：

```powershell
$env:AGENTFORGE_DATA_DIR = 'D:\未来杯\重构工作区\AgentForge\.agentforge\local-refactor-qa\data'
.\.venv\Scripts\python.exe -m pytest -q tests/test_projects.py tests/test_projects_api.py tests/test_project_tools_engine.py tests/test_finals_rolling_execution.py tests/test_finals_candidate_snapshots.py tests/test_finals_terminal_recovery.py tests/test_finals_admission.py --basetemp='.agentforge/local-refactor-qa/pytest-baseline' --junitxml='.agentforge/local-refactor-qa/baseline-junit.xml'
```

- 本次运行结果：`101 passed, 85 subtests passed in 132.00s`，退出码 0。
- 原始输出：`.agentforge/local-refactor-qa/baseline-pytest.txt`。
- 用例明细：`.agentforge/local-refactor-qa/baseline-junit.xml`。
- 来源：旧平台 API、工具、调度、候选指纹、并发准入与硬退出恢复测试，全部为隔离数据库及显式替身。不能标为新工作区验收通过。

前端基线命令：在副本 `frontend` 执行 `npm test -- --test-name-pattern='project|collaboration|graph'`。Node 实际收集了全部 124 项，结果为 `124 passed / 0 failed / 0 skipped`，退出码 0。原始输出在 `.agentforge/local-refactor-qa/frontend-baseline.txt`；该测试是前端投影与输入规则测试，不是浏览器端到端验收。

## 新工作区事前验收矩阵 v1

### B. 登记与浏览

- B01：登记空目录、非 Git Python 工程、Git 干净工程，重启后最近打开记录可查；登记本身不改目录内容。
- B02：Git 已修改文件、相关未跟踪文件均可浏览；后续候选内容与任务开始实际内容一致，不只复制 HEAD。
- B03：中文、空格和长路径正常；不存在、已移动、不可访问目录有可达失败，保留原登记信息。
- B04：绝对路径、`..`、盘符变体、编码分隔符、符号链接及 Windows junction 越界被拒；链接循环不死循环。
- B05：默认排除 `.git`、依赖、缓存和构建目录，用户可查看并调整规则；敏感/排除内容不隐式进入模型。

### C. 按需工具与模型上下文

- C01：超过 32 源文件、256 KiB 总量及 64 KiB 单文件的真实项目可登记/搜索/分页读取；目录容量不等于模型单次上下文预算。
- C02：文件名与关键词检索按需返回可核对的相对路径、行号、内容和截断信息；分页不重不漏。
- C03：按行读取只返回请求片段；二进制或不支持编码有明确元数据，不能静默替换字节。
- C04：Git 状态与 diff 来自登记目录或候选，并标明范围；工具失败不能成为测试通过证据。
- C05：模型整理、复核和子 Agent 请求均只有允许的元数据及检索片段，来源和截断可追溯；将全项目读取方法替换为会报错的负控制后按需路径仍可执行。

### D. 候选与变更

- D01：候选与原目录隔离，创建/编辑/删除/重命名仅修改候选；保留其他编码、换行和二进制原字节。
- D02：局部补丁校验预期旧内容或哈希；错位/重复/过期补丁受控拒绝，不能猜测应用。
- D03：读取集、写入集和候选根由宿主核查；越界和大小写别名不能绕过。
- D04：每个变更与 run/task/agent、前后指纹及事件关联；候选下载与 diff 对应同一指纹。

### E. 调度与可视化

- E01：独立写集及时并行；读写冲突、任务依赖、能力/范围/容量不满足时不派发并显示理由。
- E02：任务实际回执、工具调用、局部变更、命令与失败投影到协作图；历史回放不产生请求。
- E03：可恢复派发故障且所有已派请求与用量结算后才沿原计划单行恢复；未知状态暂停且不重复派发。
- E04：两个活跃运行与第三请求受控 429；同项目冲突和重复键返回一致结果；取消/超时/重启后资源释放。供应商 429 与平台容量 429 分别记录。

### F. 命令、审查与应用

- F01：Python 和 Node 各完成跨文件真实修改，执行项目现有测试/构建，记录 cwd、命令、环境、输出、退出码及候选指纹。
- F02：缺命令、缺依赖、失败、超时、执行环境不可用均有真实失败回执，不能标通过；命令仅在授权候选执行环境。
- F03：审查前后候选变化使旧验收失效；拒绝审查不能应用。
- F04：应用前逐文件核对任务基线与当前原内容。用户在运行中修改原文件时返回冲突，原目录保持用户内容，候选可下载/继续查看。
- F05：新增/删除/重命名/移动正确应用；新增目标已占用、父目录改变等冲突受控拒绝。
- F06：模拟应用一半写入失败与进程硬退出，持久日志可查且重试不重复提交、不覆盖后续用户编辑；成功/冲突/失败逐文件可回查。
- F07：重复应用键、重启后重试和跨项目/跨工单引用拒绝行为可重放。

### G. 中途输入、停止与恢复

- G01：运行中补充需求保留顺序和来源，后续主 Agent 可见；已经完成动作和在途动作不被改写为未发生。
- G02：停止时保留已产生候选、事件与资源结算；关闭浏览器不会丢失后台记录。
- G03：程序重启后显示中断阶段、已执行命令和未知结算；恢复不重放有副作用动作。
- G04：两个项目/工单并行使用独立候选、日志和数据库关联，不能相互读写。

### H. 兼容及真实验收

- H01：从已核对副本数据库另制 QA 副本验证迁移，迁移前后旧历史工单、回执、V1/V2 ZIP 可读；旧 DB 原件不变。
- H02：旧界面模板与 API、离线回放保留；浏览器关键路径含键盘、错误反馈、差异、测试和下载。视觉签字由独立视觉岗位完成。
- H03：真实 DeepSeek 验收事前冻结 fixture、需求、环境、预期和官方模型配置，至少覆盖症状修复、新功能回归、Python/Node 跨文件、多文件大项目。
- H04：真实调用、工具、变更、测试、应用、用量及未知结算均留档；维护者验收保存在开发模型上下文之外。
- H05：新代码、真实运行和独立验收完成前，不能将本矩阵计划写成已实现/已通过，也不制作宣传数字或新版正式包。

## 证据与缺陷记录规则

每次运行追加候选 Git SHA/未提交差异、fixture SHA-256、环境、命令、开始/结束时间、原始回执和通过/失败/未验数量。失败保留第一次同候选同输入输出；实现修复后先核查差异，再运行原反例及相邻路径。测试夹具缺陷单独记，不据此删除产品失败。

## 2026-12-01 实际执行与返修

### 新文件系统与编排首轮

- `new-first-pytest.txt` / `new-first-junit.xml`：13 个 store 用例及 4 个 fixture 控制，共 `3 failed, 14 passed`。保留首次失败。
- 缺陷 LW-QA-01（P1）：应用已写入原文件后，`event(..., **receipt)` 因重复 `run_id` 抛 TypeError，使调用方观察到失败但文件已经应用。命中增删重命名与失败回滚后重试两例。实现岗修复后，相同反例通过。
- 缺陷 LW-QA-02：Git `.gitignore` 忽略目录仍进入候选。实现岗冻结 ignored 清单并排除后，脏文件与未跟踪文件保留、忽略目录不复制的原反例通过。
- `new-second-pytest.txt`：`34 passed, 1 failed`。唯一失败是测试 Mock 将内部 `start` 固定为单参数，而实现增加了 lease 参数；停止、用量结算、候选保留均已通过。测试修订为“只调用一次且首参为相同 run_id”，未降低任何产品行为预期。相邻 stop/restart/unknown 三项随后 `3 passed`，证据 `engine-recovery-retest.txt`。
- 独立文件系统覆盖已实际通过：超过 32 文件/256 KiB/64 KiB 的候选与按行读取；Git 脏文件与未跟踪文件；中文/空格与超过 260 字符深路径；Windows junction 越界与循环；二进制原字节、GB18030 编辑与 CRLF 保留；过期补丁拒绝；来源冲突；增删重命名；幂等重启应用。

### 准入、调度与未知结算

- `engine-admission-first.txt`：已结算派发故障后单行恢复、未知结算暂停两项通过；“协程首步前取消”与“resume 写记录失败”两项失败，名额均泄漏为 active=1。已交实现岗修复，保留原证据。
- `api-first-pytest.txt`：两项公开 API 测试通过。覆盖无 Key 浏览、路径错误、共享两活跃运行/第三请求 429、同项目冲突、满额原键回放、lease identity、补充需求及停止后的名额释放。
- `cancel-sent-first.txt`：LW-QA-03（P1）实证失败。替身线程已经 `begin_send` 后取消协程，原实现将 run 标 interrupted，却保留 `unknown_settlement=False` 与 sending 记录，可能再次发送。实现岗随后修复为 outcome_unknown 并禁止恢复；最终独立复验使用同一原反例，不修改判据。
- 上述 429 为平台容量 429，均不是供应商限流。所有编排模型响应均为 `example.invalid` 替身，不能作为官方模型证据。

### 真实命令与恢复

- `command-first-pytest.txt` / `command-first-junit.xml`：10 项真实命令/子进程测试及 5 项相邻编排检查，共 `15 passed`（18.11s）。
- Python、Node、npm 实际执行并核对候选 cwd、文件输出、退出码；真实缺依赖返回失败；只允许规定命令入口；测试假凭据及数据目录变量未继承；输出超过 64,000 字节时截断明确。
- Windows 下四种组合（父进程退出/超时 × 子孙继承/脱离 stdout）均记录父/子/孙真实 PID，结束后只核查本夹具的三个 PID，残留均为零。逐例 `process-evidence.json` 保存在 `pytest-command-first` 目录。
- 命令执行期间修改源码会使回执 `candidate_fingerprint=None`、`verification_eligible=False`，不能用于应用新候选。
- `store-recovery-first.txt`：四项通过，包括在原文件 replace 后、日志追加前 `os._exit(81)` 的真实硬退出；重启后逐文件回滚且可幂等重试；崩溃后用户再次编辑则保留用户字节并标 needs_recovery；旧指纹回执不得验证新候选，旧失败历史不被删除。
- `review-first-pytest.txt`：三项通过。只读 reviewer 的写入请求拒绝，工具 actor 为 reviewer；审查期间补充需求触发主 Agent 和 reviewer 使用新消息再次审查；公开应用接口需要明确 reviewed fingerprint，成功后重复键返回同一回执。

### 真实历史数据库兼容

- 从交接已核对的副本数据库，以 SQLite 只读 immutable 连接在线备份到 `.agentforge/local-refactor-qa/historical-20261201`，测试只修改该 QA 数据目录。5 个源与 QA 副本 `quick_check` 均为 ok。
- 真实历史数据包含 3 条动态工单、3 个项目。所有 3 条动态 API 导出可读；三个项目 V1/V2 共 6 个 ZIP 逐文件与保存版本全文比较一致。新增本地工作区登记后，旧导出响应哈希保持一致。源数据库文件 SHA-256 未变。证据 `historical-20261201/evidence.json`。
- 另从副本主旧数据库在线备份到 `historical-legacy-20261201`。18 条旧工单列表可读，首尾两条旧工单分别保有 44/108 事件、8/14 steps、7/12 snapshots；登记本地工作区前后响应哈希未变，源 DB bytes 未变。旧候选运行目录未复制，动态 diff 明确标为不可用替身，未将其算成历史候选执行。证据 `historical-legacy-20261201/evidence.json`。

### 官方模型验收预注册

- 四工程：`python-symptom`、`node-feature`、`python-cross-file`、`node-large`。最后一项为 47 文件、超过 256 KiB 的 Node 工程。基线与私有套件 SHA-256 保存在每例 preregister.json。
- 私有维护者套件放在 project 的相邻目录，不进入开发模型工作区。每例都先确认原基线不能通过新功能断言，再确认维护者参考改动通过私有断言和旧测试，最后还原全部基线字节。控制只执行维护者编写的代码，模型调用数为 0。
- v1 控制输出存在 Windows 默认 GBK 解码 Node UTF-8 输出警告；只修复测试采集编码为 UTF-8，原警告保留。v2 重复控制无警告。
- 在官方调用开始前，经总负责人审查，v3 将 Python 症状需求明确为“quantity 必须为正整数，布尔值/零/负数/小数抛 ValueError”，与原私有断言一致；仅调整需求措辞，不改断言或源基线。v2 预注册原件保留。正式使用 `.agentforge/local-refactor-qa/real-fixtures-v3`，4 个负控制、正控制及旧回归全部通过，证据 `fixture-preregister-v3.txt`。
- 官方模型批次由总负责人运行，独立测试岗位待候选实际 needs_review 后执行 v3 私有套件。任何停止、失败、未知结果和重试单独留档，不计为成功。

### 当前签字边界

- 最终全部新工作区测试正在独立复验，输入源码/测试哈希已先保存为 `final-local-input-hashes.json`，最终结果待追加。
- 浏览器端到端、视觉签字、新版材料和解压评委入口尚不由本记录宣称完成。真实模型四工程的最终维护者验收也尚未签字。
