# 个人 Agent 工作台使用说明

工作台使用现有 Orbit HTTP 服务，同一进程提供对话、后台任务和管理页面。页面静态资源包含在 Python 包中，不需要单独安装 Node.js 或构建前端。

## 启动

在项目根目录安装依赖并启动：

```bash
uv sync --locked
uv run orbit --config config/agent-skills.yaml serve --host 127.0.0.1 --port 8000
```

启动前配置 `config/agent-skills.yaml` 中的模型地址、模型名称和对应的 API Key 环境变量。模型设置沿用现有 Orbit 配置；使用规则模式可以管理资产，但不能运行模型驱动的员工对话。

已有本机 Ferry 隧道时，可以使用工作区中的 Ferry 配置：

```bash
uv run orbit --config config/ferry.yaml serve --host 127.0.0.1 --port 8000
```

浏览器访问：

- 工作台：`http://127.0.0.1:8000/`
- Agent 配置：`http://127.0.0.1:8000/manage/agents`
- Skill 方法库：`http://127.0.0.1:8000/manage/skills`
- MCP 连接：`http://127.0.0.1:8000/manage/mcp`

首次打开时建立个人助手、产品经理和研发工程师三个默认角色。员工的 Skill 和工具清单初始为空；个人助手只获得向这两个员工派单的能力。

## 配置员工能力

### Skill

在方法库填入包含 `SKILL.md` 的本机目录并注册。注册会验证目录并保存独立版本，不执行脚本，也不修改源目录。可在页面编辑正文、校验保存、启用或停用。

随后在 Agent 配置页勾选需要的 Skill。带脚本的 Skill 仍需宿主已有的受控工具绑定；仅勾选 Skill 不授予脚本或工具执行权限。

### MCP

添加连接名称、Streamable HTTP 地址和可选的凭据环境变量名。凭据值应设置在运行 Orbit 的环境中，页面只维护变量引用。

保存后点击“测试连接并刷新工具”。发现工具后，由人确认每项工具是只读还是写操作，再到 Agent 配置页勾选具体工具。新发现的工具不会自动授予任何员工。

可使用仓库示例验证：

```bash
uv run python examples/mcp_server.py
```

在页面添加地址 `http://127.0.0.1:8001/mcp`，测试后将 `add` 确认为只读，再绑定给员工。

### Agent

编辑员工的名称、职责、Skill、本地工具、MCP 工具及操作审批方式。个人助手还可以选择允许派单的员工。

保存产生新版本，后续执行使用新配置。正在执行的任务保留固定版本；移除权限或停用能力会阻止新的受限调用，并将相关任务转为需要处理的状态。

## 异步任务与人工处理

发送需求后立即返回接收回执。个人助手可以安排后台员工，同时继续接收新对话；没有依赖的工作在配置的并发额度内执行，有依赖的工作等待前置结果。

员工需要其他员工协助时，由个人助手协调。结果带着任务关联返回，续接正确的原任务，重复事件不会重新派单。

工作台保留近期对话摘要与结果作为下一次需求的上下文。每项后台工作拥有独立会话，共享该根任务的调用和输出预算。

任务卡片显示排队、执行、等待、完成、失败或取消。点击任务可以查看结果、用量和执行记录：

- 提问：输入回复后继续原会话。
- 写操作审批：核对参数后允许本次或拒绝。
- 缺少能力：进入对应员工配置，由有管理权的人保存授权；返回任务点击“已处理，重新检查并继续”。
- 取消：停止该任务及其未完成子任务，已经发生的外部操作不会被自动回滚。

续跑会重新核对权限、原任务期限、剩余预算和此前执行结果。授权没有实际变化时不能反复续跑；此前存在结果未知的写操作时，需要先核对原系统。

## 访问与数据位置

默认关闭认证的配置只接受本机访问，适用于可信的单用户环境。若启用 Bearer 认证，个人团队管理账号需要显式配置 `manage_team: true`：

```yaml
auth:
  enabled: true
  credentials:
    - name: owner
      token_env: ORBIT_WEB_TOKEN
      manage_team: true
      allowed_tools: ["*"]
      allowed_skills: ["*"]
      allow_writes: true
```

页面使用当前浏览器会话保存的访问凭据；管理 API 不作为员工工具开放。Agent 的独立能力清单继续限制模型实际可见和可调用的内容。

