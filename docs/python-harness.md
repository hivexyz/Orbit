# Orbit Python Harness

Orbit 0.3 提供纯 Python 的 Agent Harness，参考 OpenWorker 的持久化会话、工具队列、审批、预算与恢复设计。运行时不依赖 Rust 子进程。设计基准和验收要求见 [实现清单](python-harness-plan.md)。

## 从 SDK 使用

在项目根目录的 `.env`（可从 `.env.example` 复制）或进程环境中配置
`ORBIT_MODEL_BASE_URL`、`ORBIT_MODEL_NAME` 和 `ORBIT_MODEL_API_KEY` 后，可运行仓库中的真实指标 Skill：

```bash
export ORBIT_MODEL_API_KEY="你的模型凭据"
uv run python examples/harness_agent.py --config config/agent-skills.yaml
```

`config/agent-skills.yaml` 的模型地址和模型名由上述环境变量补全；其他配置中显式写出的 `base_url` 和 `model` 以 YAML 为准。会话使用原生 OpenAI Chat Completions 工具调用和 SSE。SDK 示例会运行标准 `metric-brief/SKILL.md`，通过注册的 CLI 读取 CSV、汇总结果。默认规则模式不启动模型会话，固定 Workflow 继续通过任务入口运行。

```python
from orbit.config import Settings
from orbit.sdk import AgentDefinition, Harness, Principal


async def run():
    settings = Settings.load("config/agent-skills.yaml")
    async with Harness(settings) as harness:
        agent = await harness.create_agent(
            Principal(name="local"),
            AgentDefinition(
                name="metric-assistant-v1",
                instructions="根据指标 Skill 读取数据、计算并报告依据。",
                tools=["metric_query", "metric_summary"],
                skills=["metric-brief"],
                planning=True,
            ),
        )
        session = await agent.new_session()
        result = await session.run(
            "生成指标简报",
            inputs={"path": "examples/data/metrics.csv"},
            submission_id="metrics-request-001",
        )
        print(result.model_dump_json(indent=2))
```

`Principal` 是宿主应用提供的可信身份，SDK 不把模型输出当作权限。HTTP 入口从服务端认证配置取得身份。返回值应同时检查轮次状态、终止原因、待处理交互与最终输出；模型效果和业务验收需要应用自己的评测。

## 注册 Python 工具

```python
from orbit.sdk import ToolConfig


async def query_metrics(arguments, context):
    context.check_cancelled()
    await context.progress("正在查询", {"period": arguments["period"]})
    return {"period": arguments["period"], "total": 162}


harness.register_tool(
    ToolConfig(
        name="query_metrics",
        kind="builtin",
        description="查询业务指标",
        idempotent=True,
        input_schema={
            "type": "object",
            "properties": {"period": {"type": "string"}},
            "required": ["period"],
            "additionalProperties": False,
        },
    ),
    query_metrics,
)
```

工具须在创建 Agent 前注册，再由 Agent 的 `tools` 选择。回调取得 session、turn、call ID，可与进度事件关联。输入会先校验和复制，回调不能改变已持久化的调用参数。只有部署方声明幂等、只读并配置重试的工具才自动重试，每次物理尝试继续计入预算。CLI/MCP 复用现有工具实现与配置。

## 会话与审批

Agent 定义包含指令、选择的工具/Skill、审批策略与预算。相同调用方下，同名同定义可以重用；修改定义需要新名称。工具版本、配置、脚本代码指纹和执行后端变化使原审批失效，旧待审项会被新交互取代。

`approvals="writes"` 默认请求写动作审批，`always` 请求所有外部工具审批，`never` 由宿主明确关闭交互审批。审批模式不扩大 `Principal` 的工具或写权限。会话授权覆盖同一工具策略的后续调用，仍须逐次检查参数、路径与当前权限。

```python
waiting = await session.run("执行需要确认的操作", submission_id="request-002")
for item in waiting.interruptions:
    # 子任务交互使用 item.session_id，不能假设所有交互都属于父会话。
    await harness.respond(
        item.session_id,
        session.owner,
        item.turn_id,
        item.id,
        request_id="reply-002",
        decision="allow_once",
    )
finished = await harness.wait(session.id, session.owner, waiting.turn.id)
```

