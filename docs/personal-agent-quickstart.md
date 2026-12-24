# 个人 Agent 工作台使用说明

工作台使用现有 Orbit HTTP 服务，同一进程提供对话、后台任务和管理页面。页面静态资源包含在 Python 包中，不需要单独安装 Node.js 或构建前端。

## 启动

在项目根目录安装依赖并启动：

```bash
uv sync --locked
uv run orbit --config config/agent-skills.yaml serve --host 127.0.0.1 --port 8000
```

启动前在项目根目录将 `.env.example` 复制为 `.env`，填写 `ORBIT_MODEL_BASE_URL`、`ORBIT_MODEL_NAME` 和 `ORBIT_MODEL_API_KEY`；`uv run orbit` 会自动读取，无需再改动 `config/agent-skills.yaml` 的模型地址。使用规则模式可以管理资产，但不能运行模型驱动的员工对话。

已有本机 Ferry 隧道时，可以使用工作区中的 Ferry 配置：

```bash
uv run orbit --config config/ferry.yaml serve --host 127.0.0.1 --port 8000
```

浏览器访问：

- 工作台：`http://127.0.0.1:8000/`
- Agent 配置：`http://127.0.0.1:8000/manage/agents`
- Skill 方法库：`http://127.0.0.1:8000/manage/skills`
- MCP 连接：`http://127.0.0.1:8000/manage/mcp`

首次打开默认是接入引导，不会自动创建内部员工。两条路按需选择：

- **只接入本地执行引擎**：进入「接入实例」，填写名称、**角色职责**（个人助理据此选人）、可选工作目录，选择 Claude Code、TRAE CLI 或 Codex CLI，可顺手勾选初始 Skill。提交会一步创建同名外部角色、登记实例并生成接入命令，不需要先到「Agent 团队」新建员工。接入后在实例卡片里直接勾选或取消 Skill：勾选会授权给绑定的 Agent 并以「跟随更新」安装到该实例，取消勾选会撤销授权并停止使用；工作目录也可在实例卡片里修改。也可以展开「复用已有 Agent」沿用已有角色和授权。
- **让 Orbit 托管个人助理和员工团队**：在首页点击「启用个人助理团队」。首次启用会建立个人助手、产品经理和研发工程师三个默认角色，员工 Skill 和工具清单初始为空。默认员工和已有的外部执行角色都会进入个人助手的可派单范围，之后可在「Agent 团队」的「可派单的员工」里调整。仅采集 Trace、不需要派单的用户不必启用这一层；隐藏的「Agent 团队」和「MCP 连接」入口在启用后出现。

### 个人助理派单给接入实例

接入并完成连通性验证后，外部角色会进入个人助手的可派单目录。个人助手根据角色名称和职责描述选择 `delegate_employee`；如果该角色绑定了已连接的 Claude Code、TRAE CLI 或 Codex CLI 实例，任务会在实例的工作目录里通过对应引擎的非交互模式执行，完成后把最终结果回传给个人助手继续汇总。一个角色有多个已连接实例时，当前选择排队/执行任务较少的实例。

实例卡片的「允许联网检索」开关默认关闭。勾选并保存后，只有该实例在后续派单时会被额外授予联网检索能力（Claude Code 为 `WebSearch` / `WebFetch`，TRAE CLI 与 Codex CLI 为 `web_search`）；不会放开其他工具，也不会影响其他实例。联网内容可能包含不可信指令，只建议给可信的调研任务开启。

远端派单需要目标机器同时运行 `orbit sync --watch` 和 `orbit work`；目前 **Claude Code**、**TRAE CLI** 与 **Codex CLI** 实例都支持领取并执行任务。worker 领取任务后获得 `lease_id`，执行期间定期发送心跳续租；父任务等待员工期间暂停阶段预算，只有租约长时间没有续期才标记结果未知并通知人工核对。MCP 目前只对 Orbit 托管员工生效，尚未同步到外部实例；外部引擎的模型、MCP 与系统工具权限仍由远端机器上的 Claude Code / TRAE CLI / Codex CLI 自己管理。服务端只保管任务和租约，worker 领取后在远端执行；服务重启不会直接判死仍持有租约的任务，但 worker 失联后会在租约超时后失败并进行人工核对，不会自动重放可能已产生外部副作用的操作。

## 配置员工能力

### Skill

在方法库点击“新增”，直接选择包含 `SKILL.md` 的本地 Skill 文件夹上传；文件夹内的 `scripts/`、`references/`、`assets/` 等资源会一起保存为独立版本，不执行脚本。上传限制为最多 128 个文件、总计 4 MiB，注册时会校验目录结构和 frontmatter。也可以继续通过 API 传入服务器本机目录路径。注册后可在页面编辑正文、校验保存、启用或停用。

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

