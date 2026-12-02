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

- 首次全部新工作区独立复验为 `58 passed in 66.81s`，日志 `final-local-pytest.txt`，输入源码/测试哈希为 `final-local-input-hashes.json`。后续新增完整 `_drive`、空目录/Git 干净工作树及格式重试反例后，64 项终验为 `64 passed in 73.94s`，退出码 0，无失败/跳过。最终源码候选为 `7cab4fe`（`feat: add isolated local workspace development workflow`），业务源码/测试无未提交修改，输入哈希为 `final-local-v2-input-hashes.json`，日志/JUnit 为 `final-local-v2-pytest.txt` / `final-local-v2-junit.xml`。
- 总负责人完成的全平台兼容回归为 1078 passed、291 subtests passed（778.62s），日志 `.agentforge/local-refactor-dev/full-pytest.txt`。该批启动早于最后格式重试实现，后者由独立 local 终验覆盖；不以该旧采集版本替代最终新链路验收。
- 架构岗位已独立复核测试夹具并批准使用。审查发现“大正文在候选冻结后才加进源”导致 C05 证明不足，已改为冻结前创建并断言候选正文存在；另将线程等待加自身 3 秒超时。修订后对应片段/停止/取消及格式用例 6 passed，证据 `format-retry-first.txt`。原证明缺口与修订均留档，不将修订前检查算为强证明。
- 后续完整 scripted `_drive` 反例实际经过两个子 Agent 按需读取、带哈希局部编辑、回执、真实 Python 断言命令、diff、独立只读 reviewer，最终 needs_review；原目录字节不变，名额与任务占位归零。模型 `_post` 全为明确替身，证据 `drive-first-pytest.txt`，不计官方模型结果。
- 浏览器端到端与视觉验收由独立 UX 岗位另行签字；新版材料和解压评委入口尚不由本记录宣称完成。

## 官方批次 b 的独立候选验收

本节的“原目录”仅指 QA 预注册工程的独立 clone，不是受保护的 `D:\未来杯` 原 AgentForge 项目。QA 不发送模型请求、不自行应用，只用真实 API 读取候选并运行维护者断言。

- Python 症状修复：run `67496cebe69c4e94ba0754d5121b4561`，指纹 `8c37fab907597f2e9ae77a0dec7638894961c8dc84d4297d87cac4597fb1b74d`。v3 私有断言和既有回归均通过；审查原始 Python 代码确认数量乘法、正整数及 bool 拒绝，运费 API 保留。应用前 source clone 与预注册基线一致；总负责人实际 apply 后，QA 在真实 source clone 再次执行私有断言及回归通过。
- Node 新功能：run `759ffc6a15b346cebdd842e7c59b1710`，指纹 `487868d319eca7aa693520da218a3c2606da572c83c18edef15bf4eaacb0660d`。私有断言及真实 `node --test` 均通过，代码确认先按名称前缀筛选再分页、原数组不变。总负责人实际 apply 后，真实 source clone 私有断言与回归再次通过。
- Python 跨文件功能：run `6fa2703b3dac45eca6a6a0b0cdfb50b8`，指纹 `990f4753f0e67501b231df4b526b4a169801bc739d686327b6eeb1223c0340ac`。私有函数/CLI 断言及实际 unittest 回归通过，source clone 应用后再验通过。精度限制：实现容许约 1e-9 K 的微小负浮点误差并钳为零；冻结断言验证普通的绝对零度以下输入，没有建立极小精度的严格语义保证。
- Node 大目录故障修复：run `147ae264889b4e94b9f1c46875a92b77`，指纹 `762cfa53a7f93558c39be925e1c70b5b1d47cc24862df1142728b18f984057f2`。私有断言与真实 Node 回归均通过；实际基线 47 文件、305559 字节，所有 28 次模型记录的最大上下文 18706 字节，没有完整 7200 字符 padding 正文；42 个无关 padding 文件哈希保持一致。仅两个实现文件及一个新增测试发生变化。总负责人实际 apply 后，QA 对真实 source clone 私有断言及 Node 回归再次通过，应用指纹与 committed 回执一致。

每项通过前独立检查：私有 suite SHA 与 v3 预注册一致；原 baseline manifest 一致；候选文件独立重算指纹与 diff、已通过命令、review 一致；所有模型用量已知；记录的所有模型 sources 不含私有 suite 路径或完整源码；执行前后候选指纹及源目录预期字节不变。通过记录分别保存于 `.agentforge/local-refactor-live/batch-20261201-b/<case>/independent-acceptance.json`；应用后复验保存 `post-apply-independent-acceptance.json`。

