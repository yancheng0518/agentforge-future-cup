# 本地工作区重构契约（LW-A1，修订 4）

2026-12-01。状态：修订 4，一期工程 `7cab4fe` 后补最近打开与单路径 Git 差异合同，架构代码走查完成，真实模型及完整行为按阶段准入文件逐项验收。本文的规范性走查不代表所有产品交付已经通过。

## 范围与调用链基线

唯一实施根是 `D:\未来杯\重构工作区\AgentForge`。新运行数据应放在该副本内的独立数据根；不得使用复制的历史数据库做新运行，不得停止原服务，不得注册或挂载热拷贝虚拟磁盘。

已阅读当前 README、`app.py`、`autonomous_api.py`、`projects_api.py`、`projects.py`、`project_tools.py`、`autonomous.py`、`autonomous_model.py`、`autonomous_scheduler.py`、`autonomous_admission.py` 与 `collaborationGraph.ts`。决赛旧流程仅用于了解现有行为，旧评测待办不属于本轮执行计划。

当前正常调用链为：`create_app` → `mount_autonomous` → `mount_projects` → `ProjectStore.import_project` → `create_run_from_project` → `_prepare_requirement` → `AutonomousModel.prepare/review_contract` → `_context` → 控制/派发 → `AutonomousSandbox` 候选修改及 Docker 验证 → 质量审查 → 项目版本发布。SQLite `Store` 保存运行和事件，`ProjectStore` 保存不可变的版本正文；前端按事件前缀投影协作图。

真实目录不能仅把现有上限调大：`ProjectStore._files`、`create_run_from_project`、`_context`、`prepare`、`review_contract`、`ProjectTools.__call__` 均以完整正文映射为输入。工具即使分页输出，调用前也已读取整个候选。`AutonomousModel._invoke` 的 180,000 UTF-8 字节门槛、单次输出 token 和工单总预算相互独立。

首版采用新增本地工作区入口和独立存储适配器；原快照 `/api/projects`、`/api/autonomous` 及下载保持原合同。新模式不得先转为旧快照再执行，否则会重新遇到旧限制。可复用调度器、官方传输/计量、事件展示，但不能复用携带全量正文的上下文构造。

## 文件与职责

- `local_workspace.py`：真实路径、登记、规则、分页目录/搜索/读取、字节清单、候选和差异、应用日志与恢复；由本地工作区实现岗位所有。
- `local_api.py`：严格输入、错误映射、共享准入和应用确认；由总负责人所有。`app.py` 增加挂载和生命周期钩子。
- `local_engine.py`：本地运行状态、任务图、按需模型循环、工具授权、取消与恢复、Prompt 与独立只读审查；由总负责人所有。模型协议内聚于此文件，复用已有官方底层传输/真实计量。
- `local_execution.py`：候选命令、超时、输出和 Windows Job/进程组所有权；由总负责人所有。
- 前端工作区入口/面板由前端岗位所有；旧 `projects.ts` 只负责旧模式。事件适配由总负责人协调，独立 QA 负责 `tests/test_local_*` 与浏览器端到端证据。

以上为一期实际文件名。业务代码已冻结用于官方实跑；接口和不变量变更应先在本文追加修订，不能在实跑中替换冻结实现。

## 工作区和工具合同

登记输入为绝对本机路径、可选显示名与排除规则。记录 `id/root/real_root/name/kind/created_at/last_opened_at/exclusions/schema_version`，不把源码放入登记 JSON。真实路径每次使用重新校验；根消失、被移动或变为链接时返回明确不可用状态，不能自动猜测替代路径。Windows 根比较使用规范化真实路径和大小写规则，不能用字符串前缀判断父子关系。

默认排除 `.git`、依赖目录、虚拟环境、缓存、生成物和产品自己的运行数据。返回实际规则及排除统计，允许用户显式调整普通规则；`.git`、密钥来源和工作台数据根为不可遍历内部边界。Git 忽略规则与扫描排除不是同一概念，元数据分别说明。首版不复制 Git 忽略的未跟踪内容，以 `git ls-files --others --ignored --exclude-standard --directory -z` 获取，冻结在运行的 `git_ignored` 中；已跟踪文件不因 Git ignore 被排除，仍受显式扫描规则约束。排除内容不进入模型，依赖如何准备或复用必须在候选环境报告中列明。

