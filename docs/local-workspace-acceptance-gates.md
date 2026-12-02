# 本地工作区重构：独立证据与阶段准入

**最新准入（修订 5，2026-12-02）：工程独立验收已通过，允许制作新版材料与评审候选。最终 ZIP 解压、部署、材料和视频独立验收仍须完成。** 下方修订 4 及其快照保留为历史记录；当前事实以文末修订 5 和机器签字为准。

修订 4；用量基准仍为 2026-12-01 19:45:47（Asia/Shanghai）只读快照，随后按证据追加工程进展。负责人：架构/证据复核岗位。结论：**工程继续验收；最终仍等待第五工单私有验收/应用后复验及最终全量回归，暂不放行新版正式材料、赛事 ZIP 候选或完整交付声明。**工程分阶段 Git 提交不受该材料门控阻止。

本文只核对证据和准入，不改业务实现。运行仍在推进，以下数字是指定快照的累计已观察值，不是最终账单或最终状态；后续应追加修订，保留本次快照。

## 隔离状态更正（A 阶段例外，必须随交付披露）

开工只读清单显示原 `AgentForge` WSL 发行版为 Stopped，随后实际清单显示为 Running。旧 `Runtime.health` 及启动探针会执行 `wsl --distribution AgentForge docker ...`；副本沿用 `.env` 中的 wsl backend，健康检查因此可能启动原发行版。不能再声称“全程未改变原 WSL 状态”或把源码/ZIP 未变扩展成整个运行环境未变。

总负责人已说明该例外并把副本专用 launcher 显式设为 `AGENTFORGE_DOCKER_BACKEND=native`，只重启自己建立的 8011 服务，后续不再通过健康检查访问原 WSL。没有停止、重建或注销原发行版，没有注册/挂载热拷贝磁盘，也不为恢复账面状态而主动停止它。根最初观察到 Running，本岗位后续独立只读 `wsl --list --verbose` 已显示 Stopped；可能为探针结束后自动退出，两个时点均留实情，不能据最终 Stopped 反推期间未被唤起。后续验收应核对副本启动配置明确为 native。原项目 tracked 内容、HEAD 和正式 ZIP 的只读核查结论仍成立，边界不扩大。

## 证据来源与计数方法

直接以 SQLite 只读连接读取 `.agentforge/local-refactor-dev/local-workspaces/local-workspaces.sqlite3`，在一个读事务中冻结全部 local_runs，再与 `.agentforge/local-refactor-live/batch-20261201-{a,b}/manifest.json`、各例 `latest.json`、私有验收及应用回执核对。未调用模型、未写运行库。审计结果保存在 `.agentforge/local-refactor-architecture/live-evidence-audit-20261201.json`。

- 每个唯一 run ID 只计一次；`before-host-repair-resume.json`、`before-resume-1.json` 和同工单后续导出不能再累加。
- “请求记录”包括准备发送但最终未发送的记录；“供应商调用已观察”只计 `provider_send_observed=true`，不能把排队和未发送算成实际付费调用。
- 用量仅累加真实响应 `usage.total_tokens`；缺 usage、在途、已发送后未知单列，不以预留 token 当真实用量。
- 模型协议错误、宿主异常、动作拒绝、停止、项目测试失败分别计类。格式修复不计代码修复，宿主 bug 修复不计自然模型自修复。
- 真实模型配置为 DeepSeek 官方 `https://api.deepseek.com`、`deepseek-flash`。替身响应平台测试和维护者正负控制均为零官方调用，与本节分开。

快照共 **102 条请求记录**：**100 条有实际 usage、1 条发送前取消、1 条在途**；已知 `total_tokens=233782`。101 条结算状态已知的记录包含那 1 条未发送记录；在途 1 条不能因 `unknown_settlement=false` 就视为已完成。当前没有已终止后仍不明的结算，但最终总消耗仍未确定。

## 所有官方批次与失败历史

### 批次 a：未交付的协议发现批次

冻结清单位于 `.agentforge/local-refactor-live/batch-20261201-a/manifest.json` 与 `source-manifest.json`。四项项目已准备，只有以下两项实际发起；另两项 prepared 不是实际运行。

