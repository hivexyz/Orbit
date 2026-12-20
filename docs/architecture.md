# Orbit 执行架构与运维边界

个人工作台的团队任务、结果物、执行器端口和阶段预算见
[个人 Agent 编排架构](orchestration-architecture.md)。它与会话 Harness 共享存储和
权限边界，但把工作单元、单次尝试和结果交付分开建模。

## Python Harness 会话架构

0.3 的多轮会话从 `orbit.sdk.Harness` 或 `/v1/sessions` 进入。`SessionRuntime` 管理持久化工具队列与状态转换，`SessionDispatcher` 做权限、参数、版本和后端选择，`SessionStore` 把状态、历史、事件与收据原子提交。模型接口只生成动作，工具不拥有会话控制权。

```mermaid
flowchart TD
    SDK[Python SDK / Session HTTP] --> H[Harness 生命周期与执行槽]
    H --> R[SessionRuntime 会话循环]
    R --> M[SessionModel 原生工具调用 / SSE]
    R --> D[SessionDispatcher 权限与版本校验]
    R --> S[SessionStorage 协议]
    S --> DB[SessionStore 共享 SQLite 事务]
    D --> SK[标准 Skill 加载与资源校验]
    D --> T[CLI / MCP / Python 回调]
    D --> EX[计划 / 记忆 / 调度 / 子任务]
```

父子会话共享调用与输出预算，待审批和子任务等待会释放执行槽。started 提交后才运行工具，取消与恢复不重放未知动作。现有单任务 API 与 Workflow 使用下面的兼容路径，并与会话共享工具和执行并发。详细接口及实际隔离边界见 [Python Harness](python-harness.md)。

## 组件和依赖方向

```mermaid
flowchart TD
    API[FastAPI / CLI] --> Service[TaskService 生命周期]
    Service --> Store[TaskStore 持久化状态与事件]
    Service --> Agent[Agent 决策循环]
    Agent --> Planner[规则 / OpenAI Planner]
    Agent --> Skill[Skill 业务流程]
    Agent --> Context[ExecutionContext 统一调用入口]
    Skill --> Context
    Context --> Policy[调用方权限与输入 schema]
    Policy --> Tool[CLI / MCP / 内置工具]
    Context --> Store
```

`domain/models.py` 定义跨模块契约；`config/` 加载启动配置；`security/` 负责认证、权限与脱敏。编排器不创建子进程、不拼接命令、不处理数据库 SQL。工具不感知 HTTP 请求或任务存储。新增流程和执行后端保持局部修改。

所有任务输入来自 TaskRequest；所有可执行命令和端点来自受信任的部署配置。客户端和模型均不能动态注册工具，也不能提交权限标记覆盖服务端配置。

## 任务生命周期

```mermaid
stateDiagram-v2
    [*] --> pending: 提交事务
    pending --> running: Worker 原子领取
    pending --> cancelled: 用户取消
    running --> succeeded: 结果与结束事件原子提交
    running --> failed: 错误 / 超时 / 中断恢复
    running --> cancelled: 用户取消
```

`POST /v1/tasks` 在任务写入 SQLite 后返回 202，执行不依赖请求连接。后台 Worker 按创建时间领取任务，最大执行并发由配置限制。任务领取、完成、取消与对应事件在同一数据库事务中提交。

幂等键作用域为调用方；相同键与相同请求复用原任务，不同请求返回 409。没有幂等键的请求每次创建新任务。任务账本提供提交去重，不能保证外部写服务“恰好执行一次”。写工具禁止运行时自动重试；其业务幂等性应由目标服务实现。

取消先将账本状态变为 cancelled，再取消运行协程。执行器使用条件状态更新，避免完成与取消竞争覆盖终态。取消不撤销已发生的外部副作用。

服务关闭先停止领取新任务，等待运行任务至宽限期；超时后取消协程并清理 CLI 进程组。启动时，pending 继续执行，running 改为 EXECUTION_INTERRUPTED，结果视为未知，需要人工确认后另建任务。不能通过重启自动重放可能已提交的写操作。

## 决策和失败处理

显式指定 skill 或 tool 时直接选择对应流程。规则路由只接受唯一匹配，歧义或未匹配返回 PLANNING_ERROR。模型请求、执行轮次、工具调用、错误恢复和 token 使用独立预算，旧 max_steps 配置继续兼容。模型决策实现位于 llm/，编排循环位于 agent/engine.py；详细契约见 [长任务执行说明](agent-runtime.md)。

模型看到的目录已经根据调用方权限过滤，执行入口还会再次校验。Skill 提前检查依赖工具和输入 schema，内部每次调用继续经过统一校验。模型返回不存在的工具或错误参数时可以在预算内修正；没有执行成功证据的失败不能被最终回答直接改写成成功。

