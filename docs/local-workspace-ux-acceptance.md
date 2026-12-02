# 本地工作区独立交互与视觉验收

日期：2026-12-01，Asia/Shanghai。验收岗位独立于前端实现，仅写本报告和浏览器证据，不修改业务源码。

## 环境与样本

- 服务：`http://127.0.0.1:8011`，源码和运行数据均为 `D:\未来杯\重构工作区\AgentForge` 副本。原项目、WSL 与其他浏览器会话未操作。
- 浏览器：Playwright CLI 0.1.25，独立会话 `local-workspace-ux`；1440×900、390×844。不是实机手机性能验收。
- 已阅读 `DESIGN.md`、`PRODUCT.md`、决赛流程与计划、本轮交接、`docs/local-workspace-architecture.md` 修订 3 及独立 QA 矩阵。旧文档中的受控快照与 Docker 范围按本轮新入口合同区分。
- 无模型目录样本：`.agentforge/local-refactor-ux/中文 空格 工程`，39 个文件、316,229 字节（约309 KiB），包含 72,059 字节长行文本、256 字节二进制、36 个 Python 文本和默认排除的 node_modules。工作区 ID `e4f706e9a95c4c0ea9ab86b9c2410d3d`。登记及浏览不触发模型。
- 真实新运行：Node `759ffc6a15b346cebdd842e7c59b1710`，工作区 `3d1000683bcd47e78f1d61b8407d920e`，官方模型批次 b。仅通过 UI/GET 只读查看，未补需求、停止、恢复、执行命令或应用，未改变试验条件。
- 首次加载旧静态 JS `index-CqBOusU_.js`；长行首字符缺失属于前端岗位已修的旧候选。保留原快照并刷新，同入口新候选 `index-DOaNlFE_.js` 已正确从 start_column=0 读取。实际图与失败状态检查固定 `index-CVYKztTz.js`。

## 评委首次进入与文件浏览

已验证：从工作台首页点击“本地工作区”，清楚提供本机绝对路径入口；中文及空格目录成功登记，最近关联与根路径可查；默认依赖目录不出现在文件列表。无需求时“开始开发”禁用，命令权限默认未勾选，说明本机权限与候选目录，顶部不将 Docker 状态当作本机许可。

桌面 1440px 文档宽 1440、main client/scroll 宽均 1173；390px 文档宽 390、main client/scroll 宽均 375，没有整个页面横向溢出。代码长行在代码区域内横滚。窄屏需求区在文件浏览前，不被长目录推到最末。

二进制文件显示“仅保留元数据，不显示为文本”与 SHA-256，未把二进制当作空文本成功读取。证据 `output/playwright/local-workspace-ux/desktop-binary.png`。

## 长行与分段读取

新候选从第 1 行/第 0 列开始。实际通过“后续片段”读取 5 段，累计 24,027 字符，与已冻结样本全文逐字拼接一致；请求依次为 `(1,0)`、`(2,5330)`、`(2,10663)`、`(2,15996)`、`(2,21329)`。最后显示 END_MARKER，后续片段禁用。“上一段”回到实际历史列游标 `(2,15996)`。

证据：`long-line-current-first.txt`、`mobile-longline-end.png`、`mobile-longline-back.png`，均在 `output/playwright/local-workspace-ux/`。首次自动脚本使用旧 CLI run-code 语法报 SyntaxError，未执行翻页；原截图已命名 `*-longline-first.png`，随后按 CLI 当前函数参数格式重跑，不能将准备错误计为产品失败。

## 学生继续开发与实际协作图

真实 Node 样本显示两个任务 `impl-search`、`tests-search`，一条依赖连线。短标题使用实际 task ID，完整指令可展开，Agent 身份可由实际事件追溯。节点状态为文字“已完成”，颜色不是唯一状态信息。

图从“查看协作图”按需打开；依次 Tab 到滚动区、再 Tab 到 SVG 节点，Enter 可打开该任务实际事件。`impl-search` 详情包含派发、模型请求/结算、按需 read、局部编辑及回执，原始工具/文件/输出按需展开。图内宽 490px，在390px视口的338px图容器内横滚，不扩张整个页面。位置不被解释成实际并发。

工单执行失败与子任务已完成、实际命令通过分开显示，候选应用按钮保持禁用，不伪装整体成功。当前样本尚未取得通过审查状态，应用确认弹框不能靠强制改状态来验收。

