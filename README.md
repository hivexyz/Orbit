# Orbit

Orbit 将业务任务组织成 Agent 决策、可复用 Skill 和统一 Tool 调用，支持 CLI 与真实 MCP Streamable HTTP 服务，并用 SQLite 保存任务状态及执行轨迹。关键执行边界由运行时校验，不依赖模型遵守提示词。

当前实现支持单服务实例、多个并发任务、认证与调用方工具权限、幂等任务提交、取消、重启恢复、限长 Trace 和反馈。模型决策通过兼容 OpenAI 的 API 接入；默认规则路由使示例不依赖外部模型。

Agent 现已支持分层预算、工作上下文、完整证据归档、部分成果报告、错误恢复、限时缓存和无进展检测。配置与扩展契约见 [长任务执行说明](docs/agent-runtime.md)。

代码按职责组织为独立包，目录和阅读顺序见 [代码结构](docs/code-structure.md)。Agent 循环位于 `src/orbit/agent/engine.py`，模型适配位于 `src/orbit/llm/`。

## 本地运行

需要 Python 3.11+、uv 和 POSIX 环境（Linux / macOS）。

```bash
uv sync --locked
uv run orbit check-config
uv run orbit run "查询 Python 版本"
uv run orbit run "生成指标简报" --inputs '{"path":"examples/data/metrics.csv"}'
uv run orbit serve
```

`run` 与 `serve` 独占同一个任务账本，不能同时启动；服务启动后通过 API 提交任务。

```bash
curl -s http://127.0.0.1:8000/v1/tasks \
  -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: metric-demo-001' \
  -d '{"task":"生成指标简报","skill":"metric_brief","inputs":{"path":"examples/data/metrics.csv"}}'
```

返回 HTTP 202 和 `task_id`，随后查询 `/v1/tasks/{task_id}`。指标示例实际执行 CSV 查询工具和指标汇总工具，预期总计 162、均值 54。

## API

| 路径 | 用途 |
|---|---|
| `GET /healthz`、`GET /readyz` | 存活和就绪检查 |
| `GET /v1/catalog` | 当前调用方可用的 Tool / Skill 与输入 schema |
| `POST /v1/tasks` | 持久化提交任务，可带 `Idempotency-Key` |
| `GET /v1/tasks?limit=50&before=...` | 当前调用方的任务摘要，游标分页，可按 status 过滤 |
| `GET /v1/tasks/{id}` | 状态、结果与结构化错误 |
| `GET /v1/tasks/{id}/evidence` | 当前任务的证据目录 |
| `GET /v1/tasks/{id}/evidence/{evidence_id}` | 分页读取完整归档输出 |
| `POST /v1/tasks/{id}/cancel` | 取消待执行或运行中的任务 |
| `GET /v1/tasks/{id}/trace?after=0&limit=100` | 分页轨迹，返回 `next_sequence` |
| `GET /v1/tasks/{id}/trace?format=jsonl` | JSONL 导出，游标在 `X-Next-Sequence` |
| `PUT /v1/tasks/{id}/feedback` | 提交 `{accepted:true,comment:"…"}`，仅允许结束任务 |
| `GET /v1/metrics` | 调用方任务状态数量，Prometheus 文本格式 |

OpenAPI 文档位于 `/docs`。启用认证后，业务接口使用 `Authorization: Bearer <token>`；任务与轨迹只能由所属调用方访问。

结束任务默认保留 30 天，后台按批次清理状态、轨迹和反馈；任务幂等键也随记录过期。可用 `runtime.retention_days` 和 `maintenance_interval_seconds` 调整。

## 生产部署

```bash
export ORBIT_READER_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
docker compose up --build -d
```

镜像使用非 root 用户，根文件系统只读，任务账本挂载到持久卷 `/data`。对外提供服务时，在网关配置 TLS、请求速率限制和访问日志。Token 从环境或 Secret Manager 注入，不写入 YAML 或仓库。

SQLite 版本限定一个服务进程（Uvicorn `workers=1`），用文件锁阻止多个实例误共享账本。它适用于单节点业务服务；需要多副本时，应替换 TaskStore 为带租约的 PostgreSQL 任务存储，保持 Tool / Skill / Agent 契约不变。详细边界和演进方式见 [架构说明](docs/architecture.md)。

## 接入模型和 MCP

将配置的 `planner.kind` 改为 `openai`，设置 `base_url`、`model` 和 `api_key_env` 对应环境变量。模型返回结构化动作；未知工具、参数错误、越权动作和次数超限会被执行层拒绝。只保存动作与观察，不收集模型思考过程。

真实 MCP 示例：

```bash
# 一个终端启动示例服务
uv run python examples/mcp_server.py
# 另一个终端发起真实 MCP 协议调用
uv run orbit --config config/mcp.yaml run "求和" --tool add --inputs '{"a":2,"b":3}'
```

## 扩展与验证

新增 Tool 后端实现 `Tool.execute`，通过 `build_tools(..., factories=...)` 注入；新增业务流程继承 `Skill`，声明 schema 与 `required_tools`，注册到 `SkillRegistry`。Skill 内只通过 `ExecutionContext.call_tool` 调用工具，保持校验和审计一致。

```bash
uv run ruff check .
uv run mypy
uv run pytest
```

DPO 实验与任务编排服务属于不同工作流，本实现聚焦 Orbit 执行服务。没有包含模型训练或现单位内部数据。