- Python 症状修复：`daf80e24194c455e936af6be6f544730`。13 条已发送且 usage 已知，35648 tokens；12 accepted、1 protocol_failed；最终 stopped。7 次动作拒绝以及 JSON action/arguments 协议错误保留。未运行项目测试、未审查通过、未应用。
- Node 新功能：`ebe73206892d40d9927facc0a976d3b8`。13 条请求记录，其中 12 条实际发送、1 条停止后发送前取消；实际已知 33709 tokens。12 accepted、1 not_sent；保存的最终状态 failed，原因是旧代码把 `Model request cancelled before sending` 标为 error。6 次动作拒绝保留。未运行项目测试、未审查通过、未应用。

该批已观察到模型把 create 当顶层动作，宿主协议拒绝后多次重复。批次结果为零项交付通过；不能只展示其中已经生成的文件或把停止后的已知结算写成成功。

### 批次 b：保留失败、修宿主后同工单恢复

冻结项目、需求及私有套件仍来自 v3，见 `.agentforge/local-refactor-qa/real-fixtures-v3/*/preregister.json`。两个早期工单都曾因宿主把 delegate 的 list 回执当 dict 调用 `.get` 而失败；错误事件和恢复前导出留存。只在已派请求与用量均结算后显式恢复原 run，保留成功任务和候选；新增 `execution_segment` 记录后续实现与 Prompt。

- Python 症状修复：`67496cebe69c4e94ba0754d5121b4561`。20 条实际调用全部 accepted、usage 已知，38751 tokens；包含主 Agent 10 次、三个实际 worker 身份合计 9 次、独立只读 reviewer 1 次。候选真实 pytest **19 passed**；v3 私有维护者断言和原 unittest 2 项均通过；独立 QA 核对基线、私有套件未进入上下文、候选源码与无残留所属进程。随后已应用，应用指纹 `8c37fab907597f2e9ae77a0dec7638894961c8dc84d4297d87cac4597fb1b74d`。本岗位只读复核实际源目录中两个改动文件字节与已应用候选一致。证据为该例 `independent-acceptance.json`、`apply.json` 和 `latest.json`。
- Node 新功能：`759ffc6a15b346cebdd842e7c59b1710`。25 条实际调用，53365 tokens；24 accepted、1 protocol_failed。先保留宿主 list 错误，随后曾在 22 条累计请求时因 JSON 后附 `<review_end>` 失败；这次已结算格式失败不消失。有限格式恢复修订后同工单继续，当前 needs_review，项目 `node --test` **6 passed**，独立只读模型审查通过。快照时私有维护者签字与应用尚未存在，不能标完整通过。
- Python 跨文件：`6fa2703b3dac45eca6a6a0b0cdfb50b8`。23 条实际调用全部 accepted，54527 tokens；主 Agent 9、三个 worker 合计 13、reviewer 1。当前 needs_review。快照时尚未找到独立私有验收和应用回执，不能以模型审查代替。
- Node 超旧限制：`147ae264889b4e94b9f1c46875a92b77`。冻结基线 **47 文件、305559 字节**。8 条记录中 7 accepted、1 sending；已知 17782 tokens；当前 running。尚未完成项目测试、私有验收与应用；不能将已准备的大目录或正在检索算成大项目闭环成功。

截至快照，b 批四项中只有 Python 症状工程具备“实际调用—多 Agent—项目测试—独立维护者验收—应用”全链证据；其余三项继续验收。这里不报告单 Agent/多 Agent 的速度或用量优劣。

本快照的项目命令回执均为通过，尚未观察到“自然候选测试失败→模型代码修复→复验通过”的样本。协议拒绝、宿主异常修复、格式恢复、维护者预设负控制分别记录，不能用它们替代自然代码自修复效果。

## 工程测试和夹具复核

独立 QA 证据根为 `.agentforge/local-refactor-qa`：

