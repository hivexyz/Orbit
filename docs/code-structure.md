# Orbit 代码结构

包根只保留版本和命令行转发入口。按职责定位实现，跨模块使用统一数据契约，避免执行逻辑依赖 HTTP 或具体存储实现。

Python Harness 的公开入口是 `src/orbit/sdk.py`。阅读会话执行时，先看 `domain/harness.py`，再从 `application/harness.py` 进入 `agent/session_runtime.py`；单任务兼容路径继续使用下方 `engine.py`。

| 模块 | 会话职责 |
| --- | --- |
| `domain/harness.py`、`domain/session_ports.py` | Agent、Session、Turn、交互与存储/扩展协议 |
| `application/harness.py` | SDK、执行槽、调度与生命周期 |
| `application/session_extensions.py` | 计划、跨会话记忆、子任务和消息 |
| `agent/session_runtime.py` | 模型与工具循环、审批、取消及共享预算 |
| `agent/session_context.py` | 历史预览、事实摘要、受保护 Skill 上下文 |
| `agent/session_dispatch.py` | 受控动作解析、参数与权限、版本指纹 |
| `storage/sessions.py` | 会话、历史、收据、事件与共享预算事务 |
| `llm/session.py`、`llm/harness_openai.py` | 模型协议及原生工具调用/SSE |
| `tools/callback.py`、`tools/execution.py`、`tools/docker.py` | 回调身份、执行放置及可选容器后端 |
| `entrypoints/sessions.py` | 会话 HTTP 和事件流 |

```text
src/orbit/
├── __init__.py
├── __main__.py
├── agent/
│   ├── engine.py          # Agent 决策与执行循环
│   ├── context.py         # 工具调用的校验、预算与审计入口
│   ├── budget.py          # 分层预算计量
│   ├── memory.py          # 工作摘要、近期观察和证据视图
│   ├── recovery.py        # 恢复策略、缓存键和进展检测
│   └── finalizer.py       # 任务收尾与部分成果
├── llm/
│   ├── base.py            # Planner 接口与模型错误
│   ├── rules.py           # 规则路由
│   ├── openai.py          # OpenAI 兼容模型适配
│   └── parsing.py         # JSON / Miro XML 动作解析
├── tools/
│   ├── base.py            # Tool 契约与注册表
│   ├── cli.py             # 子进程执行后端
│   ├── mcp.py             # MCP 协议执行后端
│   └── builtin.py         # 内置原子能力
├── skills/
│   ├── models.py          # 文档 Skill 元数据与激活状态
│   ├── parser.py          # YAML frontmatter 解析
│   ├── catalog.py         # 有界发现与目录
│   ├── resources.py       # 相对资源读取
│   └── runtime.py         # 激活与受控脚本操作
├── workflows/
│   ├── base.py            # 固定 Python 流程契约
│   ├── registry.py        # 流程注册
│   └── builtins.py        # 内置固定业务流程
├── application/
│   ├── service.py         # 任务队列、Worker 和组件生命周期
│   └── factory.py         # 配置到组件的组装
├── storage/
│   └── sqlite.py          # 任务、轨迹和证据持久化
├── platform/
│   ├── environment.py     # 最小子进程环境与文件权限
│   ├── locking.py         # 跨平台排他文件锁
│   ├── processes.py       # 进程树启动、管道与取消清理
│   ├── windows_job.py     # Windows Job Object 内核适配
│   ├── windows_worker.py  # Job 绑定后才执行命令的可信启动器
│   └── docker.py          # 本机 Docker 端点与容器用户
├── domain/
│   ├── models.py          # 任务、动作、结果与报告契约
│   ├── ports.py           # TraceSink / EvidenceSink 接口
│   ├── reports.py         # 报告大小限制的纯规则
│   └── tokens.py          # token 估算的纯函数
├── security/
│   ├── auth.py            # 调用方认证
│   ├── policy.py          # 工具授权
│   ├── redaction.py       # 数据脱敏
│   └── exceptions.py      # 安全拒绝类型
├── config/
│   ├── models.py          # 配置 schema 与静态校验
│   ├── settings.py        # 配置加载、路径解析
│   └── environment.py     # 环境变量读取
└── entrypoints/
    ├── api.py             # FastAPI 组装与 HTTP 接口
    ├── middleware.py      # 请求大小与读取期限控制
    └── cli.py             # 命令行参数和服务启动
```

## 阅读顺序

先看 `domain/models.py` 了解输入输出，再从 `entrypoints/cli.py` 或 `entrypoints/api.py` 进入 `application/service.py`。任务被 Worker 领取后进入 `agent/engine.py`，通过 `llm/base.py` 的决策接口选择动作，再由 `agent/context.py` 调用具体工具。

要修改模型请求，阅读 `llm/openai.py`；要增加业务流程，增加一个包含 SKILL.md 的文档目录，或在 `workflows/` 注册固定流程；要添加执行后端，在 `tools/` 实现 Tool，再在 `application/factory.py` 组装。共享数据契约放在 `domain/`，配置变更放在 `config/`。

## 依赖方向

- domain 只包含模型、协议和纯规则，不依赖服务、执行器或持久化。
- config 基于 domain 定义配置，不启动运行时组件。
- llm 实现决策接口，不直接调用工具或写入数据库。
- agent 协调决策与执行，通过 domain 中的协议写入轨迹和证据。
- storage 实现持久化，复用 domain 的报告规则，不导入 Agent。
- platform 只管理操作系统资源，不依赖业务模块；tools 与 storage 通过它获取跨平台能力。
- application 组装组件并管理任务生命周期，entrypoints 把外部请求映射到应用服务。

SkillRuntime 和 Workflow 的执行上下文只作为类型引用，避免导入业务流程时启动 Agent 的依赖链。现有 agent、config、skills、security 包提供公开类导出；其他内部导入按新包路径定位。

## 测试组织

`tests/unit/` 按 agent、llm、tools、skills、config、security、domain、storage、platform 分组；`tests/integration/` 验证 API、MCP、任务生命周期和迁移；`tests/support/` 保存共享测试替身、轮询 helper 与独立 wheel 验证入口。根 conftest.py 提供每个测试独立的配置和上下文 fixture。

命令保持 `uv run orbit ...`，也支持 `uv run python -m orbit ...`。HTTP 路径、任务数据格式和 SQLite schema 保持原有契约。
