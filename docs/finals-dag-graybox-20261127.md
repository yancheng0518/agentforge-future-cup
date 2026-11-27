# AF-D2-G 固定 DAG 灰盒回执

第 1 修订 · 2026 年 11 月 27 日 · 提交岗位 `finals-developer` · 待 `finals-architect` 复核。对照 [架构第 3 节](finals-architecture-proposal-20261127.md#3-dag-排序配置能力与并行) 和 [独立测试矩阵 D01–D03](finals-qa-matrix-20261127.md#4-dag-与写集)。仓库基线为 `4f83e05`。

## 固定输入和复跑

在仓库根目录执行以下命令。脚本逐项核对波次、选派和拒绝字段，全部通过时退出码为 0。失败时退出码为 1，JSON 中保留期望和实际字段。

```powershell
.\.venv\Scripts\python.exe scripts/probe_finals_dag.py
.\.venv\Scripts\python.exe scripts/probe_finals_dag.py --case critical_path --case profile_load
```

[样本和预期](../benchmarks/autonomous/finals_dag_cases.json) 以 `schema_version=1` 固定任务顺序、依赖、写集、Profile 和每项 Worker 的虚拟执行时间。[复跑脚本](../scripts/probe_finals_dag.py) 用内存时钟推进整波，在全部 Worker 完成后应用虚拟结果并释放该波的占用。各记录包含波次和开始、结束时间，`snapshots` 包含就绪集合、分数分量、写冲突、Profile 负载以及选派和拒绝理由。`legacy` 按源图顺序取就绪任务并避开写冲突，`policy` 按第 3 节的分数、两层平局条件和已占任务数选派。灰盒没有可归属到 Profile 的在途 token 数据，因此负载比较使用真实发生的虚拟任务占用和稳定 ID。

## 自测记录

5 个样本共 8 组用例与策略均通过。两次完整 JSON 逐字一致，解析后的 LF 行尾文本 SHA-256 为 `7e8129209ad39200aece5576cc92b4f24bf036c254ac994f6b32872ec518313b`。模型请求和 Docker 调用均为 0。虚拟波次时间只用于说明固定调度行为。

- `critical_path`。两组均采用原序 `B,A,A2,A3` 和依赖 `A→A2→A3`，并行上限为 1。旧图序首派 `B`，`A` 于虚拟 5 ms 开始。提案首派 `A`，首波 `A=4`、`B=0`，分别有 2 和 0 条剩余路径边，两项等候波次均为 0。两组总时长皆为虚拟 14 ms。提案第 3 波派 `B` 时保留先前等待的两波。
- `ready_age`。`L` 在前四波均就绪但未获选，第 5 波等待分使 `L=4`，超过此时才就绪的 `H5=3`。旧顺序最后才派 `L`。两组总时长均为虚拟 6 ms。
- `stable_ties`。第 4 波三项都为 3 分。先在首次就绪较早的 `z-old`、`a-old` 中选择，再按图序选 `z-old`。新就绪项 `new` 在原图列第一，实际等到第 6 波。
- `write_conflict`。并行上限为 2。`numbers.py` 和 `Numbers.py` 归一化相交，`B` 第 1 波留下 `write_conflict`。`A,C` 同波开始，`A` 的 Worker 于虚拟 2 ms 完成，后继波等待 `C` 完成后才从虚拟 5 ms 开始。`D` 等到依赖 `A,B` 都成功后的第 3 波才开始。
- `profile_load`。两个运行在同一虚拟时刻按 fixture 顺序尝试占位。两个 Profile 都启用并具备 `python` 能力，初始均空闲。首个运行选 `profile-a` 并写入占用，次个运行在首波读到 `profile-a:1`、`profile-z:0`，选 `profile-z`。两边完成释放之后再次选择 `profile-a`。两运行最终余留占用为 0。

另在 D2 接入前用三个临时 SQLite 文件复跑 `AutonomousEngine.execute`。应用中 `_wave` 与 `4f83e05` 对应函数一致。每次使用 `tests/test_autonomous_engine.py` 提供的 `make_engine`、`FakeModel` 和 `FakeSandbox`，将 fixture 的写集和依赖传给 `task`，使用对应 `max_parallel`，依各样本波数送入 `dispatch`、`continue`，最后送入 `verify`、`finish`。旧模型协议的输入只投影 `id`、写集和依赖，任务的标题和说明由测试 helper 生成。实际 `dispatch.data.tasks` 分别记录 `[B] [A] [A2] [A3]`、`[H1] [H2] [H3] [H4] [H5] [L]`、`[A,C] [B] [D]`，峰值替身 Worker 为 `1,1,2`，三个终态均为 `succeeded`。此处对照的是旧引擎选派顺序，虚拟时长以灰盒输出为准。

## D2 与 T2 复用

按 fixture 中 `runs[].tasks` 原序建立 dispatch 数据，通过测试替身使用 `duration_ms` 驱动时钟或屏障。`duration_ms` 属于测量输入，构造模型任务时先移除。可给任务补齐 `title` 和 `instructions`，将 Profile 的 `enabled`、`version` 和能力映射到测试运行的冻结配置。`expected` 中每条 `waves` 依次为运行 ID、虚拟开始时间、虚拟波结束时间和选中任务 ID，`decisions` 按运行 ID、波次和任务 ID 约束特定字段。独立 QA 可获取产品事件或数据库后作同一投影，再核验进入 Worker 前回执已落盘。

灰盒使用固定、合法、全成功的图。产品入口的非法图、失败或取消依赖、角色拒绝与权限、跨运行并发临界区、回执写入失败和清理按 D01–D03 在 D2/T2 中独立跑实际入口。真实模型的质量、耗用和性能从正式对照取得。
