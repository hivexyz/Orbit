# 个人 Agent 编排架构（团队任务）

个人工作台不是把聊天会话直接当作任务执行器。会话是一次尝试的交互轨迹，团队任务
是有生命周期、预算、结果物和交付语义的工作单元。TeamService 是编排器，模型只负责在
某个执行上下文里提出下一步动作。

## 分层与所有权

| 层 | 对象 | 负责 |
| --- | --- | --- |
| 工作单元 | `TeamJob` | 工作内容、派单关系、调度状态、尝试号、幂等 `work_key` |
| 结果物 | `ResultArtifact` | 结构化结果（completed / partial / failed / cancelled）、摘要、证据引用、未解决项 |
| 执行调用 | `ExecutionRequest` | 与引擎无关的任务输入：角色、职责、任务、上下文、工作目录、允许工具 |
| 执行器端口 | `ExecutionBackend` | `execute(request, on_event=...) -> ResultArtifact` |
| 观察面 | `ExecutionProgress`、`ExecutionCheckpoint` | 最新进度与有界的历史检查点，不保存思考原文 |
| 预算 | `TaskBudgetState` | 跨 turn 的失败计数与失败窗口起点 |
| 会话细节 | Harness session / turn | 单次尝试的模型、工具与审批轨迹 |

外部引擎（Claude Code、TRAE CLI、Codex CLI）实现 `ExecutionBackend`。它把引擎自身的结果格式
归一为 `ResultArtifact`，TeamService 不再拼引擎参数、不解析引擎专属 JSON。
TeamService 通过 `execution_backends: {engine -> ExecutionBackend}` 路由；网页工具
名称等引擎专属能力由 adapter 的 `web_tools` 提供，新增外部引擎只需注册适配器。
外部任务不通过服务器本机进程执行：TeamService 把 `ExecutionRequest` 留在队列中，
绑定的远端 `orbit work` worker 用实例凭据调用 claim 接口领取，拿到带 `lease_id`
的任务后在那台机器运行引擎；进度和最终结果都带回同一个 `lease_id`。服务器用租约
做 fencing，旧 worker 或过期结果不能覆盖新状态。内部 Harness 的 adapter 仍在迁移中，
当前仍由 TeamService 直接绑定 session。

## 状态语义

- `TeamJob.status` 是**调度状态**：queued / running / waiting / waiting_permission /
  completed / failed / cancelled。
- `TeamJob.artifact.status` 是**结果状态**，可以与调度状态不同。例如任务超时或熔断
  但已有草稿时为 `failed + artifact.partial`，界面显示“部分完成”。
- `notified` 是子任务结果是否已经交付父任务的**交付状态**；它不是成功状态。
- `progress` / `checkpoints` 是观察数据，不应决定任务是否成功。
- `lease_id` / `leased_at` 表示远端 worker 本次领取任务的租约；终态或重新领取后
  旧租约不能再上报进度或提交结果。

## 不变量

1. 会话与工作单元分离：一个根任务可以经历多个 turn、子任务和手动续跑，不把
   “会话结束”当作“任务完成”。
2. 模型只建议计划、调用工具或派单；预算、去重、超时、终态由编排器决定。
3. 父任务不读取无限历史。上下文由 `TeamContextBuilder` 从结构化任务记录构造，
   子任务结果以 `ResultArtifact` 摘要和元数据回流。
4. 同一根任务下，`(root, employee, normalized_text)` 生成 `work_key`；重复提交会
   复用活跃中的子任务，而不是再次派发。
5. 根任务的 120 秒是阶段预算：`waiting_for=employee` 期间暂停阶段计时，每次子任务
   结果送达父任务都会开启新阶段窗口与新的失败预算窗口；手动续跑会开启新尝试预算。
   外部 worker 领取任务后持有 `lease_id`，执行期间通过心跳和进度上报续租；只有租约
   长时间没有续期时才标记失联并提示结果未知。
6. `ResultArtifact.from_execution` 不允许把过期的旧输出包装成“完成”。超时、熔断后
   只能保留为 partial，并记录未解决原因。
7. 对可能产生副作用的外部任务不做自动重放。只有根外部任务在用户显式触发
   `resume_external` 时，才使用持久化的 `engine_session_id` 调用 `--resume`。
8. 执行事件的 `thinking` 只记录“思考中…”，检查点最多保留最近 32 条，避免观察数据
   变成第二份无限日志。

## 关键数据流

```text
用户请求
  -> TeamService.submit / delegate
  -> TeamJob (work_key, snapshot, stage budget)
  -> 选择执行路径
       internal: Harness session / turn
       external: ExecutionRequest -> ExecutionBackend.execute
  -> ExecutionProgress / ExecutionCheckpoint  (观察面，仅记录)
  -> ResultArtifact.from_execution / executor adapter
  -> TeamStore.deliver_result: artifact 元数据进入父任务输入
  -> 父任务新阶段、新预算窗口、新检查点 -> 继续或响应
```

## 恢复边界

- 外部执行中断后，`_recover_external` 不猜测结果是否已发生；任务标为失败，结果未知。
- `engine_session_id` 和最近检查点持久化在 TeamJob；任务详情页可以在核对后点击
  “从上次会话继续”，按引擎恢复上次会话（Claude Code 用 `--resume <session id>`，TRAE CLI 与 Codex CLI 用 `exec resume <thread id>`）。
- 检查点是进度轨迹，不是可独立重放的完整快照。自动恢复/自动重试仍需显式的幂等
  保证，当前故意不做。
- 内部会话的审批恢复走 `resume`，它保留原任务的真实截止时间并校验配置/权限是否
  实际发生了变化；与外部任务的手动会话续跑不是同一条路径。

## 仍待完成

- 内部 Harness 接入统一 `ExecutionBackend`；
- 更细的模型/工具/阶段预算与失败策略参数化（当前失败策略默认同类失败 3 次）；
- 可重放的检查点、自动恢复的幂等边界；
- 外部任务子任务的会话续跑与取消的语义收敛。
