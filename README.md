# Orbit

Orbit 是参考 OpenWorker Harness 设计实现的 Python Agent 运行框架。它提供持久化会话、模型与工具循环、审批、标准 Agent Skills、CLI / MCP 工具、任务报告和执行证据，以及计划、记忆、调度和子任务协作。

支持 Windows 原生运行、Linux 和 macOS，要求 **Python 3.11+**。当前提供 Python SDK、命令行和 HTTP API；服务的 `/docs` 页面可用于调试接口。跨平台实现及实机验证范围见 [跨平台运行](docs/cross-platform.md)。

个人团队工作台提供与个人 Agent 的对话、异步员工任务，以及 Skill、MCP 和 Agent 的独立管理页。启动后访问服务根路径；配置与使用见[个人工作台说明](docs/personal-agent-quickstart.md)，验证范围见[MVP 验证记录](docs/personal-agent-mvp-verification.md)。

[V2：Agent 接入与 Skill 持续改进](docs/agent-learning-v2.md) 已实现首个完整闭环：接入 Claude Code、TRAE CLI（traex）与 Codex CLI 实例、自动采集 trace、集中学习生成候选、验证后发布，并分发给获准安装者。使用见[个人工作台说明](docs/personal-agent-quickstart.md)的 V2 接入章节，逐项证据见[V2 验证记录](docs/agent-learning-v2-verification.md)。

## 1. 安装

先把仓库下载到本机并进入 **Orbit 项目根目录**。下面选择 pip 或 uv 中的一种安装方式即可。

### 使用 pip 和 requirements.txt

Linux / macOS：

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m pip install --no-deps -e .
```

Windows PowerShell：

```powershell
py -3 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python -m pip install --no-deps -e .
```

`requirements.txt` 从 `uv.lock` 导出，固定运行依赖及其间接依赖的版本，并保留 Windows 等平台的安装条件。`pip install --no-deps -e .` 安装 Orbit 本身，提供 `orbit` 命令，并使本地源码修改立即生效。后续示例使用等价的 `python -m orbit` 入口。

如果 Windows 禁止执行激活脚本，可直接使用虚拟环境中的解释器：

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m pip install --no-deps -e .
.\.venv\Scripts\python.exe -m orbit --help
```

之后把示例中的 `python` 替换为 `.\.venv\Scripts\python.exe` 即可。

### 使用 uv

已安装 uv 时，执行：

```text
uv sync --locked
uv run orbit --help
```

uv 会创建 `.venv` 并安装 Orbit 和开发依赖。下文示例可通过 `uv run python -m orbit ...` 执行；Python 脚本使用 `uv run python ...`，无需激活虚拟环境。

## 2. 先跑一个无需模型的任务

在项目根目录执行：

```text
python -m orbit check-config
python -m orbit run "查询 Python 版本" --workflow version_brief
```

默认读取 `config/orbit.yaml`，使用规则模式，不需要模型 API Key。输出是 JSON 任务记录；成功时 `status` 为 `succeeded`，`output` 中包含 Python 版本。命令完成后会关闭本次服务并释放数据库锁。

默认账本位于 `var/orbit.sqlite3`，目录和数据库首次运行时自动创建，任务历史会保留。配置中的相对路径相对于配置文件所在目录解析；示例工具的输入路径相对于工具的 `workdir` 解析，因此本节命令从项目根目录执行。

Linux / macOS 或 PowerShell 7.3+ 可以继续运行 CSV 指标示例：

```bash
python -m orbit run "生成指标简报" --workflow metric_brief --inputs '{"path":"examples/data/metrics.csv"}'
```

预期汇总结果为：`count=3`、`total=162`、`average=54`。旧版 Windows PowerShell 对 JSON 命令行参数的引号处理不同，可使用下一节的 HTTP 示例提交同样的输入。

默认规则模式用于固定 Workflow 和工具调用。需要模型理解自然语言、选择工具和执行文档 Skill 时，按第 4 节配置模型。

## 3. 启动服务并提交任务

在终端 A 启动服务：

```text
python -m orbit serve --host 127.0.0.1 --port 8000
```