链接/junction 默认只列为链接，不递归、不复制目标、不允许读写目标。扫描对文件和目录执行 `lstat` 与真实路径边界校验；遇 reparse point、循环、不可访问项记入 `skipped`。所有后续读取、补丁和应用也重复校验，避免扫描后替换链接。暂不承诺跨平台保留链接语义。

一期 API（以 `local_api.py` 的严格输入为准）：

- `POST /api/local-workspaces`：`{path,name?,exclude_patterns?}`，201 返回工作区；同真实根重复登记返回现有记录。
- `GET /api/local-workspaces`：最近打开记录及当前可访问状态。
- `PUT /api/local-workspaces/{id}/rules`：`{exclude_patterns:[...]}`，更新普通扫描排除规则；已创建候选保持自己的冻结规则。
- `GET /api/local-workspaces/{id}/tree?path=&offset=&limit=`：直接子项，返回 `entries/next_cursor/truncated/skipped/exclusions`，不返回正文。
- `GET /api/local-workspaces/{id}/search?q=&mode=content|filename&path=&offset=&limit=`：文字关键词或文件名检索，返回路径、行号、有限片段和截断来源；二进制不可当文本检索。
- `GET /api/local-workspaces/{id}/file?path=&start_line=1&limit=200&start_column=0`：返回 `path/encoding/newline/sha256/size/start_line/end_line/total_lines/content/truncated/next_start_line/next_start_column`；正文最多 16000 UTF-8 字节，超长行按列续读，普通读取按行续读。二进制返回元数据和 `binary=true`。
- `GET /api/local-workspaces/{id}/git`：只返回参数化 `git status --porcelain` 与 HEAD 等元数据，不带 diff 正文；状态本身限 16000 UTF-8 字节并报告截断，非 Git 返回 `kind=directory`。
- `GET /api/local-workspaces/{id}/git-diff?path=&offset=0&limit=12000`：读取原 Git 一个 literal 文件路径的 HEAD→工作树差异，包含 staged 和 unstaged；unborn 分支退至 index。offset/next_cursor 以 Unicode 字符计，单页正文同时限 16000 UTF-8 字节；返回 `source=original_git/path/diff/start_cursor/end_cursor/next_cursor/truncated/total_characters/diff_sha256/head`，跨页先核同一 diff_sha256，防止源变化导致混合分页。未跟踪正文通过 read_file 读取。越界、排除、链接拒绝，命令带 `--no-optional-locks/--literal-pathspecs/--no-ext-diff/--no-textconv`。
- `POST /api/local-workspaces/{id}/runs`：需求、预算、命令权限及客户端幂等键，创建任务开始时基线和候选；不得因刷新重复发模型请求。
- `GET /api/local-runs/{run_id}`、`events?after=`、`diff?cursor=`：包含候选指纹、任务/工具/命令证据和应用状态，不携带全项目正文。
- `POST /api/local-runs/{run_id}/messages`：`message` 与可选稳定 `message_id`；相同键重放返回原记录，键相同而内容不同 409。请求模型记录消费过的消息 ID；运行中调整范围需新的计划修订。
- `POST /api/local-runs/{run_id}/stop` 与 `/resume`：恢复必须核对未结算请求、残留命令和应用日志。
- `POST /api/local-runs/{run_id}/commands`：`argv/timeout/confirmed=true`；主 Agent 尚在执行时拒绝额外并发命令。
- `POST /api/local-runs/{run_id}/changes`：用户向已暂停候选提交 `operations`，修改后失效原测试和审查资格。
- `POST /api/local-runs/{run_id}/apply`：`confirmed=true/expected_fingerprint/idempotency_key`；指纹必填，只在当前候选验证及应用预检通过时写原目录。

存储域异常通过 FastAPI 的 `detail` 返回 `code/message/details`；Pydantic 参数错误采用标准 422，其他命令/恢复错误当前仍可能为文本 detail。HTTP 404 为记录不存在；422 为路径/参数非法、编码不支持、授权命令非法；409 为基线/候选变化、链接边界、未结算、应用状态冲突；429 为共享容量不足。路径缺失/权限不足使用 `workspace_missing/workspace_inaccessible`，不能吞错成空目录。

## 候选与补丁