本批包含宿主实现失败及已知用量的模型格式失败/恢复，不能表述为四项首轮无故障成功。Python 派发后的 list 结果触发宿主 `.get` 错误已保留并修复，后续恢复保留成功任务；Node 非 JSON 尾标记失败已保留，格式重试独立记录，不归作代码测试失败。早期批次 a 的停止与失败也保留，不能计入通过。

## 后续修订候选与隔离纠正

64 项对 `7cab4fe` 的签字不自动覆盖之后的代码。之后的实现增加了 Git 状态只读元数据、按单文件与 Unicode 字符游标分页 diff、显式打开触发最近项目排序、主控恢复时的任务图元数据、命令回执按 status 优先显示，以及执行源码归档。最终修订候选需重新终验。

- 独立 Git/恢复相邻验收为 `17 passed, 43 deselected`（39.31s），证据 `git-context-second.txt`。真实大脏 Git 工程的状态不含正文；超过 200000 字节的单路径 HEAD→worktree diff（包含 staged 与 unstaged）按最多 16000 UTF-8 字节逐页返回，Unicode 游标、diff_sha256 一致，全文串接与独立 Git 命令完全相同。另覆盖 excluded、越界、junction、非 Git、无效分页、长文件名状态截断、公开 API offset 映射和最近项目不被轮询改序。
- Git 首轮 `git-first-pytest.txt` 的唯一失败是测试误要求第一页必须出现新增行 marker；合法 Git diff 第一页为删除行。经独立架构复核，将 marker 判据移到全文拼接后，不改变逐页预算、游标、源指纹或全文精确匹配判据。它是测试夹具缺陷，未算为产品缺陷。
- 真实停止/恢复相邻替身验收确认：恢复后的主控能看到已保存任务的 succeeded/interrupted 状态、依赖与文件范围；图元数据不含其他子 Agent 的观察/文件正文；worker 请求不包含其他 worker 的任务图或正文，成功任务不因恢复被隐式重新派发。
- 命令显示回归在 `frontend/tests/localWorkspace.test.ts`：真实回执可能为 `timed_out` 且父进程 exit_code=0；此时显示超时，failed/interrupted 也不被退出码 0 覆盖。命令通过但自改源码时显示需要重新验证。`npm test` 为 127 passed、0 failed，证据 `frontend-final-v2.txt`。
- 隔离纠正：总负责人核查到开工 WSL 为 Stopped、后续为 Running，旧 Runtime 的 wsl 健康检查/启动预检可唤起原发行版。因此不能声称全程 WSL 状态不变；总负责人已向用户说明，并将专用启动服务显式改为 native。未以停止或重建原发行版来掩盖该事件。当前 native 服务健康回执在 `.agentforge/local-refactor-dev/native-health.json`。
- 本岗位的 native 前向边界反例为 `2 passed`（2.77s，`native-first.txt`）：在替身里同时提供 docker/wsl，完整 lifespan 与健康路径只探测/调用 Docker，分别覆盖 native 引擎可用与不可用，连 `which('wsl')` 都未调用，无真实 WSL 操作、无模型调用。这证明修正后的命令选择边界，不是对过去机器状态的追溯证明。
- 最终全部 local 修订版终验为 `79 passed in 100.60s`，退出码 0，无失败/跳过。输入源码/测试哈希先冻结于 `final-local-v3-input-hashes.json`，实际日志/JUnit 为 `final-local-v3-pytest.txt` / `final-local-v3-junit.xml`。命令显式使用副本数据根、native 后端和副本内独立 basetemp。
- 架构岗位已对 Git、recency、native 与前端回执新增夹具再次签字。其建议的自定义规则保留补查亦实际通过：重复登记以触发显式打开后 `private-cache` 自定义 exclusions 仍保留，内容搜索仍不返回排除正文，0 模型；证据 `custom-rules-explicit-open.txt` 与 `custom-rules-explicit-open/evidence.json`。此项是额外实际检查，不重复计入 79 项。

## 第五项空目录工程预注册审查