## 工单 UX-LW-001：协议失败摘要缺少可理解原因

- 严重度：P2；状态：已交总负责人返工。
- 任务目标：维护者区分代码测试失败、模型协议失败和候选交付状态。
- 入口/样本：真实 Node run `759ffc6a15b346cebdd842e7c59b1710`，1440×900 与390×844，JS `index-CVYKztTz.js`。
- 操作：从本地工作区选择该工单，读取失败摘要及下方命令/任务回执。
- 观察：摘要只显示 `Extra data: line 3 column 1 (char 34)`；下方两子任务完成、真实项目6项测试通过，但不解释这是模型响应 JSON 格式失败，用户无法判断下一步。
- 证据：`output/playwright/local-workspace-ux/mobile-failure-raw-parser.png`，该时刻工单未应用。
- 预期：概述模型响应格式无效、已保留原响应/用量、候选未应用；底层解析细节保留在详情。继续操作仍须核对结算，不更改失败判定。
- 客观复验：同工单同入口摘要能区分协议失败与测试失败，命令通过和未应用状态继续如实显示；390px长文案不遮挡继续/导出/差异入口。

## 工单 UX-LW-002：关闭任务详情后键盘焦点丢失

- 严重度：P2；状态：已交前端岗位返工。
- 任务目标：键盘用户查看长事件详情后回到对应图节点。
- 入口/样本：同真实 Node 工单，1440×900，JS `index-CVYKztTz.js`。
- 操作：查看协作图 → Tab 到滚动区 → Tab 到 impl-search 节点 → Enter → 聚焦“关闭任务详情” → Enter。
- 观察：详情被移除后 `document.activeElement.tagName === 'BODY'`，原节点未取得焦点，下一次 Tab 从页首继续，丢失当前任务上下文。
- 证据：`desktop-real-graph-detail.png`、`desktop-graph-close-focus.png` 以及 CLI 实际回执 `detailCount=0, active=BODY`。
- 预期：关闭详情后回到原任务 SVG 节点，或确切的原打开入口；不改变实际任务与事件。
- 客观复验：同工单同视口按原步骤关闭，activeElement 为对应 task 节点、aria-pressed=false；补390px和收起整个协作图的相邻入口检查。

## UX-LW-002 修订 2 复验：通过

实现候选为 `index-B7QIwCii.js`。保留旧候选失败截图；首先发现 hash 导航不会重新装载新静态文件，明确执行 reload 后再复验。后台页固定80ms等待曾返回 BODY，因此将浏览器 bringToFront，确认 `document.visibilityState=visible` 后重复同一键盘步骤，47ms 内回到 SVG `data-task-id=impl-search`、`aria-pressed=false`。这是复验环境修正，不能把旧脚本候选错配当成返修失败。

390×844 相邻场景中关闭详情同样回到 impl-search 节点；收起整个协作图后焦点保留在原按钮，按钮文案改为“查看协作图”。证据 `desktop-graph-focus-return-verified.png`。本项独立签字只覆盖以上候选及入口。

## 真实候选审查弹框：通过已执行场景

Node 真实工单进入 needs_review 后，实际6项项目命令与独立模型审查可读；应用按钮可达。打开弹框固定指纹 `487868d319eca7aa693520da218a3c2606da572c83c18edef15bf4eaacb0660d` 及本次差异，轮询后仍相同。点击确认差异可在弹框内查看，Ctrl+K 未打开其他对话框。Escape 和“返回审查”均关闭弹框并将焦点返回原应用按钮。验收岗位没有点击“确认应用”，已通知总负责人可在 QA 独立通过后实际写回。

390×844 弹框边界为 x=16、y约91、宽约358、高约662，两个按钮均44px高且处于视口内，文档宽390；差异只在代码区域内滚动。证据 `desktop-apply-confirmation.png`、`mobile-apply-confirmation.png`。轮询本身没有候选变化，故这不证明候选变更后的拒绝行为，后者仍由 QA 反例核对。

## 搜索、规则、空态、目录缺失与404：通过

