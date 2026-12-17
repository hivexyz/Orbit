# 个人 Agent MVP 验证记录

日期：2026-12-15。对应范围：[个人 Agent 团队 MVP](personal-agent-mvp.md)。启动和操作见[使用说明](personal-agent-quickstart.md)。

## 要求与证据

| 要求 | 实现与验证依据 |
| --- | --- |
| 页面配置个人、产品经理和研发 Agent | 管理 API 初始化三个角色；浏览器编辑后刷新，Skill 与 MCP 工具绑定保留 |
| Skill 注册、编辑、校验、启停和版本 | `test_skill_snapshot_and_edit_preserve_source_and_old_revision` 验证源目录和旧版本不变；实际浏览器完成注册 |
| MCP HTTP 连接、发现和人工权限确认 | `test_real_mcp_discovery_binding_and_execution` 使用官方 MCP 服务端执行真实加法；浏览器完成连接测试与只读权限确认 |
| 独立能力目录，空清单不继承 | `test_empty_employee_directory_and_skills_are_not_global`；`test_empty_capability_lists_do_not_inherit_and_bad_binding_rejected` |
| 猜测 Skill 名称不能越权加载 | `test_hidden_skill_cannot_be_loaded_by_guessing_name`，未加载正文且进入缺权处理 |
| 个人助手不拥有员工工具仍可派单 | 异步用例的个人和员工目录分开；通过管理配置验证明确委派对象 |
| 派单立即返回，后台工作不阻塞对话 | `test_async_employee_does_not_block_conversation_and_result_resumes_parent` 在员工阻塞时完成另一个对话 |
| PRD 依赖就绪后才启动研发 | `test_dependency_waits_and_passes_prd_output_to_developer`，研发收到前置产物 |
| 员工经个人助手请求另一员工协助 | `test_employee_requests_assistance_through_personal_agent` 验证四个关联任务的结果续接 |
| 重复请求和结果不会重复执行 | `test_concurrent_duplicate_submission_is_one_persistent_job`；`test_employee_result_delivery_is_idempotent` |
| 对话上下文衔接与幂等相容 | `test_personal_followup_includes_previous_result_without_breaking_retry` |
| 页面关闭后状态仍可读取 | 后台任务由服务端调度；浏览器重开显示真实模型已完成的员工结果，页面不持有执行生命周期 |
| 排队任务重启后恢复 | `test_persisted_queue_is_recovered_after_coordinator_restart` |
| 已完成结果保留，未知写入不重放 | `test_completed_results_survive_service_restart`；`test_interrupted_write_is_not_replayed_after_restart` 检查实际文件只写入一次 |
| 缺权提示与配置后续跑 | `test_permission_request_parks_and_new_config_resumes_same_job`，原任务 ID 保留且共享用量不重置 |
| 权限没有变化或等待过期不能续跑 | `test_permission_resume_requires_actual_change_and_original_deadline` |
| 禁用员工阻止后续执行 | `test_agent_disable_blocks_inflight_job` |
| 管理认证、跨用户隔离与跨站写入限制 | `test_management_auth_and_cross_origin_changes_are_rejected`；`test_asset_versions_owner_isolation_and_stale_update` |
| 手机宽度可用 | 390px 浏览器检查无横向溢出，桌面四个入口无页面脚本错误 |
| 已授权 Skill 先加载再执行，派单不传递上游授权状态 | `test_allowed_skill_loads_and_executes_with_isolated_task_inputs` 实际加载指南、运行 CSV 脚本、计算汇总；`test_delegation_does_not_propagate_parent_runtime_authority` 保留业务输入并过滤宿主状态字段 |
| 排队阶段撤权也不能启动模型 | `test_agent_revoked_while_queued_never_starts_model` 检查没有执行会话和模型调用 |

## 实际运行

使用本机 Ferry Responses 接口完成“个人助手派单给产品经理 → 产品经理产出待办页面 PRD → 个人助手核对并汇总”的真实模型流程，两个任务均完成。该试运行验证真实调用与续接，不代表对任意复杂任务的质量保证。

最终版本还完成“个人助手 → 指标分析员工 → 加载 metric-brief → 执行 read_metrics.py → metric_summary → 个人助手汇总”的真实模型链路，实际工具返回 3 条、总计 162、均值 54。服务端过滤上游传入的 `active_skills` 等运行时字段，员工按照自己的目录加载指南，避免把尚未加载误认为无权使用。

MCP 页面验证连接本机示例服务，发现 `add` 后由人确认只读属性，绑定到研发 Agent，页面刷新后绑定仍存在。MCP 集成测试核对真实返回值 `{total: 5}`。

页面验证截图与执行记录在本次任务的临时验证目录保存，未将本机依赖路径或浏览器安装加入运行依赖。

## 校验范围

最终工作区验证结果：

- 团队专项测试：36 项通过，覆盖配置管理、权限、实际 MCP、独立 Skill、依赖、异步求助与恢复。
- 全仓回归：325 项通过、1 项平台相关跳过；有一条依赖库的 TestClient 弃用提醒，不影响测试结果。
- `ruff check .`、`ruff format --check .`、`mypy` 和 `node --check src/orbit/web/app.js` 通过。
- `uv lock --check` 与 `uv build` 通过；0.3.0 wheel 包含工作台静态资源和团队运行模块，无需前端单独构建。
- 浏览器实操覆盖四个入口、Skill 注册编辑与启停、MCP 发现和确认、Agent 保存、真实异步结果与重开页面；390px 下无横向溢出，未捕获页面脚本异常。

本轮正式测试报告位于 `/tmp/unit_test/hivexyz/Orbit/ffd3475e-b4cf-486b-a577-557821f4bc43/artifact/test_report.json`；原始执行、浏览器截图及真实模型输出留在本轮临时验证目录。原有工作区的 Ferry/Responses 改动保留，本次在其基础上接入工作台，没有覆盖这些改动。

当前边界为可信本机单用户部署、Streamable HTTP MCP、受控本地 Skill 注册。分布式 Worker、跨组织授权、MCP stdio 和自动生成发布 Skill 不在本次 MVP 范围内。