编辑员工的名称、职责、Skill、本地工具、MCP 工具及操作审批方式。个人助手还可以选择允许派单的员工；接入实例自动创建的外部角色也在这里，名称和「一句话职责」就是个人助手选人的依据。外部角色的 Skill 授权也可在对应实例卡片中维护。

保存产生新版本，后续执行使用新配置。正在执行的任务保留固定版本；移除权限或停用能力会阻止新的受限调用，并将相关任务转为需要处理的状态。

## 异步任务与人工处理

在工作台按 Enter 发送需求，按 Shift + Enter 换行，也可以点击“发送需求”。使用中文输入法时，按回车确认候选词不会发送。对话支持 Markdown 列表、表格、代码块和链接。原始 HTML 按文本显示，图片只显示替代文字。

桌面端的对话和“后台工作”列表可分别滚动。窄屏下，任务列表位于对话下方。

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

### 接入 Claude Code、TRAE CLI（traex）或 Codex CLI 实例

1. 在“接入实例”页面填写名称、选择 Claude Code、TRAE CLI（`trae-cli`，兼容 `traex`/`traecli` 别名）或 Codex CLI（`codex-cli`，兼容 `codex` 别名），可直接勾选初始 Skill。提交后服务端会创建同名外部 Agent、绑定到新实例，并生成该实例的专属接入命令；无需提前新建 Agent。也可以展开「复用已有 Agent」选择已有角色。明文凭据只在创建响应中返回，组件保存后用于持续认证，并非使用一次就失效的配对码。
2. 在目标机器执行命令（也可运行 `orbit install --help` 查看参数）：

```bash
# Claude Code
orbit install \
  --profile ~/.orbit-install/profile.json \
  --server http://127.0.0.1:8000 \
  --token <页面生成的凭据> \
  --installation-id <实例 ID> \
  --engine claude-code \
  --config-dir ~/.claude \
  --skill-dir ~/.claude/skills \
  --state-dir ~/.orbit-install \
  --engine-version <Claude Code 版本> \
  --start-worker \
  --start-sync

# TRAE CLI / traex
orbit install \
  --profile ~/.orbit-install/trae-profile.json \
  --server http://127.0.0.1:8000 \
  --token <页面生成的凭据> \
  --installation-id <实例 ID> \
  --engine trae-cli \
  --config-dir ~/.trae \
  --skill-dir ~/.trae/skills \
  --state-dir ~/.orbit-install \
  --engine-version <TRAE CLI 版本> \
  --start-worker \
  --start-sync

# Codex CLI
orbit install \
  --profile ~/.orbit-install/codex-profile.json \
  --server http://127.0.0.1:8000 \
  --token <页面生成的凭据> \
  --installation-id <实例 ID> \
  --engine codex-cli \
  --config-dir ~/.codex \
  --skill-dir ~/.agents/skills \
  --state-dir ~/.orbit-install \
  --engine-version <Codex CLI 版本> \
  --start-worker \
  --start-sync
```

安装会合并引擎的 Orbit 自有 Hook 条目（Claude Code 为 `~/.claude/settings.json`，TRAE CLI 为 `~/.trae/cli/hooks.json`，Codex CLI 为 `~/.codex/hooks.json`），改动前备份原配置到状态目录，保留用户已有配置；重复执行不会产生重复 Hook。Codex 的用户级 Skill 目录为 `~/.agents/skills`，且 Codex 对用户 Hook 采用按哈希信任机制：`orbit work` 会自动传入 `--dangerously-bypass-hook-trust` 运行组件刚写入的 Hook，交互式 Codex 会话首次使用前需在 Codex 的 `/hooks`（或桌面端 Settings > Hooks）中信任 Orbit 条目。随后组件执行无业务副作用的连通性检查，未验证前页面不会显示已连接。`--start-worker` 会在探活通过后后台启动 `orbit work`，`--start-sync` 会同时启动 `orbit sync --watch`；两者现在由守护进程托管，子进程异常退出后会按 1 秒到 30 秒的退避间隔自动重启。PID 和日志保存在 `--state-dir` 下：`worker.pid`/`sync.pid` 是守护进程 PID，`worker.child.pid`/`sync.child.pid` 是当前子进程 PID，日志仍为 `worker.log`/`sync.log`。重复执行不会重复启动存活进程。需要跟随系统重启自动拉起时，执行下文的 `orbit service install` 注册系统自启服务。

需要手动以守护方式运行已有 profile 时，可以使用（`--detach` 会转入后台并立即返回）：