- 目录样本内容搜索 `test-source` 实得36条，首项路径/第1行/片段对应源文件；改文件名范围搜索 `file_35` 得1条；无匹配词明确空态。证据 `desktop-search-empty.png`。
- 仅对本岗位无模型样本修改规则，增加 `file_*.py` 后目录39项变3项；恢复原规则回到39项。原文件不改。
- 独立空目录 `missing project`（workspace `848cda8d844947fcb65fb5b7538a5714`）登记后显示无文件。只在本岗位样本范围核对绝对路径后移动该空目录，刷新显示“关联目录不存在或已经移动”，保留原名称/路径并提供重新读取；还原目录后点击重新读取，错误消失、空态恢复。证据 `mobile-missing-directory.png`。
- 对该样本打开不存在的 `ux-missing-run-001` 深链，实际 GET404 后显示“本地运行不存在”及重新读取；等待超过一个轮询周期后该资源仍仅1次请求，无持续 loading。证据 `mobile-404.png`。
- 1440×600小高度桌面，滚动到需求框后需求框和开始按钮均在视口内，按钮 y约466–505，没有被固定栏遮挡，文档宽1440。证据 `desktop-600-height.png`。

## 工单 UX-LW-003：最近打开时间与顺序未更新，修订2通过

- 严重度：P2；初次候选 `index-B7QIwCii.js`。
- 目标/操作：从最近列表实际打开既有中文工程，再读取其公开工作区记录。
- 原观察：实际19:51打开后，last_opened_at 仍为首次登记时的 UTC `2026-12-01T11:36:19.764982+00:00`，打开前后相同，最近打开无法反映实际顺序。
- 预期：用户显式打开更新最近时间/排序，后台tree/file与轮询不更新。
- 返修候选：`index-lptQ9rJ5.js`，从真实reload确认，不仅hash导航。
- 同条件复验：依次从列表打开空目录和中文工程，实际时间为 UTC `11:52:03.476590` 和 `11:52:05.447658`，返回最近列表后中文工程在前、空目录在后。随后实际点击 binary.bin 及文件树刷新，中文工程时间仍为 `11:52:05.447658`。
- 结论：原反例和背景读取相邻场景均通过；仅涉及本岗位无模型样本，不改变官方任务条件。

## 实际应用状态展示：通过只读场景

总负责人完成独立验收后的真实 Python run `67496cebe69c4e94ba0754d5121b4561` 显示“已应用”和实际写回通知，应用按钮移除。展开应用记录可查 `committed`、application_id、幂等键、候选指纹以及 `basket.py`、`test_regression.py` 两条实际写入路径。证据 `desktop-applied-record.png`。本岗位仅检查展示，未发重复应用请求；后端幂等保证以 QA 行为验收为准。

## 工单 UX-LW-004：命令超时应优先于父进程退出码，返修通过

- 严重度：P2。最初由本岗位源码预审发现：CommandReceipt 单凭 exit_code=0 显示“命令正常退出”，会掩盖父进程退出而所属后代超时的整条命令状态；初审阶段未伪造浏览器失败或模型成绩。
- 总负责人另建真实0模型命令样本：workspace `7c2ef332bc104b7b9bff05eb708dc3c8`，run `1d2e2ed05c39436b8e353b9371098724`。实际执行产生 `status=timed_out`、`exit_code=0`；原始证据 `.agentforge/local-refactor-ui-command/evidence.json`。没有修改五项模型预注册条件。
- 返修候选 `index-Ds5Pt871.js`。本岗位从工作台深链打开并真正 reload，公开 API 与实际 UI 核对：0模型调用，标题“命令超时，未验证通过”，应用按钮禁用；未将父进程退出码视为整个命令通过。
- 1440×900与390×844证据：`desktop-command-timeout-exit0-fixed.png`、`mobile-command-timeout-exit0-fixed.png`。本项签字仅证明真实命令回执投影，不能计为模型开发通过。

## 尚未签字的检查

尚待最新候选变化后的拒绝反馈与应用回执/幂等展示。正式四项工单期间本岗位保持只读；实际写回由 QA 和总负责人在独立验收后执行。

总负责人另安排第五项独立空目录真实交互验收，等待冻结路径、需求、补充内容与时点；会在该工单验证浏览器实际提交、补充、停止、已知结算、离开返回及恢复，不改变先前四项条件。UX-LW-001 后端分类说明和已知用量格式重试已返修，旧失败原文保留；尚无新同类失败终态供本岗位浏览器复验，不能据源码走查单独签此项。

