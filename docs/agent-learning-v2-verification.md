# V2 验证记录

日期：2026-12-17。对应范围：[Orbit V2：Agent 接入与 Skill 持续改进](agent-learning-v2.md)。使用说明见[个人工作台说明](personal-agent-quickstart.md)的 V2 章节。

## 验收要求与证据

| 要求 | 实现与验证依据 |
| --- | --- |
| 同一用户两个实例；重复配置不产生重复 Hook；保留用户配置；移除只清理 Orbit 条目 | `test_installation_registration_probe_and_unsupported_engine`、`test_hook_merge_preserves_user_config_and_is_idempotent`、`test_component_install_and_remove_preserve_user_hooks` |
| TRAE CLI（traex）引擎适配、Hook 路径与完整 trace/分发闭环 | `test_trae_cli_adapter_paths_capabilities_and_aliases`、`test_trae_cli_component_install_preserves_user_hooks`、`test_trae_cli_instance_trace_and_delivery_flow` |
| Codex CLI 引擎适配、Hook 路径、执行器 JSONL 解析与完整 trace/分发闭环 | `test_codex_cli_adapter_paths_capabilities_and_aliases`、`test_codex_cli_component_install_preserves_user_hooks`、`test_codex_cli_instance_trace_and_delivery_flow`、`test_codex_executor_parses_jsonl_events_and_passes_prompt_via_stdin`、`test_codex_cli_instance_can_claim_external_task` |
| 同一 Agent 并发任务与恢复会话正确关联，身份不能由模型文本或事件正文伪造 | `test_trace_identity_not_forgeable_and_sessions_linked`；跨实例凭据上传被拒绝，伪造身份字段被拒绝 |
| 断网、重传、乱序、组件重启不重复，缺口可识别；结束回执先到不掩盖未上传过程 | `test_local_queue_sequence_offline_restart_and_receipt`、`test_local_queue_buffer_limit_degrades_but_keeps_critical`、`test_component_hook_cli_buffers_offline_and_exits_zero`、`test_trace_gaps_dedup_out_of_order_receipt_first_and_restart`、`test_incomplete_timeout_settles_without_claiming_success` |
| 调用后缺少结果的写操作保持未知；补传不会重新执行业务写操作 | `test_missing_tool_result_stays_unknown_and_retry_has_no_side_effect` |
| 等待审批或员工结果时不因 Stop 错报完成；失败/取消保留经验；晚到反馈可追加处理 | `test_stop_waiting_not_completed_failure_cancel_and_late_feedback`、`test_component_stop_while_waiting_does_not_complete_run`、`test_candidate_merge_existing_evidence` |
| 学习可返回无需修改/证据不足，区分方法缺陷、临时故障与权限问题，学习自身不递归触发 | `test_learning_no_change_diagnosis_insufficient_and_no_recursion` |
| 候选展示原始证据、基础版本和差异；问题案例和独立典型案例通过验证 | `test_candidate_evidence_validation_independent_typical_and_baseline` |
| 符合自动策略可发布；验证失败、基础版本变化或权限/依赖变化不静默发布；缺少基线需用户核验 | `test_auto_publish_policy_and_blockers`、`test_release_pause_blocks_auto_publish_and_resume_distributes` |
| 实例 A 促成 Skill v2，实例 B 收到并实际使用 v2，trace 确认版本与验收结果 | `test_instance_a_contributes_v2_instance_b_installs_uses_and_accepts`（真实本地 HTTP 服务 + 两个接入组件） |
| 未安装、已撤销授权或其他用户不会收到资产；固定版本仅通知；离线恢复后补齐 | `test_component_fixed_notification_offline_catchup_and_revocation`、`test_cross_user_isolation_and_other_user_never_receives` |
| 更新和恢复旧内容都有发布记录；在途任务不混用版本；延迟旧分发不能覆盖新目标 | `test_release_rollback_pause_history_and_stale_delivery`、`test_component_defers_activation_during_inflight_run` |
| 页面分别展示候选、发布、送达、安装和实际使用状态，失败可定位并重试 | `test_management_pages_and_views_show_statuses`、`test_release_rollback_pause_history_and_stale_delivery`；五个管理页面路由与状态接口可用 |
| 导入已有本地 Skill；未纳管文件保持用户所有；不覆盖同名未纳管文件；本地修改冲突进入待处理 | `test_component_import_skill_and_unmanaged_and_local_edit_conflicts` |
| Orbit 自有运行终态与学习事件在同一事务提交 | `test_terminal_hook_failure_rolls_back_job_terminal_state`、`test_orbit_owned_run_terminal_writes_trace_and_outbox` |
| 效果评估使用未参与提炼任务，对比成功率、纠正、错误复用和成本 | `test_management_pages_and_views_show_statuses` 验证评估接口；`GET /v1/personal/skills/{id}/evaluation` 与 Skill 版本页展示 |

