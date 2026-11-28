# AgentForge 部署与复现指南

> 面向评审专家与复现者。项目：**AgentForge 可验证的多智能体开发编排工作台**（赛题一+奶龙队+AgentForge）。
> 版本 2026-11-28。运行当前交付随附的源码，版本及校验值见随包清单。初赛归档标签为 `v1.4-submission-20261114`。 [公开仓库](https://github.com/yancheng0518/agentforge-future-cup)

## 0.1 交付的脚本与文档一览

| 文件 | 作用 |
|---|---|
| `一键启动.ps1`（源码根目录） | 一键安装依赖、构建前端、启动 Docker、环境预检和工作台 |
| `部署.ps1`（源码根目录） | 完整部署。支持 `-NativeDocker`、`-DownloadInputs`、`-Launch`、`-CheckOnly` |
| `docs/model-access.md` | DeepSeek 官方 API 接入、部署方自备 Key、探针、错误排查与计费 |
| `docs/deploy-and-reproduce.md` | 本文件：环境要求、部署与复现步骤、常见问题 |
| `scripts/setup.ps1` | 创建虚拟环境、安装锁定依赖、npm 安装与前端构建、生成 `.env` |
| `scripts/install-wsl-runtime.ps1` | 安装并校验 Microsoft WSL 运行时（**需要管理员**，`/norestart`，不主动重启） |
| `scripts/download-sandbox-inputs.ps1` | 下载并校验 WSL MSI 与 Ubuntu rootfs（约 700 MB） |
| `scripts/setup-wsl-sandbox.ps1` | 导入专用 `AgentForge` WSL 发行版、安装 Docker Engine、构建 `agentforge-test:py313` |
| `scripts/setup-sandbox.ps1` | 原生 Docker 环境下构建验收镜像 |
| `scripts/start-sandbox.ps1` | 启动已安装的 WSL Docker Engine 并检查镜像（不安装、不修改防火墙） |
| `scripts/preflight.py` | 只读预检：模型配置 + 隔离环境，不发送模型请求 |
| `scripts/probe_model.py` | 模型协议探针：验证工具调用与 JSON 输出（≤2 次请求，可能计费） |
| `scripts/workbench.ps1` / `scripts/backend.ps1` | 构建前端并启动单端口工作台 |

## 0. 两种复现目标

| 目标 | 需要什么 | 能验证什么 | 推荐入口 |
|---|---|---|---|
| **A. 离线复核** | 解压后的评审包和浏览器 | 两轮真实运行的事件时间线、任务分派、Docker 验收、实际保存与版本下载 | 压缩包根目录 `00_评审入口.html` |
| **B. 完整闭环验证** | 部署方自备可用的 DeepSeek 官方 API Key 和 Docker | 新建真实模型任务、Docker 隔离验收、语义审查与反馈修正 | 配置 `DEEPSEEK_API_KEY` 后按第 3 节运行 |

目标 A 直接打开本地 HTML，无需安装、模型 Key 或 Docker。目标 B 需要在源码目录启动工作台，配置 Key 并准备 Docker。缺少前置条件时，实时入口会提示补齐配置。

## 0.2 复现范围与前置条件（评委须知）

「评委自备 API Key 后能复现到什么程度」的如实说明：

| 复现等级 | 前置条件 | 可复现内容 | 不可复现 / 不确定 |
|---|---|---|---|
| **L1 离线查看**（零成本） | 解压和浏览器 | 实际运行事件、双套验收、项目版本 ZIP、公开批次与独立签字 | 记录属于已封存批次 |
| **L2 平台测试**（零模型成本） | Python、Node.js 与锁定依赖 | 后端回归、前端测试与生产构建 | 模型效果由单独的真实评测核对 |
| **L3 真实模型 + Docker 闭环**（需 Key + Docker） | 自备 DeepSeek 官方 API Key 和 Docker 隔离环境 | 新建任务、动态编排、Docker 验收、语义审查、失败反馈与有限修正、项目持续开发 | 每次生成的代码、请求用量、耗时及修正轮次可能变化 |
| **L4 对照/复现包实验**（可选、成本高） | 同上加冻结的任务与验收条件 | 单 Agent、固定串行、动态并行对照，预设缺陷实验 | 官方重跑作为新批次记录，各批结果独立核对 |

真实模型工作流直连 `https://api.deepseek.com`，使用 `deepseek-flash`。部署方在自己的 DeepSeek 账户创建官方 Key，并通过 `scripts/probe_model.py` 检查工具调用与 JSON 输出。 [模型接入文档](model-access.md) · [DeepSeek 密钥管理](https://platform.deepseek.com/api_keys)

**隔离环境**：Windows 首选 WSL2 专用发行版（`部署.ps1 -DownloadInputs` 引导安装）；已有 Docker Desktop（Linux 容器）或其他原生 Docker 的机器可用 `部署.ps1 -NativeDocker`（需 `docker` CLI 可用）。macOS 与未安装 Docker 的环境仅能完成 L1/L2，不能完成真实候选的隔离验收。

**首次成本与时间**：依赖安装约 2–10 分钟；WSL 运行时 + 发行版 + 验收镜像约 10–30 分钟（需管理员与网络，首次下载约 700MB）；镜像构建需联网拉取固定 base digest `python:3.13-slim@sha256:e48f59cdba69a3cbd9ed2cf0f348d90d45a8d350d98134cf1070bc106ee9ed90`（2026-11-14 已从浮动 tag 改为 digest 锁定；重建后的验收镜像 ID `sha256:a6bd11ad555ce7120a31432d37209ae7050d0079f8a15f8e7bbd2ae1cac1f296`）。真实运行按模型供应商计费。

**已知不确定项（如实标注）**：换机从零复现未实测；WSL 预览生命周期历史上出现过退出失败（已修复并保留记录）；模型输出具有随机性；本项目不保证与历史批次在 tokens/耗时/修正轮次上逐项一致。

完整证据索引在评审包 `07_其他说明与证据/证据索引.md`。

## 1. 环境要求

| 项 | 要求 | 本机实测版本 |
|---|---|---|
| 操作系统 | Windows 10/11 x64（或用 Linux + 原生 Docker） | Windows 11 |
| Python | 3.11+（推荐 3.13） | 3.13.5 |
| Node.js | 20+（推荐 24） | 24.14.1 |
| 隔离执行 | WSL2 + 专用 `AgentForge` 发行版 Docker Engine（Windows 首选）；或 Docker Desktop / 原生 Docker Engine（`-NativeDocker`） | WSL 3.0.3 / Ubuntu 22.04 / Docker 29.9.3 |
| 磁盘 | ≥ 3 GB（依赖、镜像与运行数据） | — |
| 网络 | 首次安装依赖和构建镜像需要联网。真实模型运行时后端需能访问 `api.deepseek.com` | — |

## 2. 快速体验（压缩包，无需模型 Key）

1. 解压 `赛题一+奶龙队+AgentForge.zip` 到任意本地目录（路径可含中文）。
2. 打开包根目录的 `00_评审入口.html`，选择离线时间线。两个样本分别对应看板第 2、3 版。时间线推进到保存事件后，可下载该版本的源码 ZIP。各轮验收回执与批次见入口中的证据索引。

3. 如需启动工作台，在含 `backend/` 的源码根目录打开 PowerShell。评审包中的源码根目录是 `05_项目代码`。

```powershell
powershell -ExecutionPolicy Bypass -File .\一键启动.ps1
```

脚本创建虚拟环境并安装锁定依赖，构建前端，尝试启动 WSL Docker，预检后启动工作台（默认 <http://127.0.0.1:8005>）。公开包把示例运行保存在静态时间线中。工作台首次启动时使用新的本地运行库，随后显示该副本自己的项目和任务。

常用参数：

```powershell
# 只检查环境，不启动服务
powershell -ExecutionPolicy Bypass -File .\一键启动.ps1 -SelfTest
# 指定端口 / 跳过 Docker / 不自动开浏览器
powershell -ExecutionPolicy Bypass -File .\一键启动.ps1 -Port 8010 -SkipSandbox -NoBrowser
```

静态时间线保存在 `09_离线评审回放/index.html`，可在工作台关闭时查看。

## 3. 完整复现（真实模型 + 隔离验收）

### 3.1 获取源码

在随包 `05_项目代码` 内执行。使用 Git 时请以当前交付清单的源码版本为准。

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1
```

### 3.2 配置模型与隔离环境

部署方在 DeepSeek 开放平台创建官方 API Key，并把它配置给后端进程。Windows 可写入当前用户环境变量 `DEEPSEEK_API_KEY`。也可在包含 `backend/` 的目录复制 `.env.example` 为 `.env`，再编辑。读取优先级是当前进程、项目 `.env`、Windows 当前用户。空值继续查找。 [DeepSeek 密钥管理](https://platform.deepseek.com/api_keys)

```dotenv
DEEPSEEK_API_KEY=
AGENTFORGE_DOCKER_BACKEND=wsl
AGENTFORGE_WSL_DISTRO=AgentForge
AGENTFORGE_TEST_IMAGE=agentforge-test:py313
```

`DEEPSEEK_API_KEY=` 只在用 `.env` 存放密钥时填写。服务端地址与模型由项目配置，Key 只保存在部署方环境。修改配置后重启后端。

首次在一台新机器上构建隔离环境（需要网络与管理员权限，约 10–30 分钟）：

```powershell
# 1) 下载并校验官方输入文件（WSL MSI + Ubuntu rootfs，约 700 MB）
powershell -ExecutionPolicy Bypass -File .\scripts\download-sandbox-inputs.ps1

# 2) 以管理员身份安装 WSL 运行时（会检查 MSI 哈希与 Microsoft 签名；不主动重启）
#    注意：必须以管理员身份打开 PowerShell 后执行
powershell -ExecutionPolicy Bypass -File .\scripts\install-wsl-runtime.ps1

# 3) 导入专用发行版、安装 Docker Engine、构建验收镜像
powershell -ExecutionPolicy Bypass -File .\scripts\setup-wsl-sandbox.ps1

# 或直接使用部署脚本（自动按顺序执行 1–3 与预检；-DownloadInputs 才会自动下载）
powershell -ExecutionPolicy Bypass -File .\部署.ps1 -DownloadInputs
```

> 已有原生 Linux Docker 的机器改用：`powershell -ExecutionPolicy Bypass -File .\部署.ps1 -NativeDocker`。
> 模型 Key 的获取、填写的变量、探针与错误分类见 **[模型接入文档](model-access.md)**。

之后每次启动：

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\start-sandbox.ps1
.\.venv\Scripts\python.exe scripts\preflight.py      # 退出码 0 表示已读取 Key 配置且 Docker 可用
.\.venv\Scripts\python.exe scripts\probe_model.py    # 真请求，检查认证和工具 / JSON 协议
powershell -ExecutionPolicy Bypass -File .\scripts\workbench.ps1 -Port 8005
```

### 3.3 Linux 原生 Docker

在含 `backend/` 的项目根目录运行以下命令。本机已验证的路径是 Windows + WSL2 Docker，Linux 新机应按同一预检与协议探针验收。

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r backend/requirements-lock.txt
npm --prefix frontend ci
npm --prefix frontend run build
docker build -t agentforge-test:py313 sandbox
export AGENTFORGE_DOCKER_BACKEND=native
read -rsp 'DeepSeek API Key: ' DEEPSEEK_API_KEY; printf '\n'
export DEEPSEEK_API_KEY
.venv/bin/python scripts/preflight.py
.venv/bin/python scripts/probe_model.py
.venv/bin/python -m uvicorn agentforge.app:app --app-dir backend --host 127.0.0.1 --port 8005
```

由服务管理工具启动时，将 `DEEPSEEK_API_KEY` 注入该服务进程的环境。

### 3.4 平台测试（不调用模型）

```powershell
.\.venv\Scripts\python.exe -m pytest -q
Push-Location frontend
npm test
npm run build
Pop-Location
```

当前评测批次可从评审入口的证据索引回查。

## 4. 目录与数据

| 路径 | 说明 |
|---|---|
| `backend/agentforge/` | FastAPI、编排内核、调度、SQLite、沙箱、项目/Web 模块 |
| `frontend/` | React 工作台源码（构建产物在 `frontend/dist/`） |
| `tests/` | 平台回归测试（Stub/假传输，不调用真实模型） |
| `acceptance/`、`benchmarks/` | 独立验收与冻结任务 |
| `scripts/` | 安装、启动、预检、复现、对照实验脚本 |
| `.agentforge/`（运行时生成） | 运行数据库、事件、候选副本、日志（`.gitignore`，不入库） |
| `docs/` | 架构、验证、评测、环境与依赖说明 |

## 5. 常见问题

| 现象 | 原因与处理 |
|---|---|
| `preflight.py` 退出码 2 | 检查官方 `DEEPSEEK_API_KEY` 和 Docker。可继续浏览随包回放 |
| WSL 报 `Stopped` | 运行 `scripts\start-sandbox.ps1` 启动发行版与 Docker |
| 端口被占用 | 使用 `-Port 8006` 等其他端口 |
| 启动后页面空白 | 前端未构建：`cd frontend; npm ci; npm run build` |
| 新建任务报「隔离环境不可用」 | Docker/镜像缺失，属明确阻塞；按 3.2 构建 `agentforge-test:py313` |
| `npm ci` 失败 | 检查网络与 Node 版本；项目锁定文件为 `frontend/package-lock.json` |
| 中文路径/换行 | 已按 UTF-8 处理；Windows 换行差异在 `.gitattributes` 中冻结证据文件 |

## 6. 安全与边界（如实声明）

- 仅监听 `127.0.0.1`，是**单机本地工具**：无多用户认证、无公网部署，请勿直接暴露公网。
- 候选 Python 只在 Docker 中执行（禁网、只读根文件系统、非 root、capabilities 丢弃、资源限额）；父子进程同容器同 UID，**不是面向任意恶意代码的强对抗沙箱**。
- 官方 API Key 仅供后端读取。前端、日志、归档和交付压缩包均排除密钥。
- 真实模型运行使用部署方的 DeepSeek 账户额度。平台回归测试使用测试替身。 [DeepSeek 模型与价格](https://api-docs.deepseek.com/zh-cn/quick_start/pricing/)

## 7. 一键启动脚本做了什么

| 步骤 | 行为 | 失败时 |
|---|---|---|
| 依赖检查 | 检查 `.venv`、Node、npm；缺失则执行 `scripts/setup.ps1` | 提示安装 Node/Python 后退出 |
| 前端 | 缺失 `node_modules` 执行 `npm ci`；缺失 `dist` 执行 `npm run build` | 报错并退出 |
| 隔离环境 | 尝试启动 WSL `AgentForge` Docker（可选） | 警告并继续（浏览模式） |
| 预检 | 运行 `scripts/preflight.py`（不发模型请求） | 退出码 2 时给出提示并继续 |
| 启动 | 新窗口运行 `scripts/backend.ps1`，轮询 `/api/health`，成功后打开浏览器 | 提示查看后端窗口错误 |