截至本记录，无 P1 已证实问题；UX-LW-002/003/004 返修通过，UX-LW-001 待同类失败复验，另有明确未验证项，不能将整轮 UI 标为全部通过。

## 第五项真实空目录交互验收：执行记录

根负责人正式冻结代码 `09e1378` 和 `empty-project/interaction-preregister.json` 后，本岗位才启动。服务8011采用 native 配置，不访问原 WSL。项目为 `.agentforge/local-refactor-architecture/empty-project/project`，开工0文件；只读取公开 requirement.txt 与预注册 metadata，没有读取 maintainer-private 用例。

通过实际浏览器输入路径、登记项目、逐字填入 requirement.txt、勾选本机候选命令许可、点击开始开发。POST回执 workspace=`79f2ae1b60dc4b96971d6c3f12354c61`、run=`6946954a25e84d669f13c89abfa1caf2`、baseline_manifest=0、allow_commands=true，requirement 与冻结文件 trim 后相同。截图 `empty-run-created.png`，实际浏览器操作脚本 `empty-create.js` 只含公开需求。

观察首个实际 dispatch（事件565、impl-core、UTC12:00:28）后，通过页面只发送一次冻结补充：

> 再补充 README.md：说明 Python 标准库运行命令、tick 驱动方式、暂停/恢复示例，以及实际运行测试的命令。不要引入第三方依赖。

实际消息键 `a7227510-3589-4ed2-94bd-411c62f0f69a`；随后页面只点击一次停止。停止请求回执 initially stopping、尚有1个 sending；本岗位没有立即恢复。后续状态 stopped、9次记录中8个 accepted/usage_known、1个 not_sent/usage_known，unknown_settlement=false，没有 sending。候选 `cli.py/timer.py`、指纹 `9483024546e120850aafba32fdeda44ccb4f25088b7312c4f35d39843b40b286`、事件至599均保留。证据 `empty-supplement-stop.txt`、`empty-stopped-settlement.txt`、`empty-stopped.png`。

通过页面“所有本地工作区”离开，点击最近项目“UX 空目录番茄钟”，在开发工单下拉框选择同run。公开GET核对同一 run/candidate/fingerprint/messages，旧event ID全部存在；补充仍仅1条，allow_commands仍true。之后在页面仅点击一次“继续任务”，实际 resume POST `{allow_commands:true}`，回执同run queued，旧9次调用记录保留。证据 `empty-return-resume.txt`、`empty-returned-stopped.png`、`empty-resumed.png`。

以上证明真实浏览器提交、运行中补充、停止、已知结算、离开返回和显式恢复的执行链；最终功能、README、命令、审查和应用仍待后续真实结果与独立 QA，不据操作成功提前宣称代码通过。浏览器 trace 从提交前持续记录。

### 第五项本轮终态：预算受阻，未应用

真实 run 在恢复后进行到33次模型记录，unknown_settlement=false，最新命令通过，但历史两次命令失败保留；生成测试断言错误由真实工具回执反馈，再由后续 worker 修正。此行为属于生成测试修正，不自动计为实现缺陷自修复。两个先前失败子任务仍在图中，后续成功任务不掩盖失败。

终态 blocked，摘要为“模型输入和输出预算预留不足，保留候选”。本岗位没有无变化连续点击恢复，没有应用。界面在1440和390正确显示受阻、候选和下一步入口，不虚报已完成。已实际点击“导出当前记录”，下载为 `empty-blocked-export.json`。截图 `empty-blocked-desktop.png`、`empty-blocked-mobile.png`。

当前交互序列可独立签字，空目录项目最终代码交付不能签字；后续修订预算/上下文/计划后应保留本次失败与原配置。浏览器 trace 在此终态停止，压缩包 `output/playwright/local-workspace-ux/empty-interaction-trace.zip` 包含本次 trace/network 及其引用的 resources，没有打包其他会话全部资源。

## 同预算继续的事前检查

总负责人另冻结代码 `8dcf866`、服务8011 native 和 `empty-project/continuation-preregister-context.json`：同一第五run、33条历史记录/176316已知tokens、候选 `b958730c2d1d2f2fb33aa6d3a86f5f5dfd8c2db5aa0834cc8cafe9969da0f6c6`、相同需求/补充/私有验收，仍为240000总预算。计划只压缩最旧的完整 observations，不删除持久历史，不增加预算；继续时预算输入留空，保留原命令许可。进入下一真实模型段前，本岗位先在独立0模型命令样本检查非法输入，不在第五run试探非法预算。