- 预注册：`.agentforge/local-refactor-architecture/empty-project/preregister.json`，私有套件实际 SHA-256 为 `f10bce709cfc8ef8ae5495198c084f167ab3b4e48c9bd39a58f26c250d34c723`，与预注册一致。
- 独立审阅确认 13 条维护者断言与需求一致：严格整数/bool 拒绝、精确阶段边界与跨周期 carry、暂停时仍验证 tick 输入、暂停/恢复不重置、最终 JSON CLI、非法参数非零退出、至少 6 个真实通过的 unittest 方法。
- 已核查 `maintainer-private/control-evidence.json`：空基线负控制失败、参考实现私有 13/13 和项目 6/6 通过，最后恢复为空目录，0 模型调用。批准该冻结夹具用于官方创建工程验收，未将参考控制计为真实模型结果。
- 官方运行及停止/补充/恢复的真实证据由总负责人执行；候选与应用后维护者验收待实际工单到达后独立签署。

## 2026-12-02 接续验收：finish 协议与分类

- 保留昨日 `finish-protocol-first.txt` 的首次结果：1 failed、5 passed。唯一产品失败是已有真实命令 `passed` 时，主 Agent 返回 `passed:false`，宿主却反馈“当前候选尚无通过的真实测试命令”；该问题属于审查/协议分类错误，不是项目测试失败。测试预期未改。
- 实现修正后，独立新进程复测原 6 项为 **6 passed、43 deselected、8.03s**。证据为 `finish-protocol-retest-20261202.txt`、对应 JUnit 与 `finish-protocol-retest-20261202-input-hashes.json`。缺 `arguments` 的顶层 finish 会保留原响应和真实用量、只执行一次格式重试；连续两次不合规不发送第三次；缺字段或主 Agent 审查未通过不会否认已记录的真实测试；未收尾任务保留原失败回执并反馈实际任务 ID。
- 随后全部 engine 与 budget 相邻检查为 **67 passed、60.74s**，证据 `finish-budget-adjacent-20261202.txt` 与对应 JUnit。覆盖完整派发/局部编辑/真实命令/diff/只读 reviewer 主控链、格式重试、未知结算不可恢复、取消/停止及名额释放、任务图恢复、worker 上下文隔离、预算旧账/在途预留、整观察压缩、显式预算边界和原子计划修订。
- 两次命令均显式使用副本 `.venv`、独立 `AGENTFORGE_DATA_DIR` 和 basetemp、`AGENTFORGE_DOCKER_BACKEND=native`。模型传输全部为明确替身；实际命令为维护者编写的受控 Python 断言，不计官方模型成绩。运行后输入文件哈希与运行前清单一致，见 `finish-budget-adjacent-20261202-post-hashes.json`。
- 第五空目录工单仍须按冻结的 480000-token 继续预注册完成最终只读模型审查、私有 13 项及 README 补充、真实应用与应用后复验。上述平台通过不等于该工单已经交付通过。

## 2026-12-02 第五工单的候选及应用后验收

- 工单 `6946954a25e84d669f13c89abfa1caf2` 在保留停止、两次预算受阻和协议错位记录后，以显式 480000-token 上限完成收尾。最终 43 条调用记录，用量全部已知、无在途，已知 tokens 为 302191；不得表述为首轮无故障成功或用作单/多 Agent 性能比较。
- 候选指纹 `b958730c2d1d2f2fb33aa6d3a86f5f5dfd8c2db5aa0834cc8cafe9969da0f6c6`。预注册私有套件 SHA 未变，13 项维护者断言和实际项目 unittest 9 项通过；原 source clone 仍为空基线，候选/已通过命令/模型只读审查指纹一致，所有模型 sources 均无私有 suite 路径或完整代码。候选签字位于 `.agentforge/local-refactor-live/empty-project/independent-acceptance.json`。
- 在私有套件之外，QA 另读 README、timer/CLI/测试源码，并实际执行文档中的初始 CLI 和暂停/恢复序列，JSON 输出均正确；标准库限制、显式 tick、不等待真实时间及测试命令均与冻结补充一致。证据 `empty-readme-acceptance-20261202.json`，已映射到候选签字。通用 helper 旧 `v3` source 标签仅作元数据更正为单独 empty-project 预注册，原始 attempt 保存，13 个断言未改。
- UX 对真实审查弹框签字后，总负责人实际应用四个文件，application ID 为 `8890136dd7e34543b10343cd2611bebd`。QA 对真实 source clone 执行应用后验收：首次私有结果 12 项逻辑断言通过，嵌套项目测试触发冻结 5 秒超时；单独项目 9 项随后通过。完整原失败在 `empty-private-post-apply-20261202.txt` 及签字目录的 attempt/previous 回执。该首次失败不删除、不记作模型代码修复。
- 在并行的全部 local QA 回归结束后，对同候选、同私有套件 SHA、同命令和同 5 秒阈值只重试一次，13 项私有及 9 项项目测试通过。README 应用后字节与候选签字一致，两条文档 CLI 在实际 source clone 再执行通过。最终 `post-apply-independent-acceptance.json` 为 `passed=true/POST_APPLY_VERIFIED`，包含 README 复验指针、应用凭证和首次失败引用。两份首次失败 receipt 文件共享同一 maintainer command ID，只计一次失败尝试。
- QA 曾在私有 helper 尚运行时提前读取待生成 canonical 文件，出现 `FileNotFoundError`；依赖步骤随后改为等待前一步完成。该 QA 编排错误、已完成的 README 命令及修正保存在 `empty-post-apply-orchestration-20261202.json`，不作为产品失败或额外私有套件尝试。
- 当前完整 local 核心同候选复验为 **117 passed、196.38s**，证据 `final-local-v5-20261202.txt`、JUnit、输入/运行后哈希；全部输入源/测试哈希一致。117 批次仍早于下述 UTF-16 BE 修正，不能自动覆盖编码修订。