任务开始时冻结来源清单；Git 目录必须包含当时的已提交内容、未提交修改、删除与相关未跟踪文件，不能只检出 HEAD。采用字节复制到独立候选，`.git` 不带入；保存源 HEAD 与 dirty 状态作为来源信息，不把它们当作唯一基线。非 Git 同样保存清单。逐文件记录相对路径、SHA-256、大小、权限、编码检测信息；二进制和未知编码原样复制。清单指纹是路径和字节哈希的稳定有序摘要。

复制期间双读源文件元信息与哈希，检测变化即重试有限次或停止，不能混合不同时间的基线。扫描/复制数量和总字节上限是宿主资源预算，单个工具响应与模型上下文上限另算；不能沿用 32 文件/256 KiB 快照上限。

补丁支持 `create/edit/delete/rename`，每项包含旧路径、目标路径、预期旧字节哈希、操作 ID、Agent/task ID。文本局部修改使用唯一精确匹配或有边界的行补丁；多处匹配、哈希不符、编码不确定均拒绝。修改保留原编码、新行和其他文件字节；二进制只允许明确的字节替换或移动，不让模型返回经 JSON 损坏的二进制。新增路径检查大小写碰撞、保留设备名、绝对路径、`..` 与 alternate data stream。

补丁事务先校验全批次，再提交候选；记录前后哈希和 diff 关联。子 Agent 只能修改其声明写集，读取也在允许读集内。候选变化清除 `verified_candidate_sha256`，旧测试和审查仍留档但失去应用资格。

## 模型循环与上下文来源

本地模式整理/复核不能读取全项目：初始输入仅含原需求、语言/清单摘要、可用工具和预算。主 Agent 通过 `list_directory/search/read_file/git_status/git_diff` 逐步观察，随后分派或直接局部编辑。每次模型请求保存 `request_id/role/task_id/prompt_version/source_refs/input_bytes/estimated_tokens/truncated/omitted_refs/budget_before`，来源包含工具调用 ID、路径、行范围和字节哈希；输出记录真实供应商 usage，未知用量单列。

控制器动作是 `tool/dispatch/edit/verify/finish/stop/cancel_pending`；worker 使用相同观察循环但受读写权限限制。首版可限制每 worker 的工具轮数和每轮响应大小，超出返回分页提示，不截断后宣称已完整读取。未读片段不能由宿主暗中加入整理、复核、修复或最终审查。

一期后续 Prompt 记录为 `local-agent@2`，包含主 Agent、受限 worker 与独立只读 reviewer。主 Agent 最多 28 轮、worker 每任务最多 14 轮、reviewer 最多 8 轮；总模型请求最多 60 次、总预算 240000 tokens、单次输出 4096 tokens。请求按相关上下文 UTF-8 字节数加 12288 作保守预算预留，结算后按真实 usage 记账，未知结算暂停。模型上下文最多 80000 UTF-8 字节，过量时只删除完整的最旧 observation，并记录删除数量；单个仍过量的观察不伪装完整。已知 usage 的 JSON/协议错误允许一次格式重试，保留原响应并用 retry_of 关联；第二次仍错即停止。未知 usage 不重试。格式修复不计代码修复。更细的失败模板分类仍为后续计划，不能声称已实现。

## 调度、准入与取消

运行任务 ready 当且仅当：所有依赖已成功、任务未取消、读写范围合法、需要的能力及命令权限满足、运行和模型预算可领取、文件读写锁与工作名额可原子领取。依赖失败保持 `dependency_failed`，主 Agent 可显式替换/合并待办。新任务 ID 不复用。读读可并行，写写及读写交集互斥；未知读集按全候选读锁处理。

一期直接复用 `AutonomousScheduler.reserve_ready` 与 `reserve_serial` 的滚动派发和读写冲突逻辑，规范化安全项目相对路径后再交调度器。未提供耗时样本时按声明优先级、计划顺序排序，不声称使用预测关键路径。每次选择保存实际候选及拒绝理由。每运行最多 2 个 worker、全局与旧动态入口共享 2 个 admission 槽；每次请求并行容量为 3。新入口的 worker 都使用同一官方模型，读写权限各自冻结；首版没有单独开放旧 profile 能力配置的编辑入口。