- `final-local-junit.xml` 对应保存的输入哈希清单，为 **58 passed / 0 failures / 0 errors**；`drive-first-junit.xml` 为随后新增完整主控链的 **1 passed**。不能将两个不同源码时点的结果合成“某一个最终候选已全量通过”。
- 新增有限格式恢复的三个判据分别验证：已知 usage 的坏 JSON 只重试一次并保留两个回执、第二次坏响应不发第三次、未知 usage 不格式重试且不能 resume；相邻按需上下文、stop、cancel 用例另作 focused 复测，见 `format-retry-first-junit.xml`。
- 原失败日志必须保留：`new-first-*` 的 Git ignore 与应用重复 run_id；`engine-admission-first-*` 的首步前取消和恢复写库漏槽；`cancel-sent-first-*` 的已发送协程取消未标未知；`new-second-*` 的测试 Mock 参数不兼容。后者是测试夹具修订，不能把其余真实产品失败归到夹具问题。
- `.agentforge/local-refactor-architecture/store-junit.xml` 是本岗位的 18 项真实文件系统自测；独立 QA 的后续空目录创建、干净 Git 与完整引擎/命令/API 验收另有各自日志。自测和独立验收不能相互替换。

本岗位已只读复核 `tests/test_local_workspace_{store,engine,api,commands,live_fixtures}.py`。线程 Barrier 确实要求独立 worker 同时到达，读写冲突和依赖用实际调度检查；已发送取消通过传输边界 `begin_send` 与线程 Event 固定时点；硬退出使用 `os._exit(81)`，覆盖 replace 之后、日志推进之前；Windows 子孙进程检查只针对本夹具实际创建并记录的三级 PID。

发现并已由 QA 修正的两项夹具问题：未读正文最初在冻结候选之后才写进源目录，未真正进入被测候选；等待“请求已进入”的 `entered.wait()` 没有线程自身超时，失败时可能永等。现已改为冻结前 `extra_files` 并断言候选确有完整大正文、`entered.wait(3)` 加外层有限等待。批准这些夹具用于其声明的工程判据；该签字不是官方模型最终质量签字。

v3 四工程的维护者负控制真实失败、参考改动和原回归真实通过，并恢复基线字节；它们是零模型调用的判据区分能力验证。需求与核心断言一致。温度参考实现在绝对零度边界使用 `1e-10` 浮点容差，私有断言没有穷尽该精度边界，应在该工程最终结论里注明，不能承诺精确任意实数运算。

随后原全量 pytest 已完成：`.agentforge/local-refactor-dev/full-pytest.txt` 为 **1078 passed、291 subtests passed / 778.62s**。一期工程已在独立分支显式提交 `7cab4fe`，旧未跟踪材料与运行数据未纳入。此后因真实缺口增加 Git 单路径分页与显式最近打开修订，需保存相应新反例的 focused 结果；不能将修前全量结果无条件贴到修后版本。

后续工程修订提交 `09e1378` 已由根加载，专用 launcher 的源码已核对为显式 native，使用本地 8011 服务；第五工单才进入浏览器交互验收。根另启动最终全量回归，结果位置为 `.agentforge/local-refactor-final/{pytest.txt,junit.xml}`，不能用上述旧全量日志代替这份新结果。

新增夹具已作第二次独立代码复核：`test_local_workspace_git.py` 使用真实大脏 Git、含暂存/未暂存的单文件 diff 与逐页重组全等判据；首轮错误假设第一页一定有新增 marker，已改为最终全串验证并保留原日志，未降低字节/游标/hash/全文一致判据。`test_local_workspace_isolation.py` 捕获整个 lifespan/health 的 native 命令边界，两个替身可用性场景均不解析或执行 WSL；它证明后续配置边界，不证明此前原发行版从未唤起。前端三项真实回执 shape 单测防止 exit 0 盖过 timed_out/failed/interrupted/候选变化，并非浏览器交互实录。独立 focused 日志 `git-context-second.txt` 为 17 passed；后续 64 项复测、最终 79 项与源码哈希清单各按其独立回执核对，不混成一份无版本结论。

## B–H 阶段准入与剩余缺口

### B：登记、浏览、路径