个人工作台在原 `runtime.database` 路径后追加 `.personal.sqlite3` 保存管理资产、派单、会话、事件和历史版本；Skill 快照位于该路径追加 `.team` 的目录。原 CLI 与 `/v1/tasks` 账本继续保留。

关闭浏览器不取消后台任务。服务进程停止会中断实际执行；重启恢复已接收的排队工作，已完成结果保留，已开始但结果未知的外部操作不会自动重放。

## 验证

```bash
uv run pytest -q
uv run ruff check .
uv run ruff format --check .
uv run mypy
uv build
```

重点行为测试在 `tests/integration/test_team_assets.py` 与 `tests/integration/test_team_runtime.py`，覆盖配置隔离、版本、异步协作、真实 MCP、人工交互、授权续跑、预算与恢复。

## V2：Agent 接入与 Skill 持续改进

V2 在个人工作台基础上增加外部执行环境接入、trace 采集、集中学习、Skill 验证发布与分发。页面入口：

- 接入实例：`http://127.0.0.1:8000/manage/installations`
- 任务 Trace：`http://127.0.0.1:8000/manage/traces`
- 学习与候选：`http://127.0.0.1:8000/manage/learning`
- Skill 版本：`http://127.0.0.1:8000/manage/releases`
- 安装与分发：`http://127.0.0.1:8000/manage/deliveries`

### 接入 Claude Code 或 TRAE CLI（traex）实例

1. 在“接入实例”页面登记实例并绑定一个 Agent，选择 Claude Code 或 TRAE CLI（`trae-cli`，兼容 `traex`/`traecli` 别名），页面生成该实例的专属接入命令。明文凭据只在创建响应中返回，组件保存后用于持续认证，并非使用一次就失效的配对码。
2. 在目标机器执行命令（也可运行 `orbit-install install --help` 查看参数）：

```bash
# Claude Code
orbit-install install \
  --profile ~/.orbit-install/profile.json \
  --server http://127.0.0.1:8000 \
  --token <页面生成的凭据> \
  --installation-id <实例 ID> \
  --engine claude-code \
  --config-dir ~/.claude \
  --skill-dir ~/.claude/skills \
  --state-dir ~/.orbit-install \
  --engine-version <Claude Code 版本>

# TRAE CLI / traex
orbit-install install \
  --profile ~/.orbit-install/trae-profile.json \
  --server http://127.0.0.1:8000 \
  --token <页面生成的凭据> \
  --installation-id <实例 ID> \
  --engine trae-cli \
  --config-dir ~/.trae \
  --skill-dir ~/.trae/skills \
  --state-dir ~/.orbit-install \
  --engine-version <TRAE CLI 版本>
```

安装会合并引擎的 Orbit 自有 Hook 条目（Claude Code 为 `~/.claude/settings.json`，TRAE CLI 为 `~/.trae/cli/hooks.json`），改动前备份原配置到状态目录，保留用户已有配置；重复执行不会产生重复 Hook。随后组件执行无业务副作用的连通性检查，未验证前页面不会显示已连接。

组件常用命令：

```bash
orbit-install status --profile ~/.orbit-install/profile.json
orbit-install sync --profile ~/.orbit-install/profile.json --watch
orbit-install import-skill --profile ~/.orbit-install/profile.json --path /path/to/my-skill
orbit-install remove --profile ~/.orbit-install/profile.json
```

`remove` 只移除 Orbit 自有 Hook 条目并保留用户配置。Hook 在断网时先把事件落本地队列，关键事件会立即尝试发送；同步进程负责批量重传、拉取受管 Skill 与回报安装/使用状态。外部 CLI 只配置 Hook 和受管 Skill 目录，不控制系统 Shell 与宿主权限，页面会区分可观察能力与已隔离能力。

### 两台机器 A / B 如何注册

当前注册单位是 **Agent 接入实例**（`AgentInstallation`），没有独立的机器注册或设备配对流程。机器名用于实例命名，身份由服务端分配的实例 ID 和专属凭据确定；不使用 IP、主机名或模型名称作为唯一身份。

```text
机器 A：Agent 引擎 + 接入组件 ──主动上报 / 同步──┐
                                               ├── 同一个 Orbit 服务
机器 B：Agent 引擎 + 接入组件 ──主动上报 / 同步──┘
```

**先准备公共服务地址。** Orbit 可以部署在 A、B 或第三台机器上，只需一个服务。两台机器上的接入组件都必须能访问同一地址，例如 `https://orbit.example.com`（示例）。`127.0.0.1` 表示各自的本机，B 不能用它连接部署在 A 上的 Orbit。CLI 监听非本机地址前要求启用认证；管理账号还需 `manage_team: true`，参照上方“访问与数据位置”。跨机器使用应通过 HTTPS 或受保护的网络连接传输凭据。