```bash
orbit supervise --detach --profile ~/.orbit-install/profile.json --name worker --state-dir ~/.orbit-install -- work
orbit supervise --detach --profile ~/.orbit-install/profile.json --name sync --state-dir ~/.orbit-install -- sync --watch
```

实例卡片右上角提供「激活 Worker」按钮：worker 断开或停止后点击即可生成基于该实例现有 profile 的启动命令（带 `orbit supervise --detach` 自动重启），同时给出旧版 `orbit work` 兼容命令和 `orbit service install` 登录自启动命令；该操作不会重新下发实例 Token。

### 跟随 Windows / macOS / Linux 重启自动启动

使用已有 profile 注册系统自启服务，默认同时注册 `worker` 和 `sync`：

```bash
orbit service install --profile ~/.orbit-install/profile.json
orbit service status --profile ~/.orbit-install/profile.json
orbit service uninstall --profile ~/.orbit-install/profile.json
```

也可以只注册其中一个角色：

```bash
orbit service install --profile ~/.orbit-install/profile.json --role worker
```

不同系统的注册方式：

- **Windows**：创建当前用户登录触发的计划任务 `Orbit-<installation_id>-<worker|sync>`，并在 `--state-dir` 生成 `<role>.service.cmd` 启动脚本；登录后自动运行。
- **macOS**：在 `~/Library/LaunchAgents/com.orbit.agent.<installation_id>.<role>.plist` 写入 LaunchAgent，`RunAtLoad` + `KeepAlive`；登录后自动运行。
- **Linux**：在 `~/.config/systemd/user/orbit-agent-<installation_id>-<role>.service` 写入 systemd user 服务并执行 `systemctl --user enable --now`；同时尽力执行 `loginctl enable-linger <当前用户>`，使服务可在未登录时随系统启动。若机器没有 systemd user 会话，命令会明确报错。

系统自启服务运行的是 `orbit supervise`，因此进程异常退出会继续自动重启；执行 `orbit service uninstall` 会移除系统自启配置，不会删除 profile、状态目录或日志。

组件常用命令：

```bash
orbit status --profile ~/.orbit-install/profile.json
orbit sync --profile ~/.orbit-install/profile.json --watch
orbit work --profile ~/.orbit-install/profile.json
orbit import-skill --profile ~/.orbit-install/profile.json --path /path/to/my-skill
orbit remove --profile ~/.orbit-install/profile.json
```

`remove` 只移除 Orbit 自有 Hook 条目并保留用户配置。Hook 在断网时先把事件落本地队列，关键事件会立即尝试发送；同步进程负责批量重传、拉取受管 Skill 与回报安装/使用状态。`orbit work` 是远端任务 worker：它用本实例凭据向 Orbit 领取任务，在**当前机器**运行对应执行引擎（Claude Code、TRAE CLI 或 Codex CLI），并把进度、结果和引擎会话 ID 回传；服务进程不会在服务器上启动外部引擎。worker 与 `sync --watch` 是两个常驻进程，需要分别托管；通过 `orbit install --start-worker --start-sync` 或 `orbit supervise` 启动时，子进程异常退出会自动重启。

`orbit-install` 仍作为兼容别名保留，旧命令和已经写入的 Hook 不受影响。旧的接入命令与新命令等价，例如 `orbit-install status ...` 等同于 `orbit status ...`。

### 安装为独立的 pip 包

需要把接入组件和 CLI 带到另一台机器时，可以只分发构建好的 wheel：

```powershell
uv build
```

然后把 `dist\orbit_agent-0.4.0-py3-none-any.whl` 复制到目标机器，使用 Python 3.11+ 安装：

```powershell
python -m pip install orbit_agent-0.4.0-py3-none-any.whl
orbit --help
orbit install --help
```

安装后直接使用 `orbit` 一套命令即可，不需要原始仓库目录或 `uv`。如果该机器已有项目虚拟环境，也可以在该环境中运行 `uv run orbit install ...`。发布到包索引后可改为常规的 `pip install orbit-agent`。

### 两台机器 A / B 如何注册

当前注册单位是 **Agent 接入实例**（`AgentInstallation`），没有独立的机器注册或设备配对流程。机器名用于实例命名，身份由服务端分配的实例 ID 和专属凭据确定；不使用 IP、主机名或模型名称作为唯一身份。

```text
机器 A：Agent 引擎 + 接入组件 ──主动上报 / 同步──┐
                                               ├── 同一个 Orbit 服务
机器 B：Agent 引擎 + 接入组件 ──主动上报 / 同步──┘
```

**先准备公共服务地址。** Orbit 可以部署在 A、B 或第三台机器上，只需一个服务。两台机器上的接入组件都必须能访问同一地址，例如 `https://orbit.example.com`（示例）。`127.0.0.1` 表示各自的本机，B 不能用它连接部署在 A 上的 Orbit。CLI 监听非本机地址前要求启用认证；管理账号还需 `manage_team: true`，参照上方“访问与数据位置”。跨机器使用应通过 HTTPS 或受保护的网络连接传输凭据。