本地入口应和现有两个动态入口竞争同一实例的 admission，不能再创建一个不受共享限制的运行池。`acquire → 持久化运行/意图 → start` 在同一主事件循环中无 await；持久化失败立即释放。容量不足 429；同工作区活动变更冲突 409；同幂等键重放返回原运行。若路由尚未接共享准入，必须明确列为未完成，不能称全局并发验收通过。

默认多 Agent 协作。只有派发器可恢复故障、已派发任务全部结算、在途模型请求为 0、usage 无未知、候选写入完整时，才允许沿同一计划进入逐项单行模式。任一未知状态进入 `needs_attention` 并保留候选。不能因供应商超时立即再次发送同一个有副作用的请求。

停止先持久化 `cancel_requested`，禁止新领取，取消或等待在途请求与命令，记录每项结算；锁与租约仅在已停止/可确认释放时释放。重启使上一代领取失效，但把已发送未知请求和进程列为未知，不能把“新进程里没有 task 对象”当作已完成。

## 命令与证据

一期实际采用用户显式 `allow_commands` 或单次 `confirmed` 的宿主候选执行：argv 数组、候选 cwd、过滤后不继承模型凭证的环境、1–300 秒超时、64000 字节输出上限，不拼接 shell 字符串。入口只接受 Python、Node、npm，依赖不自动从原目录复制，缺失依赖或失败必须真实报告。这是本地可信工程开发工具，不是恶意项目沙箱。Windows Job 的 kill-on-close 和 Unix 进程组负责所属子进程，输出排空另有 3 秒上限。旧 Docker 运行路径原样保留。隔离复核后来发现旧健康探针沿副本 wsl backend 曾观察到原发行版由 Stopped 变 Running，故不能声称本轮全程未改变其状态；专用 launcher 已显式改 native，不主动停止/重建/注销原发行版或挂载热拷贝，后续另次只读观察显示 Stopped。详见阶段准入文件的 A 阶段例外。

命令回执含 `command_id/task_id/argv/cwd/environment_summary/executor/image_id?/candidate_before/candidate_after/started_at/ended_at/exit_code/timed_out/output_truncated/stdout/stderr/cleanup_state/status`。测试通过条件至少包含正常结束、exit 0、候选稳定、输出/进程结算完整；单次程序运行成功不等于测试通过。测试可能写文件，命令结束必须重新算候选，不能把运行前哈希贴到运行后代码。

## 审查、应用及恢复

应用前冻结实际变更集合，核对每个受影响原文件仍等于任务基线：创建要求目标不存在，编辑/删除要求当前字节哈希相同，重命名同时核对旧和新路径。与变更无关的原文件改动可保留。审查页展示文本 diff、二进制/编码说明、命令证据和未完成项。应用门控使用当前 `fingerprint` 的最新命令回执，其 `status` 必须为 `passed`；历史其他指纹失败保留，不阻断修复后的交付，同指纹后续失败则拒绝。`review.passed` 和 `review.fingerprint` 及 `verified_fingerprint` 均须对应当前候选，且不能有 running/interrupted 命令或未知模型结算。运行状态须为 `needs_review`。

应用日志状态为 `prepared → writing → committed`，失败为 `rollback_pending → rolled_back` 或 `needs_recovery`。先保存全部旧字节和操作计划并 fsync，再使用同目录临时文件+原子替换逐项写入；日志逐项记录完成。多文件应用不是文件系统原子事务，UI 不得误称“原子应用”。写一半失败时逆序回滚，只在原文件仍等于本次已写哈希时回滚，防止覆盖用户并发编辑；否则保留备份并转人工。日志 `committed` 后同幂等键返回原回执，不能重复写。

重启先复核应用日志中每项实际字节：等于旧值表示未写/已回滚，等于新值表示已写，其他值表示外部变更；只能继续确定的恢复，未知不得重写。保存候选、源基线、备份、日志与最终应用结果，便于审计。

## 状态与事件

运行主状态：`queued → preparing → running → reviewing → ready_to_apply → applied`。任一步可转 `failed/blocked/needs_attention/cancelled`；停止中用 `stopping`。`ready_to_apply` 需当前候选的真实命令、维护者验收条件及审查均满足；不能仅凭模型 finish。恢复从最后完成边界创建新决策，旧模型请求不重复。应用为独立子状态，不把 `ready_to_apply` 当作已应用。