保持该终端运行，在浏览器打开：

- [接口调试页](http://127.0.0.1:8000/docs)：提交任务、查询结果、查看会话接口。
- [存活检查](http://127.0.0.1:8000/healthz)：服务进程是否存活。
- [就绪检查](http://127.0.0.1:8000/readyz)：运行时与账本是否就绪。

### Linux / macOS：在终端 B 调用 HTTP API

```bash
curl -X POST http://127.0.0.1:8000/v1/tasks \
  -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: metric-demo-001' \
  -d '{"task":"生成指标简报","workflow":"metric_brief","inputs":{"path":"examples/data/metrics.csv"}}'
```

接口返回 `202` 和任务记录，保存其中的 `task_id`。把下面的 `TASK_ID` 替换为实际 ID，查询完成状态、输出和轨迹：

```bash
curl http://127.0.0.1:8000/v1/tasks/TASK_ID
curl http://127.0.0.1:8000/v1/tasks/TASK_ID/trace
```

提交后任务异步运行，刚查询时可能仍为 `pending` 或 `running`；稍后查询直到 `succeeded`、`failed` 或 `cancelled`。相同 `Idempotency-Key` 和相同请求返回同一任务；要创建新任务请使用新键。

### Windows PowerShell：在终端 B 调用 HTTP API

```powershell
$body = @{
    task = "生成指标简报"
    workflow = "metric_brief"
    inputs = @{ path = "examples/data/metrics.csv" }
} | ConvertTo-Json -Depth 5

$task = Invoke-RestMethod -Method Post `
    -Uri "http://127.0.0.1:8000/v1/tasks" `
    -ContentType "application/json; charset=utf-8" `
    -Headers @{ "Idempotency-Key" = "metric-demo-001" } `
    -Body ([System.Text.Encoding]::UTF8.GetBytes($body))

Invoke-RestMethod -Uri "http://127.0.0.1:8000/v1/tasks/$($task.task_id)"
```

此方式适用于旧版 PowerShell，也避免命令行 JSON 引号和中文编码问题。

### 一个服务可以接受多个终端的任务

同一份 SQLite 账本同时由一个 Orbit 服务进程管理；该进程默认可以并发执行 4 个任务，也可以管理多个 Agent 和会话。多个终端或用户通过 HTTP 调用同一服务即可。

`python -m orbit run` 会启动自己的本地运行时。如果 `serve` 正在使用同一数据库，请通过 HTTP 提交任务，或先按 `Ctrl+C` 停止服务后再执行 `run`。启动两份独立服务时，为它们配置不同的 `runtime.database` 和端口。文件锁保护任务执行与重启恢复的管理权。

## 4. 配置模型并运行 Agent Skill

模型连接从项目根目录的 `.env` 读取（该文件已被 Git 忽略）。首次使用时复制模板并填写
`ORBIT_MODEL_BASE_URL`、`ORBIT_MODEL_NAME` 和 `ORBIT_MODEL_API_KEY`：

```powershell
Copy-Item .env.example .env
```

```dotenv
ORBIT_MODEL_BASE_URL=https://api.openai.com/v1
ORBIT_MODEL_NAME=gpt-4o-mini
ORBIT_MODEL_API_KEY=你的模型服务密钥
```

`config/agent-skills.yaml` 不再写死模型地址和模型名称，由前两个变量提供，未设置时沿用内置默认值；
使用其他兼容 OpenAI API 的服务时修改这里即可。`uv run orbit` 会自动加载当前目录的 `.env`，
且不覆盖启动进程时显式设置的同名环境变量，因此也可以直接在 PowerShell 中用
`$env:ORBIT_MODEL_API_KEY = "你的模型服务密钥"`（Linux / macOS 用 `export`）注入。

`.env` 只补全 YAML 中未显式设置的 `base_url` 和 `model`。其他已经写了这两项的配置
（例如 `config/ferry.yaml`）仍以 YAML 为准，不受这两个变量影响；凭据仍由各配置的
`api_key_env` 指定从哪个环境变量读取。

先查看可用 Skill 及其指令：

```text
python -m orbit skills list
python -m orbit skills show metric-brief
python -m orbit --config config/agent-skills.yaml check-config
```

`check-config` 检查配置、工具和所需环境变量；模型服务能否响应需要实际运行验证。查看 Skill 元数据和正文不调用模型。

Linux / macOS 或 PowerShell 7.3+ 执行文档 Skill：

```bash
python -m orbit --config config/agent-skills.yaml run "生成指标简报" --skill metric-brief --inputs '{"path":"examples/data/metrics.csv"}'
```

也可以在 Windows 上直接运行不需要传 JSON 命令行参数的 SDK 示例：

```text
python examples/harness_agent.py --config config/agent-skills.yaml
```

该示例使用公开 SDK 创建 Agent 和会话，加载 `metric-brief`，调用真实 CSV 工具并输出结果。每次执行创建新会话，历史保存在 `var/agent-skills.sqlite3`。

Orbit 中三种能力的用途：

| 类型 | 如何使用 | 作用 |
| --- | --- | --- |
| Tool | CLI `--tool`，或由 Agent 调用 | 一次原子能力，如读取 CSV、调用 MCP |
| Workflow | CLI `--workflow` | 固定 Python 流程，默认规则模式即可运行 |
| Skill | CLI `--skill`，或在 Agent 中选择 | 标准 `SKILL.md` 指令包，由模型按需加载并遵循 |

一次 CLI / `/v1/tasks` 请求只能选择 `tool`、`workflow`、`skill` 中的一项。Skill 位于 `skills/`，固定 Workflow 位于 `src/orbit/workflows/`；Skill 中的脚本必须由部署配置绑定到工具，才允许执行。

### 使用本机 Ferry 模型服务

本机 SSH 隧道监听 `127.0.0.1:8790` 时，可以使用 `config/ferry.yaml`。
先通过 `curl http://127.0.0.1:8790/v1/models` 确认模型列表；配置中的
`claude-gpt-6-1-sol` 可按需替换为列表中的其他有效 ID。

```bash
uv run orbit --config config/ferry.yaml check-config
uv run python examples/harness_agent.py --config config/ferry.yaml
```

Ferry 配置显式使用 `api_key_env: null`，无需设置 HTTP 密钥，访问权限由 SSH 隧道管理。
其他模型配置如果指定了 `api_key_env`，对应环境变量仍必须存在。模型配置中的
`api: responses` 使用 `/v1/responses`；默认 `api: chat_completions` 保持原接入方式。
当前 Responses 适配显式使用 `stream=false`，完整响应到达后才发送文本事件。
CLI 单任务和 SDK 会话均支持 Responses；工具调用、历史和用量仍保存到 Orbit 账本。

## 5. Python SDK 与数小时任务

多轮会话、工具审批、提问回复、计划、记忆、调度和子任务协作使用 [Python Harness SDK](docs/python-harness.md)。可以从 [examples/harness_agent.py](examples/harness_agent.py) 修改 Agent 的 `instructions`、`tools`、`skills` 和提交的任务；实际工具与脚本仍需在配置中注册。

数小时任务使用 `config/long-running.yaml`，同样先设置其中的模型地址、模型名称与环境变量：

```text
python examples/harness_agent.py --config config/long-running.yaml
```

该配置提供 4 小时活动时间、500 次模型工作调用、1000 次工具尝试和 1000000 输出 token 的预算。任务完成或任何预算耗尽都会结束；指标示例通常很快完成。业务长任务需替换为自己的目标与工具。该预算用于会话运行时，CLI 的 `/v1/tasks` 单任务流程使用 `runtime.task_timeout_seconds`。

审批或提问需要通过 SDK 或会话 HTTP 接口回复。服务重启时，已经开始但没有可靠结果的工具操作会保留为结果未知，避免自动重放外部操作。记忆与后续知识沉淀方案见 [Memory / Dreams 设计](docs/memory-and-dreams-design.md)。

## 6. 接入 MCP 工具

在终端 A 启动示例 MCP 服务：

```text
python examples/mcp_server.py
```

服务监听 `http://127.0.0.1:8001/mcp`。Linux / macOS 或 PowerShell 7.3+ 在终端 B 执行：

```bash
python -m orbit --config config/mcp.yaml run "求和" --tool add --inputs '{"a":2,"b":3}'
```

预期工具结果为 `{"total":5}`。接入自己的 MCP 服务时，修改配置中的 `server_url`、`tool_name` 和 `input_schema`；有认证要求时配置 `bearer_token_env`。

## 7. 配置与部署

| 配置 | 用途 | 默认账本 |
| --- | --- | --- |
| `config/orbit.yaml` | 无需模型的本地 Workflow / 工具体验 | `var/orbit.sqlite3` |
| `config/agent-skills.yaml` | 模型驱动的 Skill 与 SDK 会话 | `var/agent-skills.sqlite3` |
| `config/long-running.yaml` | SDK 长任务预算示例 | `var/long-running.sqlite3` |
| `config/mcp.yaml` | 本地 MCP 示例 | `var/mcp.sqlite3` |
| `config/production.yaml` | 启用 Bearer Token 的容器部署 | 容器内 `/data/orbit.sqlite3` |

不同配置文件的命令分别用 `python -m orbit --config 配置路径 ...`；`--config` 放在子命令前。

使用 Docker Compose 前，先设置长度足够的访问 Token，例如通过 `python -c "import secrets; print(secrets.token_urlsafe(32))"` 生成，再在当前终端设置 `ORBIT_READER_TOKEN`：

```text
docker compose up --build -d
docker compose logs -f orbit
```

Compose 使用非 root 用户、只读根文件系统和持久化数据库卷。默认只映射到本机 `127.0.0.1:8000`；业务 API 请求携带 `Authorization: Bearer 你的Token`。Windows Docker Desktop 使用 Linux containers。原生运行认证配置时，请把 `production.yaml` 的数据库路径改为本机可写目录。

对外提供服务需要启用 `auth`，由网关配置 TLS 和流量限制。当前 SQLite 后端支持单服务进程内的并发任务；多副本共享执行需要任务租约与所有权协调，不能直接共用同一个 SQLite 文件。

## 8. 常见问题

| 现象 | 处理方法 |
| --- | --- |
| `No module named orbit` 或找不到 `orbit` 命令 | 确认使用正确虚拟环境，并执行 `python -m pip install --no-deps -e .` |
| 提示缺少 `ORBIT_MODEL_API_KEY` | 在项目根目录的 `.env` 或启动 Orbit 的同一个终端设置变量；只体验 Workflow 时使用默认配置 |
| 默认模式提示需要模型 | 使用 `--workflow` 运行固定流程，或切换到已配置模型的 `agent-skills.yaml` |
| 提示已有服务持有数据库 | 通过已运行服务的 API 提交，或停止该服务；独立服务使用不同数据库 |
| 路径参数被拒绝 | 核对工具的 `workdir`、`allowed_paths`、`denied_paths`，并从项目根目录运行示例 |
| Windows JSON 参数解析失败 | 使用第 3 节的 PowerShell HTTP 示例，或第 4 节的 Python SDK 示例 |
| Windows CLI 配置使用 `.bat` / `.cmd` 被拒绝 | 使用明确的 `.exe`，或 `${PYTHON}` 加脚本参数 |

## 9. 开发与依赖更新

`requirements.txt` 只包含运行依赖。开发和测试使用项目的 `dev` 依赖组：

```text
uv sync --locked
uv run ruff check .
uv run ruff format --check .
uv run mypy
uv run pytest
```

依赖更新以 `pyproject.toml` 和 `uv.lock` 为准。修改声明并更新锁文件后，重新导出运行依赖：

```text
uv lock
uv export --locked --no-dev --no-emit-project --no-hashes --output-file requirements.txt
```

不要用当前开发环境的 `pip freeze` 覆盖运行依赖清单，避免混入测试工具和本机专属依赖。

进一步阅读：[Python SDK 与会话接口](docs/python-harness.md) · [Agent Skills](docs/agent-skills.md) · [Agent 运行机制](docs/agent-runtime.md) · [跨平台运行](docs/cross-platform.md) · [代码结构](docs/code-structure.md)。