**分别登记和安装：**

1. 在 A、B 各自安装当前 Orbit 的 pip 包或分发 wheel，确保能运行 `orbit`。两台机器不需要各启动一份 Orbit 服务。
2. 用同一个 Orbit 管理账号打开 `/manage/installations`，分别创建实例 `A-研发` 和 `B-研发`。两者可以绑定同一个逻辑 Agent，也可以绑定同一用户下的不同 Agent。
3. 在 A 上执行 A 实例的命令，在 B 上执行 B 实例的命令。每个实例使用自己的 ID 和凭据，不复制另一台机器的 profile。检查 `--server` 是双方可达的服务地址；页面命令使用当前请求地址生成，从 localhost 打开页面时需要替换该参数。
4. 安装组件保存本地 profile、合并 Hook 并执行连通性检查；检查成功后实例才显示为已连接。管理端 API 为 `POST /v1/personal/installations`，组件凭自己的凭据调用 `/v1/installations/{installation_id}/probe`，不需要管理账号凭据。
5. 各自运行 `orbit sync --profile <该实例的配置路径> --watch`，并在希望执行任务的机器上另行运行 `orbit work --profile <该实例的配置路径>`；推荐直接用 `orbit supervise` 或安装时的 `--start-worker --start-sync` 启动，以便子进程退出后自动重启。这些命令不会自动注册为操作系统开机自启；机器重启后需要由目标机器的系统服务或计划任务拉起。
6. 在页面分别绑定获准使用的 Skill 和更新策略。两个实例跟随同一 Skill 的发布后，A 的执行经验可以形成新版，B 在同步及后续任务中使用新版。

| 身份 | A / B 示例 | 用途 |
| --- | --- | --- |
| `owner` | 同一 Orbit 用户 | 确定管理、学习和资产范围 |
| `agent_id` | 可同为研发角色，也可不同 | 确定角色及 Skill 授权 |
| `installation_id` | A、B 各自一个 | 区分环境、上报身份和分发目标 |
| `run_id` | 每次执行各自生成 | 区分并发任务及其 trace |

一台机器可配置多个实例，但各实例必须有独立的 profile 和状态目录。同一种引擎的多个角色还应使用能被该引擎实际隔离的配置和 Skill 发现范围；把两个实例都挂到同一个全局 Hook 配置，不会自动按角色区分会话。当前组件按实例运行，尚无“机器注册一次、自动管理全部本地 Agent”的设备管理层。

A、B 都是主动连接 Orbit，不需要相互连通，也不需要为接入组件开放入站端口。当前注册支持 Claude Code、TRAE CLI 与 Codex CLI。接入获得 trace 采集和 Skill 同步能力；运行了 `orbit work` 且已连接的 **Claude Code**、**TRAE CLI** 与 **Codex CLI** 实例都可以领取并执行远端任务。

### 纳入与分发 Skill

在“接入实例”页面为实例绑定已授权给该 Agent 的 Skill，并选择“跟随更新”或“固定版本”。固定版本只接收可用更新通知，不会被强制覆盖；离线实例恢复后向当前目标版本收敛。禁用 Skill 或撤销 Agent 授权后停止下载与新任务加载，组件同步时清理受管目录，固定版本不能绕过撤销。

已有本地 Skill 可先用 `import-skill` 导入 Orbit，未纳管文件保持用户所有；安装受管文件不会覆盖同名未纳管目录，本地修改冲突会进入待处理。

### 学习、发布与恢复

任务终态回执到达且 trace 完整后，Orbit 按用户、Skill 版本和适用环境筛选信号；用户纠正、重复故障或已验证替代方法会触发集中学习，无信号只归档。学习任务使用独立后台循环与额度，不占用前台员工执行槽；学习、验证自身运行标记独立来源，不会递归触发自动学习。

候选保存基础版本、差异、来源证据和验证结果，必须通过问题案例与未参与提炼的典型案例检查。发布策略支持人工审核（`review`）和验证通过自动发布（`auto_validated`）；脚本、新工具依赖、权限变化、缺少基线或验证失败进入待处理。基础版本变化时保留候选并重新合并。发布生成不可变版本与整包哈希；恢复旧内容创建新的发布记录并保留原因和历史顺序。

V2 数据保存在原 `runtime.database` 追加 `.personal.sqlite3` 的账本中，发布包与候选验证快照位于追加 `.learning` 的目录；接入组件本地队列、Hook 备份和受管版本位于 `--state-dir` 指定目录。