已具备真实目录登记、树、搜索、分页、最近记录、排除规则、Git/非 Git、中文空格路径和缺失目录行为；真实 FS 测试覆盖长路径、junction/循环和越界。复核发现最近列表选择原来只 GET，未推进 last_opened_at；根正在修订为显式打开时复用登记接口。已确认重复登记只更新时间，不清空用户排除规则。实现岗位已有 1440px/390px 浏览器自测记录。**待补**：最近打开修订的独立反例、独立浏览器岗位对本期最终候选签字，包括真实入口、键盘、错误反馈和规则操作；模拟窄视口不等于物理手机性能。

### C：按需模型工具

新入口不调用旧正文快照适配器；按需片段和来源实际进入官方请求，未读候选正文 guard 已修正。固定上下文、工具响应、预算预留与未知状态有工程反例。额外复核发现原 git_status 一次带回全局 dirty diff，可能撑破按需上下文；现已改 metadata-only，新增 `git_diff(workspace_id,path,cursor,limit)` 只查一个 literal 路径、每页最多 16000 UTF-8 字节，返回实际字符 next_cursor 和全 diff 指纹防止跨页混入其他版本。它来自原 Git，覆盖 HEAD 到工作树的已暂存/未暂存变更；未跟踪文件应使用按行读取。**待补**：该修订独立 Git 大脏目录分页反例、Node 大目录最终请求来源复核，确认未把全部 47 文件正文暗入整理/审查，并保留截断来源；最终材料应明确是一次观察/上下文预算，不说成模型官方统一上限。

### D：候选及局部修改

干净/脏 Git、未跟踪、非 Git、空目录、字节/编码/二进制、局部补丁和增删重命名已有真实 FS 覆盖；Git ignored 未跟踪内容和依赖默认不复制，规则/清单可查。新增第五工单预注册 `.agentforge/local-refactor-architecture/empty-project/preregister.json`：从严格空目录创建标准库番茄钟状态机、CLI 和不少于 6 个真实 unittest 方法。13 项私有维护者断言位于 project 外；空基线真实失败，参考实现私有 13 项和项目 6 项均通过，随后恢复为空。模型调用数为 0，不能把这些参考控制当成新软件生成成功。**待补**：该第五工单的真实模型、独立维护者验收、应用及浏览器闭环证据。

第五工单交互以根的 `interaction-preregister.json` 为准：首条真实 dispatch 后补充“再补充 README.md：说明 Python 标准库运行命令、tick 驱动方式、暂停/恢复示例，以及实际运行测试的命令。不要引入第三方依赖。”，然后 stop；待在途用量已知结算，离开并返回同一工单后显式恢复。此前岗位建议文本不作为实验条件。QA 在 13 项基础私有套件之外另验 README 是否满足这条实际用户补充。

### E：协作与调度

已见 b 批真实主 Agent 分工、scope、worker 回执和独立 reviewer；工程反例覆盖读写锁、依赖、共享准入、并行派发故障、已知后单行恢复、未知暂停。**待补**：独立 UI 用实际运行逐节点核对谁读/改/等待、文件和测试关联，不能只展示最终静态图。新入口没有宣称开放旧 profile 的完整能力配置。

### F：命令、审查、应用

Python 症状工程已有真实测试、维护者私有验收、diff、确认应用及应用字节核对。平台还实际覆盖 Python/Node/npm、缺依赖、超时、输出上限、凭据过滤、子孙进程收尾、候选命令改源码使回执失效、部分写失败/硬退出和冲突保护。**待补**：其余三个官方工程完成独立验收、确认应用和应用后复验；特别是 Node 功能和 Node 大项目，不能以 6 项生成测试通过代替维护者断言。宿主执行是用户显式许可的可信本机工程模式，不是 Docker 或恶意代码沙箱。

### G：补充、停止、恢复

中途消息、独立审查时补充、已知 stop、未知 cancel、服务恢复及名额释放已有工程证据；b 批也有保留失败后同 run 显式恢复的真实例子。**待补**：独立浏览器观察关闭/重新打开页面后同一工单恢复显示，以及一次用户补充/停止的真实交互链。真实命令未知/中断不能自动重跑。