### 工单 UX-LW-005：非法数字字符串被当成留空恢复

- 严重度：P1；状态：已交总负责人返工，第五次继续尚未执行。
- 目标：非法预算不得触发恢复或模型调用；真正留空应保留原预算。
- 入口/候选：workspace `7c2ef332bc104b7b9bff05eb708dc3c8`，0模型诊断 run `1d2e2ed05c39436b8e353b9371098724`，`index-FzB9pxr9.js`，390×844（已由实际截图和innerWidth/innerHeight复核）。
- 安全准备：只对该诊断run的 `/resume` URL设置浏览器 route；若意外发请求，记录请求体并返回明确测试422，不转发后端。这样能验证客户端是否尝试POST，同时保证0模型工单不被有效预算启动。这是客户端请求反例，不是后端/模型成功证据。
- 操作与结果：预算框输入15999、点击继续，显示范围错误，POST尝试0次；清空后键入字符 `e`，原生数字框 `value=''`、`validity.badInput=true`；再点击继续，产生1次POST尝试，payload仅 `{allow_commands:true}`。非法输入被误当成留空默认值。
- 后端核对：仍 `blocked`、`model_calls=0`，没有实际恢复或模型费用。
- 证据：`budget-invalid-first.txt`、`budget-string-invalid-first.png`。
- 预期：原生 badInput 或保留的非法字符串应在客户端报错，不能尝试POST；真实空值继续语义保持不变。
- 复验条件：同样本、同15999及e键入操作均0POST；清空后不对该0模型工单做有效恢复。确认新候选后再按已冻结计划，对第五run仅执行一次真正空预算继续，核对请求不含max_tokens且总cap仍240000。

### UX-LW-005 修订2复验：通过

真正 reload 为 `index-DmWqiA6F.js`；在390×844及1440×900重复同一0模型诊断样本、同一意外请求拦截保护。15999及原生 `badInput=true` 的e键入后均未尝试POST；清空后 `value=''`、`badInput=false`。后端仍blocked、0模型记录，未用有效预算启动该诊断工单。证据 `budget-invalid-retest.txt`、`budget-invalid-fixed-390.png`、`budget-invalid-fixed-1440.png`。旧失败证据保留，区分浏览器尝试与后端实际恢复。

### 第五同240000预算继续：真实操作与终态

复验后对第五run执行唯一一次继续。继续前33条记录、176316已知tokens、b958…0f6c6候选和唯一补充均与预注册相符；输入实际空且badInput=false。实际POST仅 `{allow_commands:true}`，没有max_tokens。回执同run queued、总cap仍240000，新 execution_segment `ad251cdb727e45159b4cb346084aeb62`，Prompt `local-agent@4`，实现SHA `28c558924e8063512c790da0bf10a5a89c15c83e071aef3f96b2494d80e0e243`。证据 `empty-same-budget-resume.txt` 与截图。

上下文按剩余预算裁剪实际生效，新增6条请求的 removed_observations 依次为5、9、12、13、16、17，输入字节为49458、30941、11094、21700、10827、9371；每条记录均注明 remaining_token_budget，cap均240000。持久observations由原13条增加到19条，非删历史。对两份实际浏览器导出逐项比较，旧33条调用、旧observations前缀、旧event ID、候选路径及补充均不变，证据 `empty-context-history-check.json`。

本段再次真实blocked：总39条记录、219713已知tokens、unknown=false，摘要仍“模型输入和输出预算预留不足，保留候选”。最新命令通过，原两次命令失败保留，候选指纹b958…0f6c6未变；未取得最终独立审查/应用资格。本岗位按冻结条件停止，不反复点击继续。已实际导出 `empty-context-blocked-export.json`，留 `empty-context-blocked-terminal.txt`、桌面与手机终态截图。这个结果不能写成“同预算成功完成”。

公开记录还显示前两条新增响应将finish的summary/passed/issues置于顶层，没有arguments；宿主默认读取空arguments后反馈成“当前候选尚无通过真实测试命令”，尽管已有通过回执。已交负责人定位协议归一化/严格拒绝与错误分类，避免将协议字段错位混为代码测试失败。此发现来自真实公开模型内容及工具观察，不修改维护者标准。