提问通过 `ask_user` 停车，回复使用 `decision="answer"` 和 `answer`。允许一次、允许会话、拒绝、提问回复都绑定不可替换的 turn / interaction / call。控制 ID 在会话内唯一；相同 ID 和相同内容去重，改变内容返回冲突。`revoke` 撤销会话授权，`cancel` 取消指定轮次，`close_session` 关闭已经结束的会话。

等待交互会释放执行槽。停止等待结果或断开事件连接，不会取消 Agent；取消需要显式调用取消接口。

## Skill 与上下文

Skill 继续采用标准目录 `SKILL.md`、`scripts/`、`references/`、`assets/`。模型初始只看到名称与描述，通过 `load_skill` 加载正文，通过 `read_skill_resource` 分页读取，通过 `run_skill_script` 调用绑定的 CLI。脚本必须同时被部署配置和 Agent 的工具选择允许。

加载状态和资源哈希持久化，正文在工作上下文中保留。普通历史和结果预览可以压缩，原始历史仍可通过 `read_history` 或 HTTP 分页读取；记录提供工具输出哈希。资源变化拒绝使用旧版本。`disable-model-invocation` 的 Skill 由用户调用 `activate_skill` 显式启用，`deactivate_skill` 停用本会话 Skill，并提示模型停止遵循旧指令。

上下文压缩的摘要只来自已保存事实，包括用户参数预览、工具名称、结果预览和记录位置。关键权限拒绝与结果未知独立保留，模型不能通过摘要覆盖原始事实。

## 预算与协作

`runtime.harness_budget` 是部署方的上限；Agent 显式预算不能超过它，省略预算时使用部署默认值。配置收紧后，已有会话按当前上限执行，已存定义继续保持不可变。

默认上限为 100 次工作模型调用、256000 输出 token、每次最多 8192 输出 token、200 次工具尝试、8 次错误、4 次无进展重复和每轮 120 秒活动时间。额外预留一次最多 512 token 的无工具收尾，预留包含在总输出预算中。排队和人工等待不计入活动时间，工具取消清理有有界宽限期。

父任务与所有子任务共享模型、输出 token 和工具预算，创建子代理不会产生新额度。模型调用前提交预留，在收到可靠用量后结算；中断时保守保留费用估算。调用 ID 不能在已保存历史中重复使用。

可按 Agent 选择启用：

- `planning=True`：`update_plan`，最多 32 步且只能有一个进行中步骤；计划不替代执行证据。
- `memory=True`：`save_memory` / `read_memory`，按调用方和 Agent 名隔离，最多 32 条跨会话记忆。
- `scheduling=True`：创建/取消持久化定时提交；重复调度间隔至少 60 秒。先前轮次未正常完成时暂停后续调度。
- `subagents=["agent-name"]`：委派给已注册 Agent，工具和 Skill 范围以及审批策略不能扩大。每会话最多 8 个子任务、最多 4 层派生；等待子任务释放执行槽，多层提问返回叶子交互。

相关会话可使用 `send_message` / `read_messages` 传递持久化消息。消息属于数据，不能授予权限。

## HTTP 接口

`uv run orbit --config config/agent-skills.yaml serve` 启动 API；生产配置启用 Bearer Token。SDK 与会话 HTTP 接口使用同一个 Harness。

| 接口 | 行为 |
| --- | --- |
| `GET /v1/harness` | Python 实现与实际执行放置 |
| `POST /v1/agents` | 注册不可变 Agent 定义 |
| `POST /v1/sessions` | 通过 Agent 名创建会话 |
| `GET /v1/sessions`、`GET /v1/sessions/{id}` | 调用方会话列表与状态 |
| `POST /v1/sessions/{id}/turns` | 持久化提交，要求 `submission_id` |
| `GET /v1/sessions/{id}/turns/{turn}` | 指定轮次状态 |
| `GET /v1/sessions/{id}/history` | `after` / `limit` 分页原始历史 |
| `GET /v1/sessions/{id}/events` | 游标事件；`stream=true` 使用 SSE |
| `GET /v1/sessions/{id}/budget` | 根任务的共享预算与用量 |
| `POST /v1/sessions/{id}/interactions/{interaction}/response` | 审批与提问回复 |
| `POST /v1/sessions/{id}/grants/{grant}/revoke` | 撤销会话授权 |
| `POST /v1/sessions/{id}/cancel`、`close` | 取消轮次与关闭会话 |
| `POST /v1/sessions/{id}/skills/{name}/activate`、`deactivate` | 显式启用与停用 Skill |
| `POST /v1/sessions/{id}/schedules` | 显式创建调度 |
| `POST /v1/sessions/{id}/schedules/{schedule}/cancel` | 取消未来调度 |