### H：兼容与独立验收

QA 使用真实历史数据库的独立副本，核对 18 条旧工单、3 条动态工单、3 个项目的 6 个 V1/V2 ZIP；登记新本地项目前后旧导出哈希保持一致，历史源 DB bytes 未改。旧候选目录缺失时显示不可用，不当作真实候选执行；旧全量平台测试已通过。**待补**：独立浏览器回放验收、全部四项原预注册及新增空目录官方工程最终结果。当前只有 Node 工程冻结基线超过旧 32 文件/256 KiB；Python 大目录机制有真实 FS 测试，不能宣称已完成 Python 大工程官方闭环。

## 来源冲突与恢复的实际边界

应用逐文件核对原基线；源内容改变时拒绝并保留候选，不自动 rebase、覆盖用户编辑或重定向搬走的目录。应用一半失败时尝试还原已写文件；若已写文件又被用户改变，保留该用户字节并标 `needs_recovery`，不会猜测改回。启动恢复按日志重新核对旧/新/其他字节。

当前没有逐冲突自动合并界面或公开重定向旧候选到新目录的接口。用户应对照冲突路径、候选/基线目录和应用日志，手动决定保留哪一方；存在第三方字节时保持未决，或在当前真实目录新建需求以重新冻结基线。目录搬移后可登记新目录作为新工作区，旧工单不会默默绑定过去。必须把这种安全拒绝与人工处理边界写进安装/使用说明，不能宣传为自动冲突解决。

## 材料与最终交付的放行条件

以下条件全部有对应候选与证据之后才允许制作新版正式材料/ZIP 候选：

1. 四项 v3 及新增空目录官方工程均有完整请求/失败/重试记录、当前候选真实项目测试、独立维护者套件结论、实际审查/应用及应用后核对；未知结算或在途请求全部明确结算。
2. 关键行为缺口由独立 QA/UI 在同一最终实现上验收，旧回归完成，必要修订的原反例和邻接路径复验通过。未经验证的支持范围仍列限制。
3. 模型使用、项目基线、私有断言、代码候选与实现段能够对齐；多次快照不重复计费统计。批次宿主实现曾变化，不能把混合版本作为单一版本性能/成功率样本。早期 `source-manifest.json` 是哈希清单；精确复现旧宿主版本还需要可取得的源文件、提交或差异，不能单凭 SHA 反推代码。
4. 原项目只读保护、历史资料和旧正式包保持。当前独立证据为 `.agentforge/local-refactor-architecture/original-readonly-check.json`：原 tracked diff 为 0、HEAD 不变，原/副本正式 ZIP 精确 SHA 相同；612 项记录允许 CRLF 归一化且未保存开工前逐字节清单，边界如实说明。
5. 新材料仅引用最终已验收的新版本；个人稿件仍放个人彩排目录。新 ZIP 解压后的全部链接、证据、部署/实跑入口和视频实际播放由独立评委视角复核后，才完成交付。外部提交仍需用户明确指示。

本岗位目前只批准继续工程与独立验收，不批准把重构完整交付或新材料阶段标为完成。

## 修订 4：本岗位阶段交接与最终待签字项

以下为用量快照之后追加的事实，不回写、遮盖前述 a/b 批次失败，也不更新尚未结算的最终费用统计：

