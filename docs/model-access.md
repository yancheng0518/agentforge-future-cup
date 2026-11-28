# DeepSeek 官方 API 接入

AgentForge 的真实模型工作流直连 DeepSeek 官方 API。**部署方自备可用的 DeepSeek 官方 API Key，并使用自己的账户额度。** 无 Key 时可浏览随包运行、协作图和项目版本。 [部署与复现指南](deploy-and-reproduce.md) · [DeepSeek 官方文档](https://api-docs.deepseek.com/zh-cn/)

## 1. 创建官方 Key

1. 登录 DeepSeek 开放平台，在 API Keys 页面创建密钥。保存完整密钥，避免把它写入聊天、截图、前端或 Git。 [DeepSeek 密钥管理](https://platform.deepseek.com/api_keys)
2. 核对账户余额。正式运行、协议探针和评测按部署方账户计费。 [DeepSeek 模型与价格](https://api-docs.deepseek.com/zh-cn/quick_start/pricing/)
3. 项目已配置服务地址 `https://api.deepseek.com`、模型 `deepseek-flash`。只需提供 `DEEPSEEK_API_KEY`。工具调用和 JSON 输出都走官方 `POST /chat/completions`。 [DeepSeek 接口说明](https://api-docs.deepseek.com/zh-cn/)

## 2. 在后端配置 Key

任选一个位置填写 `DEEPSEEK_API_KEY`。后端依次读取当前进程环境、项目根目录 `.env`、Windows 当前用户环境变量，遇到空值时继续查找。修改后重启后端。如果当前终端继承了旧的进程环境值，请用新终端启动。

- **Windows 本地部署**。在「环境变量」的「用户变量」中添加或编辑 `DEEPSEEK_API_KEY`，变量值只填完整密钥。
- **服务端部署**。用服务管理工具把 `DEEPSEEK_API_KEY` 注入后端进程环境。
- **项目本地配置**。在实际包含 `backend/` 的项目目录复制 `.env.example` 为 `.env`，编辑其中的 `DEEPSEEK_API_KEY=`。已有 `.env` 时直接编辑。

```dotenv
DEEPSEEK_API_KEY=
```

`.env` 由 Git 和交付包排除。后端只报告配置是否可读，协议探针才验证真实认证和协议。历史赛方网关批次记录可以在 [模型诊断](model-diagnosis.md) 查阅。

| 可选配置 | 默认 | 用途 |
| --- | --- | --- |
| `AGENTFORGE_LLM_TIMEOUT` | `60` | 单次 HTTP 请求超时，单位为秒 |
| `AGENTFORGE_LLM_MIN_INTERVAL` | `4.2` | 项目内请求起发间隔，单位为秒 |
| `AGENTFORGE_DOCKER_BACKEND` | `wsl`（模板） | Windows 专用 WSL2 Docker。本机原生 Docker 使用 `native` |
| `AGENTFORGE_WSL_DISTRO` | `AgentForge` | WSL2 专用发行版名称 |
| `AGENTFORGE_TEST_IMAGE` | `agentforge-test:py313` | 隔离验收镜像标签 |

## 3. 预检和真实验证

```powershell
.\.venv\Scripts\python.exe scripts\preflight.py
.\.venv\Scripts\python.exe scripts\probe_model.py
```

`preflight.py` 只检查模型配置和 Docker。退出码 `0` 表示已读取 Key 配置且 Docker 可用，`2` 表示条件不足。`probe_model.py` 会发送最多两次真实请求，检验只读工具调用、工具结果往返和 JSON 输出，把脱敏证据写入 `.agentforge/model-probe.json`。退出码 `0` 表示本次协议检查通过。随后可在工作台提交一条新需求，查看 Docker 测试、语义审查与版本记录。[部署与复现指南](deploy-and-reproduce.md)

## 4. 排查错误

| 现象 | 处理 |
| --- | --- |
| HTTP 401 | 在官方控制台核对密钥是否有效，重新完整复制并重启后端 |
| HTTP 402 | 检查 DeepSeek 账户余额 |
| HTTP 429 | 检查账户并发和请求速率，必要时减少同时提交或调大本地起发间隔 |
| HTTP 500、503 或 504 | 查看服务状态，待服务恢复后重试 |
| 工具调用或 JSON 检查失败 | 查看脱敏探针和运行回执，确认本次请求的协议阶段 |
| Docker 未就绪 | 启动隔离环境并再次预检。无 Key 或 Docker 时仍可浏览回放 |

限流以官方账户和服务实际状态为准，本地间隔是 AgentForge 的请求调度设置。发送内容包含任务需求、相关源码和验收反馈，请用获准向模型服务发送的数据。 [DeepSeek 错误码](https://api-docs.deepseek.com/zh-cn/quick_start/error_codes/) · [DeepSeek 限速与隔离](https://api-docs.deepseek.com/zh-cn/quick_start/rate_limit/)