## 实际运行

- 全仓回归：424 项通过，1 项平台相关跳过。
- `ruff check .`、`ruff format --check .`、`mypy`、`node --check src/orbit/web/app.js` 通过。
- 新增 V2 专项测试位于 `tests/integration/test_agent_learning_v2.py`、`tests/unit/test_installation_component.py`、`tests/unit/test_learning_store.py`。
- `--start-worker` / `--start-sync` 通过守护进程启动常驻子进程，子进程异常退出后按 1 秒到 30 秒退避自动重启；`test_supervisor_restarts_child_with_backoff` 覆盖重启与退避逻辑。
- `orbit service install/status/uninstall` 支持 Windows 计划任务、macOS LaunchAgent 与 Linux systemd user 自启动；`test_installation_service.py` 覆盖三平台注册命令、配置文件和卸载流程。
- 接入实例卡片提供「激活 Worker」按钮，调用 `POST /v1/personal/installations/{id}/worker-command` 基于已上报的 profile 路径生成 `orbit supervise --detach` 启动命令，不重新下发 Token；`test_installation_worker_command_generates_supervised_restart_command` 覆盖 Windows 与 POSIX 路径。
- Codex CLI 0.172.0 已完成本地命令形态与 Hook 事件实测：正常回合触发 `SessionStart → UserPromptSubmit → Stop → SessionEnd`，`turn.failed` 仅触发 `SessionStart → UserPromptSubmit → SessionEnd`（无 `Stop`）；执行器通过本地假 Responses 服务验证了 JSONL 成功事件与 `agent_message` 解析。
- 完整闭环测试使用真实本地 HTTP 服务启动 `create_app`，两个 `InstallationComponent` 通过 Hook 事件上报、同步下载并安装 Skill，验证实例 A 经验发布 v2 后实例 B 新任务实际加载 v2 并验收。

## 当前边界

- 通过兼容性验收的引擎为 Claude Code、TRAE CLI（`trae-cli`，兼容 `traex`/`traecli` 别名）与 Codex CLI（`codex-cli`，兼容 `codex` 别名）；其他引擎登记会被拒绝，需按同一契约完成兼容性验证后再启用。
- Codex CLI 的用户 Hook 采用按哈希信任机制；`orbit work` 会自动传入 `--dangerously-bypass-hook-trust` 运行组件写入的 Hook，交互式会话首次使用前需在 Codex 中信任对应条目。Codex 的 Skill 通过提示注入加载，Hook 无法稳定观测实际加载，`used_skills` 可能保持未知；实测 `turn.failed` 只发 `SessionEnd` 不发 `Stop`，组件将缺少 `Stop` 的已开始回合判为失败。
- 外部 CLI 接入只配置 Hook 与受管 Skill 目录，不控制其 Shell、文件和凭据隔离；页面能力报告会明确区分可观察能力与已落实隔离能力。若引擎不支持并行会话 Skill 目录隔离，组件等待在途运行空闲后切换版本。
- 集中学习默认使用确定性规则引擎，也支持配置普通会话模型作为学习引擎；模型只产生候选建议，权限、验证、发布和分发仍由确定性代码执行。
- V1 个人助手主动派发外部引擎执行任务的调度入口已接入：Claude Code、TRAE CLI 与 Codex CLI 实例都可通过 `orbit work` 领取并执行远端任务，支持进度上报、租约保护和外部会话恢复。
- 不包含完整 Memory / Wiki、跨用户经验共享、Skill 市场与多部门组织调度，这些仍属于后续阶段。