## 编码保持缺陷 LW-QA-UTF16-01

- 严重度 P1，受影响入口是本地候选文本 edit（局部补丁及全内容替换）。真实 BE BOM `FEFF` 在编辑后变为 `FFFE`，文本字节序随平台默认 codec 改成 LE；该行为违背已约定的原编码/字节保持，不是模型效果问题。
- 独立四个 LE/BE × 局部/全内容反例冻结在 `test_utf16_bom_endianness_and_other_bytes_survive_edit_and_apply`。首次 **2 failed、2 passed**（4.00s），BE 两项失败，LE 两项正控制通过；来源和其他文件字节不变。原结果 `utf16-first-20261202.txt/JUnit`，每个 fixture 另保存 `utf16-byte-evidence.json` 的原/期望/实际前缀和 SHA。
- 测试只约束可观察的 BOM、端序、CRLF 和未改文件字节，以及工具正文不含 BOM 字符；不强制内部编码标签。应用部分使用明确标注的 synthetic review receipt，零模型调用、零候选代码执行，不计官方工单验收。
- 总负责人复核并最小修正 `_decode/_content` 后，由 QA 重新执行同四项与完整 store/API 相邻回归；结果待追加。在该已发现数据保持缺口复验前，整体工程材料门控不提前放行。

### UTF-16 修正复验与工程签字

- 原 LE/BE × 局部/全内容四项不改判据，连同完整 store/API 相邻回归，独立新进程结果为 **28 passed、29.43s**，无失败或跳过。证据 `utf16-retest-20261202.txt/JUnit`，运行前后业务源及测试哈希一致，见 `utf16-retest-20261202-input-hashes.json` 与 `utf16-retest-20261202-post-hashes.json`。
- BE 原字节序与 BOM、LE、CRLF、未改文件、工具正文无 BOM 字符均通过；包含明确 synthetic gate 的 fixture 实际写回字节也正确。五项官方工程代码和私有断言未因这次平台修正变化，没有新增模型调用，不能宣传成新的 UTF-16 官方模型效果试验。
- **工程准入通过，可开始新版材料制作。** 五项实际工程均已完成候选与应用后独立签字；平台依据是预算/协议修订前全量 1113 项及 291 子测试、之后同源 finish/budget 67 项及全部 local 117 项、最后编码修订 28 项相邻检查，分批、分候选列示，不累加为一个成功率或冒称同一版本一次全量通过。
- 机器可读签字 `.agentforge/local-refactor-qa/engineering-acceptance-20261202.json` 记录五个实际 run ID、应用后证明、当前工作树源哈希、各批次范围及历史失败。原超时、宿主/协议/预算失败、UTF-16 首败、QA 编排失误和 WSL 唤起例外均保留。
- **尚未签署最终发行包。** 新 ZIP 解压、全部文档与 PPT 逐页核对、视频实际播放、相对链接与部署/实跑入口、个人资料排除及源/证据一致性仍需在最终候选产出后独立评委验收；材料制作放行不等于最终交付完成。