新增事件保留旧 `id/run_id/type/message/node_id/data/timestamp` 信封；`data.schema=local-workspace-event@1`，增加 `workspace_id/candidate_sha256/request_id/tool_call_id/operation_id/source_refs` 等按事件适用字段。事件与状态更新使用同 SQLite 事务。示例：

```json
{"type":"tool_result","node_id":"worker:fix-parser","data":{"schema":"local-workspace-event@1","workspace_id":"w1","task_id":"fix-parser","tool_call_id":"t7","tool":"read_file","path":"src/parser.ts","start_line":20,"end_line":80,"source_sha256":"<hash>","truncated":false,"candidate_sha256":"<manifest hash>","status":"succeeded","executed_code":false}}
```

```json
{"type":"schedule_decision","data":{"schema":"local-workspace-event@1","task_id":"regression","ready":false,"reason":"dependency_pending","waiting_on":["fix-parser"],"candidate_sha256":"<hash>"}}
```

`created/plan_revision/dispatch/task_result/tool_started/tool_result/model_request/model_response/verification_started/verification/terminal` 复用原语义；新增 `workspace_baseline/patch_applied/command_started/command_result/apply_prepared/apply_conflict/apply_committed/apply_recovery`。图中的节点和文件关联只从事件前缀构建。旧事件缺新字段时按旧语义展示，不倒填新工具或推断真实路径；缺起点/终态继续显示有限回放说明。

## 持久化与回滚

新增 `local-workspaces.sqlite3`，版本化 workspace/run/event/baseline/operation/command/application 表或等价 JSON 记录，不向旧库批量转换源码。数据库版本写入 `PRAGMA user_version`，DDL 在事务中执行；迁移前在线备份并 quick_check。未知更高版本拒绝写入。回滚代码只禁用新入口，旧入口仍可读取旧库；新库和候选留存，不降级重写。新库仍须测试崩溃及升级，不以“不改旧表”替代迁移验收。

## 规范性走查与独立验收

正常路径走查：中文非 Git 根登记 → 分页树/按行读取 → 冻结带未提交内容的字节基线 → 按需调用主 Agent → 两个不冲突 worker 完成局部补丁 → Python/Node 实际命令 → 对当前 H1 审查 → compare-and-write 应用 → 同键重放返回相同应用回执。该走查仅核对契约，没有执行软件。

最小旧行为反例：创建 40 个各 8 KiB 的源码文件，其中只有 `src/a.py` 有错误。旧 `_sources` 因 32 文件/256 KiB 限制拒绝，分页工具仍无机会运行。新路径必须可列目录、搜索定位、读取有限片段及只改 a.py，模型输入来源不能含其他 39 份正文。另一反例为 H1 测试通过后补丁变为 H2：H1 回执不能使 H2 ready/apply。

调度反例固定为 A 写 `core.py`、B 读 `core.py`、C 写 `ui.ts`、D 依赖 A；并行容量 2。首轮只能 A+C 或 B+C，不能 A+B；D 等 A 成功。A 请求已发送而超时用量未知时，故障降级必须暂停，不能把 A 再派一次。两个旧入口占满最后槽位后，新本地入口应 429；新本地入口持久化失败应释放后允许旧入口领取。

独立 QA 至少覆盖：干净/脏/未跟踪 Git、非 Git/空目录；中文/空格/长路径；缺失/移动/不可访问；符号链接/junction/循环/扫描后替换；路径越界与 Windows 大小写碰撞；二进制、UTF-8 BOM、CRLF、其他编码保留；大于旧限制项目的输入来源；Python 和 Node 各一条真正模型修改、真实测试、diff 与应用链路；读写冲突/依赖失败/派发故障/未知结算；运行中补充、停止、页面关闭/服务重启；原目录并发编辑、部分写失败、回滚冲突、重复应用、恢复；旧 SQLite/历史工单/V1 V2 下载和离线回放。

首版实现提交后，QA 应以同一代码候选、输入 fixture、环境和证据独立复核；文档审核通过不得替代行为通过。真实 DeepSeek 调用失败、中断及重试均计入账目，材料制作仍在工程和独立验收之后。

## 修订记录