- 最终独立 local 测试为 **79 passed / 100.60s**，直接证据 `.agentforge/local-refactor-qa/final-local-v3-pytest.txt`、`final-local-v3-junit.xml` 和运行前输入哈希 `final-local-v3-input-hashes.json`；独立前端测试为 **127 passed**，详 `frontend-final-v2.txt`。本岗位完成新增 Git/native/回执语义夹具的代码复核。
- b 批四项主要工程现在全部完成确认应用和独立应用后私有验收。逐例 `post-apply-independent-acceptance.json` 均为 `passed=true/application_status=POST_APPLY_VERIFIED`，核对实际源字节、维护者脚本、原回归和无所属残留进程；同一工单历史失败保留。累计请求分别 Python 症状 20、Node 功能 25（含 1 protocol_failed）、Python 跨文件 23、Node 大工程 28，全部实际 usage 已知。
- Node 大工程独立证据明确：47 文件/305559 字节，最大记录上下文 18706 字节；42 份无关 padding 正文未进入模型上下文，42 份 padding 文件哈希未变。它证明这个工程的按需读与局部修改，不证明任意语言或任意规模。
- Python 跨文件的应用后验收明确保留精度限制：普通绝对零度非法输入通过，但实际实现对最多 `1e-9 K` 的负浮点舍入允许钳制为零；极端精度语义未由本套件建立。此限制必须跟随材料事实，不能省略。
- 第五空目录工单 ID 为 `6946954a25e84d669f13c89abfa1caf2`。根据 UX/根实际记录，已在首真实 dispatch 后发送冻结 README 补充，再 stop；停止时 9 条请求记录全部结算已知，其中 8 accepted、1 not_sent，保留 timer/cli 候选。离开后从最近项目返回，同 run ID、候选 fingerprint、消息和事件保留；随后已显式恢复同工单。该交互不是替身演示。当前恢复仍在进行，不能把停止时 9 条记录当作最终工单用量。
- 新最终全量回归位置为 `.agentforge/local-refactor-final/pytest.txt`、`junit.xml`，本岗位最后只读观察已到 46%，尚无最终通过统计。旧 1078+291 仍按旧候选保留，不冒作这份最终结果。

架构源码静态复核、存储/分页实现、维护者空目录正负控制和夹具签字在本阶段已完成。后续由根、独立 QA 和独立 UX 依本清单共同核对：第五工单最终私有 13 项及新增 README、实际测试、确认应用和应用后字节/回归；最终全量回归统计与候选；最终全部请求/已知用量/未发送/失败/未知结算账目。此前不批准开始新版正式材料。

## 修订 5：工程最终签字与发布候选阶段

独立 QA 已签署 `.agentforge/local-refactor-qa/engineering-acceptance-20261202.json`，`passed=true/materials_may_begin=true`。五个真实 DeepSeek 官方工单均已完成候选真实测试、独立维护者验收、确认应用和应用后私有复验。第五工单的项目 unittest 为 9 项，维护者套件 13 项，README 补充和实际示例也已复核；保留两次预算受阻、格式/完成分类失败、首次应用后冻结 5 秒子测试超时与原阈值复试。用户明确调整到 480000 tokens 后完成，不能写成默认预算或首轮成功。

七个唯一 run 的最终账目为 165 条请求记录、163 条实际供应商发送且 usage 已知，累计已知 600328 tokens；另 2 条未发送，3 条协议失败，未知结算及在途均为 0。早期两项失败仍在，不计算多 Agent 速度、费用优势或通用成功率。

测试按源码时点分别保留：预算/完成分类修订前全平台 1113 passed 与 291 子测试；随后邻接协议/预算 67 passed、编码修订前 local 117 passed、UTF-16 字节序原反例及存储/API 邻接 28 passed。前端 127 passed 且类型检查/构建通过。UTF-16 LE/BE BOM、CRLF 和二进制保留有实际字节断言；没有为最后编码补丁新增模型试验。不将重叠结果相加成单版本全量数字。

独立 UX 已完成真实工单离开/返回、同工单补充/停止/恢复、五项应用状态及预算输入无效时不发请求的复核。窄视口只代表浏览器检查。大工程和温度精度边界仍按上文记录，可信本机命令权限及人工冲突处理边界不变。

发布门控为 `.agentforge/local-refactor-release/engineering-gate.json`，最终源码提交以候选包 `package-manifest.json` 为准。正式包内的工程签字位于 `04_验证与证据/independent/engineering-acceptance-20261202.json`，逐工程应用后签字位于相邻工程目录。新材料与 ZIP 只在副本中新建，个人稿件放个人彩排目录，旧 ZIP、学生资质和失败证据保留。该工程签字不代替最终解压部署、全部材料/链接和视频实播的独立交付验收，外部赛事提交未获授权。