## 2026-12-02 接续：显式480000预算恢复与真实审查

本岗位新独立会话为 `local-workspace-ux-resume`，证据根 `output/playwright/local-workspace-ux-resume/`。原39条公开导出、219713已知tokens、blocked/unknown=false、候选b958…0f6c6已独立核对，原文件SHA及旧消息/event IDs记入 `resume-baseline-receipt.json`。只在根明确native服务就绪、QA协议focused通过、追加代码冻结后才操作；旧480k预注册的计划SHA与今天代码不相同，已事前上报并使用追加冻结 `continuation-code-freeze-20261202.json`，不覆盖旧预注册。

实际从工作台首页点击“本地工作区”，最近“UX 空目录番茄钟”，选择同工单6946954a25e84d669f13c89abfa1caf2。真正装载 `index-DmWqiA6F.js`。预算框填480000，浏览器值480000、badInput=false、valid=true，然后仅点击一次“继续任务”。实际网络唯一resume为200，body严格为 `{allow_commands:true,max_tokens:480000}`（`resume-post-body.txt`）。没有补充新需求、重发旧消息或执行额外命令。

公开记录独立核对 budget_adjusted 事件734：previous_limit=240000、new_limit=480000、previous_usage_tokens=219713。新segment `aeff567eb9c3423d9af5d1f098dda233`，Prompt `local-agent@5`，实际4模块SHA `a71b19112cac83772e5361527b5adf642d61e0d7025c328737cff02cdf462733`。旧39调用、旧observations前缀、旧event前缀和唯一补充逐项不变，候选指纹仍为 `b958730c2d1d2f2fb33aa6d3a86f5f5dfd8c2db5aa0834cc8cafe9969da0f6c6`；详 `after480k-resume-check.json`。

随后真实needs_review，43条请求记录、302191已知tokens、上限480000、unknown=false。UI显示真实9项unittest通过与独立模型审查，两个旧测试任务为“已调整任务”，原失败回执仍在详情/事件中，不改成成功。该过程不能写成原240000预算成功或首轮成功。

真实应用弹框已在1440×900与390×844检查并实际查看截图：桌面550×311px居中；手机约358×332px，docWidth=390，两按钮均44px、无页面横溢，长指纹完整换行。弹框固定b958…0f6c6、同工单ID与实际差异。Escape关闭后openDialogs=0、焦点回“审查并应用到原目录”。截图 `modal-desktop.png`、`modal-mobile.png`。本岗位未点“确认应用”，已通知根可在私有QA签字后应用。

中途一次组合工具返回UnknownProcessId且turn被打断；恢复后先读取实际snapshot，确认弹框尚未打开才继续只读检查，未重复resume。只观察到favicon.ico404，未出现新的业务API错误。

本次签字覆盖显式调额、旧历史保留、真实终态和所列审查弹框/窄屏/返回焦点场景。功能13项私有断言、README与原目录应用由独立QA及根负责，本报告不代签。旧UX-LW-001的历史解析原文保留，新段没有同类格式失败终态，不能用本成功样本声称该失败类别的浏览器复验已完成；本次未发现新的P0/P1交互缺陷。

### 第五真实应用后只读展示：通过

总负责人在私有QA候选验收后完成实际应用，本岗位随后新开同一深链只读复核：页面标题“已应用”，绿色通知“此候选已应用”，无可访问的再次应用按钮。展开“完整差异与应用记录”，直接从UI可读JSON核对state=committed、application_id=`8890136dd7e34543b10343cd2611bebd`、b958…0f6c6指纹，written为README.md、cli.py、test_timer.py、timer.py四个新增文件。截图 `applied-desktop.png` 已实际视觉检查，回执 `applied-ui-verification.json`。

诊断曾用全DOM查询搜到旧界面closed dialog内的隐藏确认按钮；可访问snapshot及实际截图均没有再次应用入口，不把隐藏节点当成可用控件。只读GET仍为43条记录、302191已知tokens、unknown=false。验收岗位未点确认应用、未发重复应用请求，独立私有/应用后代码复验以QA签字为准。专用浏览器会话已关闭，不影响本地服务。
