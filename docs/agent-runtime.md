# Agent 长任务执行与恢复

这次改进保留了 Agent、Skill、Tool 和 ExecutionContext 的职责边界，加入预算、上下文、收尾和恢复组件。MiroThinker 的长程循环与近期观察保留方式是设计参考；这里使用结构化工作摘要和证据归档，不复制模型推理文本。

## 分层预算

`runtime.budget` 独立配置 `max_turns`、`max_model_calls`、`max_tool_calls`、`max_recovery_attempts` 和 `max_total_tokens`。任务总时间仍由 `task_timeout_seconds` 控制。

默认配置允许 8 个执行动作、9 次模型请求、16 次实际工具调用、4 次错误恢复、累计 100000 token 和 120 秒。最后一次模型决策可以收尾；超过轮次后继续请求执行动作会被拒绝。Skill 内部每个工具、工具重试和证据读取都计入工具预算。规则路由不消耗模型请求预算。

旧配置中的 `max_steps` 继续生效：未提供 `runtime.budget` 时，映射为相同数量的执行轮次与工具调用，以及多一次模型请求。新旧预算同时存在时，以新配置为准。

模型请求前，预留保守估算的输入 token 和允许的最大输出 token。服务返回 usage 时用实际数值结算；失败请求或缺少 usage 时按预留值结算，并增加 estimated_calls。token 估算使用 UTF-8 字节数，包含完整提示词和消息封装，可能偏保守；它不是任意模型的精确分词计数。可扩展 Planner.input_estimate 接入对应分词器。

## 工作上下文与证据

`ContextManager` 维护完成步骤、待解决问题、近期观察和证据索引。发送给模型时为原始任务、系统提示和工具目录预留空间，再裁剪可丢弃的上下文视图。完整观察不会因模型窗口裁剪而丢失。

每次工具成功后，将脱敏后的完整 JSON 输出写入 evidence 表，返回 evidence_id。模型可以选择 `kind=evidence`，以 name 指定证据 ID，并用 offset、limit 分页读取；只能读取当前任务的证据。工作摘要只整理已执行动作，不自动断言网页内容已被验证。

HTTP 接口提供：

- `GET /v1/tasks/{id}/evidence`：证据目录，支持 after 和 limit。
- `GET /v1/tasks/{id}/evidence/{evidence_id}`：按字符分页读取归档输出。

接口继续校验任务所属调用方。单条证据受工具输出上限限制，分页查询会读取这条受限 JSON；数据量更大时可以把 EvidenceSink 换成对象存储。任务保留期到期时，证据与轨迹一起级联清理。

## 收尾与完成条件

TaskRecord 新增 report，不改变原 output 的成功结果格式。report 包含 completed、termination_reason、answer、completed_steps、completed_steps_total、evidence、unfinished 和 usage。展示摘要有大小上限，完整记录保留在证据与轨迹接口中。

正常完成、预算耗尽、超时、错误和取消分别报告原因。失败任务也保留已完成的工具步骤和证据，不把部分成果标记成任务完成。模型可以返回 `completed=false` 明确表示尚未完成。仍有未解决错误时，即使模型声称完成，也会返回 INCOMPLETE_TASK。

Workflow.validate_completion 默认检查输出 schema，固定业务流程可以增加完成条件。文档 Skill 通过模型遵循指令执行，激活本身不代表完成。指标示例检查来源是否与输入一致，以及汇总数值是否有限。泛化调研任务的事实正确性仍需要业务验收规则或人工反馈，系统不会仅凭摘要自动证明正确性。

## 恢复、重复与进展

恢复方向由错误码决定：参数或动作错误交给模型修正，临时传输故障在预算内重试，工具不可用时允许选择替代工具，权限与不可恢复业务错误停止执行。

成功的替代动作可通过 Action.resolves 明确列出解决的旧问题键，例如 `tool:old_query`。只有允许恢复的错误且替代动作实际成功时才清除；权限拒绝、业务拒绝和写副作用未知状态不能被模型声明消除。

只读幂等工具可配置 cache_ttl_seconds。命中缓存仍记录事件，但不增加实际工具调用次数；模型执行轮次继续计数。默认不缓存，避免实时查询返回旧数据。轮询工具可配置 allow_repeated_results，允许重复结果；总预算仍然有效。

相同动作和相同结果连续出现时，进展计数增加；达到 max_no_progress_turns 后收尾。该检测是输出层面的启发式，可用业务 Skill 的完成校验补充语义判断。

写工具不自动重试，同一任务中已经尝试的同名同参数写动作也不再执行。恢复不撤销任何外部副作用，原始 Trace 始终保留。

## 模型协议

默认继续使用 JSON Action，支持 Tool、Skill、证据读取和完成状态。可将 planner.action_format 改为 miro_xml：工具调用采用 XML 标签，server_name 为 orbit，tool_name 使用注册名称；最终回答支持 final_answer 标签和 Miro 原生的 `\boxed{}`，未完成时使用 incomplete_answer。XML 模式目前使用单工具动作。解析结果仍经过相同执行入口，不接受模型动态注册命令或绕过权限。

## 存储兼容与长任务配置

启动时把 v1 SQLite 账本迁移至 v2，只增加报告列和证据表，不删除已有任务、结果或幂等键。旧结束任务的 report 可为空。恢复运行中断的任务时，从归档与事件重建部分成果和最后已知用量，设置 usage_complete=false；缺失成本不会被假定为准确的零。运行中的外部操作继续视为结果未知，不自动重放。

`config/research.yaml` 提供 40 轮、48 次模型请求、80 次工具调用、1000000 token 和 900 秒的配置示例。它使用本地加法 MCP 作为接入占位；真实调研需要配置搜索、内容读取等工具以及模型凭据。