- 修订 1：架构岗位按当前调用链初查提出新路径、字节清单、按需上下文、应用恢复与兼容合同。来源为本轮交接和实际源码；尚无行为测试证据。待总负责人统一接口命名与分派，待 QA 签字。
- 修订 2：总负责人同意新 SQLite 与 `/api/local-workspaces`、`/api/local-runs` 前缀；架构岗位获派独占实现 `backend/agentforge/local_workspace.py`，根实现 `local_engine.py/local_execution.py/local_api.py/app.py`，QA 独占新测试。落地方法为同步 `LocalWorkspaceStore`，其中 `register/get_workspace/tree/search/read_file/git_status/create_run/find_run/get_run/list_runs/update_run/event/events/candidate_dir/change/diff/apply/recover`；字段合同见实现及 QA fixture。
- 首轮独立 QA 记录 3 项失败：Git 忽略内容复制、应用成功后事件重复 run_id 导致异常（两个用例）。对应修复为冻结 Git ignored 清单及用 `event(data=receipt)` 发送应用事件。保留证据 `.agentforge/local-refactor-qa/new-first-pytest.txt`、`new-first-junit.xml`。架构岗位修后自测旧 13 项通过，随后因 H1/H2 门控收紧，原两处未带指纹的合成回执按合同被拒，交由 QA 补充 fixture 字段后独立复验。
- QA 与根反馈要求保留失败后修复交付：将“所有历史命令都 passed”修正为“当前指纹最新有效命令 passed”，并对审查回执同样核指纹。新增 `baseline_ready`：候选初始化完成才为 true，启动恢复将半复制 `preparing` 任务标记失败，不当完整基线继续。
- 独立代码复核已向根返回共享准入、同工作区冲突、命令前后指纹、子进程输出排空、路径斜杠规范化、并行预算预留与独立审查边界。复核是代码检查，实际行为仍待 QA 同反例验收；没有对根拥有的文件直接改写。
- 修订 3（一期冻结）：根完成共享 admission、同工作区创建/恢复互斥、命令前后指纹资格、Windows Job 和输出排空上限、规范路径作用域、worker 上下文去重、预算预留、独立只读模型审查、reviewer 工具归属、必填应用指纹和消息幂等键。架构岗位逐项从源码复核其存在；最终运行结论由独立 QA 给出。
- 架构岗位在副本内真实文件系统复测 `tests/test_local_workspace_store.py`：18 passed / 18.92s，证据 `.agentforge/local-refactor-architecture/store-junit.xml`，包括脏/未跟踪 Git、超过旧上限、路径越界/junction、二进制/旧编码、源目录冲突、新增删除重命名、失败后重试、两个硬退出恢复场景和长路径。此为存储行为测试，没有模型调用，不能代替官方工程实跑。
- 原项目独立只读复核：`git --no-optional-locks -c core.fsmonitor=false -C D:\未来杯 diff --quiet --no-ext-diff --no-textconv HEAD --` 返回 0，原 HEAD 仍为 `cd78fc2b6206eb091ddb0f33e3db59ac1b3772ae`。原与副本正式 ZIP 均为 `92671c650602aca1fca74b81101d6bd56e5571c04bb2fed1103f0a0bf894a426`。根的 612 项比较记录为空 missing/different，但未保存开工前逐项字节 SHA；该记录允许 CRLF 归一化，故不能称为原目录所有字节的独立初始指纹证明，也不覆盖未跟踪文件或运行服务状态。
- 修订 4：依据真实协议错误补充一次已结算格式重试，并保留历史失败；依据独立复核把 Git 状态改 metadata-only，提供单个 literal 路径的字符/UTF-8 双限分页及 diff 指纹；最近打开由显式用户打开动作复用登记更新，重复登记不重置规则。架构自测中文 diff 80199 字符，15 页拼回与原 Git 输出完全一致、其他 dirty 正文不出现。QA 独立复验另留回执；不能把自测当独立签字。
- 第五工单 `.agentforge/local-refactor-architecture/empty-project/preregister.json` 已在模型调用前冻结：0 文件初始目录、标准库番茄钟状态机/CLI、13 项外置维护者断言；参考正控制 13 项及项目 6 项通过后恢复空基线。控制是零模型调用，官方创建及交互闭环待独立 QA。
- 全量平台 pytest 已记录 1078 passed、291 subtests passed；后续修订的 focused 回执与源码哈希应随阶段准入文档核对。隔离例外已更正：旧 wsl backend 的健康探针曾唤起原发行版，不能扩写 tracked/ZIP 未改结论为所有环境状态未变。