TaskService 限制整个任务的时间，Tool 限制单次调用时间。只有显式声明幂等、配置重试且返回 retryable 错误的只读工具才会重试，使用指数退避与抖动。外部进程非零退出码和业务错误默认不重试。

## CLI 与 MCP 边界

CLI 使用固定的绝对可执行文件和部署配置中的 argv 前缀，用户参数以独立 argv 传递，`shell=False`。参数不经过 shell，因此合法业务字符串中的分号等字符不会触发命令解释。字符串选项前缀和控制字符被拒绝；参数语义还必须由工具 schema 约束。

路径参数根据 workdir 解析真实路径，再检查允许根目录和禁止根目录。该检查覆盖路径穿越和检查时已存在的符号链接；不构成操作系统隔离，无法防御检查后恶意替换符号链接或受信任程序自行访问其他路径。对不可信 CLI，必须另接隔离执行器或将 CLI 部署在独立受限服务。

`readonly` 是运维对工具行为的声明，执行器通过调用方权限阻止 writable 工具，并不把任意可执行程序变为只读程序。工作目录限制同样不是文件系统沙箱。`network=deny` 在本地执行器中会启动失败，防止产生“声明了就生效”的错觉。

CLI stdout 和 stderr 在读取阶段共享字节预算，超过预算立即终止；超时和取消清理整个进程组，正常结束也清理遗留子进程。宿主环境只传入显式允许的变量，stdin 关闭。

MCP 使用官方 SDK 的 Streamable HTTP 传输，按调用创建并关闭会话。支持初始化、调用、结构化返回、isError 和协议错误处理。HTTP 读取阶段共享“输出上限 + 64 KiB 协议开销”的预算，预算耗尽直接取消调用，并在解码后再次校验工具输出。禁用压缩响应，防止解压膨胀。这个策略优先隔离异常；高频场景可以在工具工厂中替换成带重连和生命周期管理的会话池。

## 轨迹、凭据与数据保留

Trace 按任务序号排列，工具调用和返回共享 call_id，并记录 attempt、耗时与错误码。分页 JSON / JSONL API 使用序号游标。事件数、载荷大小和最终任务结果均设上限。反馈保存在独立表中，便于后续结果验收与评测。

凭据从环境变量读取。递归字段脱敏、已知凭据字面值替换和常见凭据文本模式用于工具结果、错误、轨迹与最终输出。发现任务输入中包含匹配凭据时拒绝提交，避免账本明文保存。模型上下文使用脱敏且限长的观察。

这些机制不等同于全量业务数据识别，不能保证未知个人信息被自动脱敏。账本包含业务输入和结果，生产环境应使用加密磁盘。数据库和锁文件设置为仅所属用户可读写。结束任务默认保留 30 天，后台分批级联删除对应轨迹和反馈；幂等键有效期与任务记录一致。Token 不记入访问日志；日志只记录任务 ID、事件类型和异常类型。

当前支持 v1 到 v2 的启动迁移，保留原任务、结果和幂等键，并增加报告列和证据表。恢复中断任务时汇总已归档结果及最后已知预算快照，不自动重放执行。维护时停止服务，备份 SQLite 主库和 WAL 的一致性快照；恢复后验证 readyz、任务状态数量和示例任务。

## 部署、容量和扩展

SQLite WAL + FULL 同步模式适用于单实例服务，进程锁防止多个实例并发执行恢复操作。默认 4 个执行 Worker、100 个待执行任务；待执行队列满时返回 429。HTTP 请求体、工具输出、模型响应、总步骤和执行时间都受到限制。

根文件系统只读、非 root、无新增权限和资源限制在 Compose 中提供。MCP 与模型服务的网络访问仍然开放；不包含浏览器自动化、容器内每任务隔离、用户注册、RBAC 后台或多租户 SaaS。

容量增长时优先采集队列等待时间、任务耗时、工具失败率与拒绝原因。多副本部署需要将 TaskStore 换成 PostgreSQL，增加领取租约、心跳、fencing token 和恢复策略；不能简单把 Uvicorn workers 改成多个。保留 ExecutionContext、Tool、Skill 与 Planner 接口，API 无需改动。

## 添加一个业务 Skill

1. 为原子能力编写 Tool 或配置 CLI / MCP，并给出严格输入 schema。
2. 实现 Workflow.run，声明 required_tools，内部通过 context.call_tool 调用。
3. 校验每个工具返回的业务格式，并在失败时返回稳定错误码。
4. 在 WorkflowRegistry 注册，或新增一个标准 SKILL.md 文档目录供模型激活。
5. 验证正常输出、失败传播、越权、参数错误、取消和 Trace 关联。

Skill 现在是标准文档指令包，Python 流程明确归为 Workflow。发现、激活和资源操作见 [Agent Skills 支持](agent-skills.md)，脚本继续使用统一工具入口。