原有 `/v1/tasks`、CLI Workflow、任务报告和证据 API 保持兼容。它们沿用单任务编排器及原配置预算；多轮会话使用新的持久化运行时。二者共享实际工具与全局执行槽。

## 执行放置与恢复

### 数小时任务

[config/long-running.yaml](../config/long-running.yaml) 提供 4 小时活动时间、500 次模型工作调用、1000 次工具尝试与 1000000 输出 token 的示例。配置模型服务和 `ORBIT_MODEL_API_KEY` 后，可运行：

```bash
uv run python examples/harness_agent.py --config config/long-running.yaml
```

示例任务仍是指标简报，完成后立即结束。业务长任务需要选择自己的工具、Skill 与任务目标。时间只是预算之一，模型调用、工具次数、错误或输出额度先耗尽时也会结束。

该配置应用于 Python Harness 与 `/v1/sessions`。兼容的单任务 `orbit run` / `/v1/tasks` 使用 `runtime.task_timeout_seconds`，其配置上限是 1 小时。新会话时间上限可设到 24 小时，默认 120 秒。普通工具单次最长 300 秒，数小时的训练/批处理应由外部服务异步提交，持久化 job ID，再查询状态。

进度查询工具可以由部署方设置 `allow_repeated_results: true`，允许多次返回同一 running 状态；总调用、token 和时间预算仍生效，查询间隔应避免浪费模型调用。

现有运行时支持断开观察后继续执行与持久化审批等待。服务重启后的普通运行中轮次会标记 interrupted，不自动接管续跑，已开始而没有结果的动作仍需核对。小时级持续运行尚未实测；要支持可靠的自动断点续跑，还需增加阶段 checkpoint、外部任务回执核对与恢复执行策略。

默认 `LocalExecutionBackend` 在宿主执行 CLI 和 Python 回调，MCP 执行在配置的服务端。路径检查不等于操作系统隔离。

`DockerCLIBackend` 通过本机 Docker 端点执行 CLI：Linux / macOS 使用 Unix socket，Windows 使用 Docker Desktop 的本机 named pipe 并运行 Linux 容器。固定程序映射、只读根文件系统、关闭网络、无额外 capabilities、限制 PID/CPU/内存；镜像必须预先安装并包含 `/usr/bin/timeout`。只挂载明确允许的数据和程序，拒绝覆盖禁止路径。容器内硬超时和退出清理都生效，Docker 故障不会回退到宿主。Python 回调和 MCP 保持各自执行放置。部署应使用固定镜像 digest 和可信宿主目录；本后端不声称能防御宿主恶意并发替换挂载源。

宿主平台差异集中在 `orbit.platform`：排他数据库锁使用 portalocker；CLI 清理在 Linux / macOS 使用进程组，在 Windows 使用 Job Object。Windows 命令必须在 Job 绑定后才能启动，取消和超时均回收派生进程。路径由宿主 `Path` 解析，容器内部路径保持 Linux 格式。完整说明见 [跨平台运行](cross-platform.md)。

```python
from orbit.sdk import DockerCLIBackend

backend = DockerCLIBackend("python:3.11-slim")  # 生产使用已安装的固定 digest
harness = Harness(settings, execution_backend=backend)
```

多文件程序的依赖与凭据交付可以由宿主提供 `ExternalCLIBackend` 适配。外部后端失败不启动本地备用命令。

SQLite 采用现有单实例进程锁。提交、状态、历史、事件和收据原子写入。启动只执行未开始的 queued 轮次，保存待审批状态；running / executing 的中断轮次不会重放。started 没有结果时记录 `TOOL_OUTCOME_UNKNOWN`，原操作可能已完成或仍运行，需要显式核对后决定下一步。

会话数据库含执行所需数据，生产部署需负责数据保留、备份和加密。多副本需要另实现带租约和 fencing 的存储适配器；当前版本使用单服务实例。验证范围见 [验收记录](verification.json)。