**分别登记和安装：**

1. 在 A、B 各自安装包含接入组件的当前 Orbit 代码或构建包，确保能运行 `orbit-install`。两台机器不需要各启动一份 Orbit 服务。
2. 用同一个 Orbit 管理账号打开 `/manage/installations`，分别创建实例 `A-研发` 和 `B-研发`。两者可以绑定同一个逻辑 Agent，也可以绑定同一用户下的不同 Agent。
3. 在 A 上执行 A 实例的命令，在 B 上执行 B 实例的命令。每个实例使用自己的 ID 和凭据，不复制另一台机器的 profile。检查 `--server` 是双方可达的服务地址；页面命令使用当前请求地址生成，从 localhost 打开页面时需要替换该参数。
4. 安装组件保存本地 profile、合并 Hook 并执行连通性检查；检查成功后实例才显示为已连接。管理端 API 为 `POST /v1/personal/installations`，组件凭自己的凭据调用 `/v1/installations/{installation_id}/probe`，不需要管理账号凭据。
5. 各自运行 `orbit-install sync --profile <该实例的配置路径> --watch`。该命令持续同步，但不会自动注册为操作系统后台服务；需要常驻时由目标机器的进程管理方式托管。
6. 在页面分别绑定获准使用的 Skill 和更新策略。两个实例跟随同一 Skill 的发布后，A 的执行经验可以形成新版，B 在同步及后续任务中使用新版。

| 身份 | A / B 示例 | 用途 |
| --- | --- | --- |
| `owner` | 同一 Orbit 用户 | 确定管理、学习和资产范围 |
| `agent_id` | 可同为研发角色，也可不同 | 确定角色及 Skill 授权 |
| `installation_id` | A、B 各自一个 | 区分环境、上报身份和分发目标 |
| `run_id` | 每次执行各自生成 | 区分并发任务及其 trace |

一台机器可配置多个实例，但各实例必须有独立的 profile 和状态目录。同一种引擎的多个角色还应使用能被该引擎实际隔离的配置和 Skill 发现范围；把两个实例都挂到同一个全局 Hook 配置，不会自动按角色区分会话。当前组件按实例运行，尚无“机器注册一次、自动管理全部本地 Agent”的设备管理层。

A、B 都是主动连接 Orbit，不需要相互连通，也不需要为接入组件开放入站端口。当前注册支持 Claude Code 和 TRAE CLI；Codex 尚未在实现的支持列表中。接入获得的是 trace 采集与 Skill 同步能力，个人助手主动派发任务到外部引擎仍是后续调度接入工作。

### 纳入与分发 Skill

在“接入实例”页面为实例绑定已授权给该 Agent 的 Skill，并选择“跟随更新”或“固定版本”。固定版本只接收可用更新通知，不会被强制覆盖；离线实例恢复后向当前目标版本收敛。禁用 Skill 或撤销 Agent 授权后停止下载与新任务加载，组件同步时清理受管目录，固定版本不能绕过撤销。

已有本地 Skill 可先用 `import-skill` 导入 Orbit，未纳管文件保持用户所有；安装受管文件不会覆盖同名未纳管目录，本地修改冲突会进入待处理。

### 学习、发布与恢复

任务终态回执到达且 trace 完整后，Orbit 按用户、Skill 版本和适用环境筛选信号；用户纠正、重复故障或已验证替代方法会触发集中学习，无信号只归档。学习任务使用独立后台循环与额度，不占用前台员工执行槽；学习、验证自身运行标记独立来源，不会递归触发自动学习。

候选保存基础版本、差异、来源证据和验证结果，必须通过问题案例与未参与提炼的典型案例检查。发布策略支持人工审核（`review`）和验证通过自动发布（`auto_validated`）；脚本、新工具依赖、权限变化、缺少基线或验证失败进入待处理。基础版本变化时保留候选并重新合并。发布生成不可变版本与整包哈希；恢复旧内容创建新的发布记录并保留原因和历史顺序。

V2 数据保存在原 `runtime.database` 追加 `.personal.sqlite3` 的账本中，发布包与候选验证快照位于追加 `.learning` 的目录；接入组件本地队列、Hook 备份和受管版本位于 `--state-dir` 指定目录。
