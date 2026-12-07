# 跨平台运行

Orbit 的 Python SDK、CLI、HTTP API 和 SQLite 账本支持 Windows、Linux 与 macOS。Python 要求 3.11+；Windows 使用支持 asyncio 子进程的默认 Proactor 事件循环。嵌入其他程序时，不要改用 Windows Selector 事件循环。

## 安装与启动

在项目根目录运行，下列命令适用于 Bash 和 PowerShell：

```text
uv sync --locked
uv run orbit skills list
uv run orbit run "查询 Python 版本" --workflow version_brief
uv run orbit serve
```

服务启动后通过 `http://127.0.0.1:8000/docs` 查看接口。Python SDK 示例：

```text
uv run python examples/harness_agent.py --config config/agent-skills.yaml
```

模型任务需要先配置模型服务地址和凭据。PowerShell：

```powershell
$env:ORBIT_MODEL_API_KEY = "模型服务密钥"
uv run python examples/harness_agent.py --config config/long-running.yaml
```

`config/long-running.yaml` 的活动时间预算为 4 小时；结束时机也受模型调用、工具调用与输出预算限制。模型与业务工具需要按实际部署配置。

PowerShell 7.3+ 可以把 JSON 作为单个参数传入：

```powershell
uv run orbit run "生成指标简报" --workflow metric_brief --inputs '{"path":"examples/data/metrics.csv"}'
```

旧版 Windows PowerShell 的原生命令参数转义行为不同；可以通过 SDK 或 `/docs` 提交同样的 JSON 对象。

## 系统资源适配

平台差异集中在 `src/orbit/platform/`，业务运行时继续调用统一接口：

| 资源 | Linux / macOS | Windows |
| --- | --- | --- |
| 数据库独占锁 | portalocker 使用系统文件锁 | portalocker 使用 Windows 文件锁 |
| CLI 进程树 | 独立进程组，终止整组 | Job Object，关闭句柄终止成员及后代 |
| 子进程环境 | 系统 PATH 与 UTF-8 配置 | SystemRoot、系统 PATH、TEMP/TMP 与 UTF-8 配置 |
| 文件权限 | 文件设置为 0600 | 继承父目录的 NTFS ACL |
| Docker 客户端 | 本机 Unix socket | 本机 named pipe |
| 容器用户 | 宿主 UID/GID，root 映射为 65534 | 65534:65534 |

SQLite 后端仍要求同一个数据库只有一个服务实例。第二实例立即失败；释放锁后可重新启动。锁文件持续保留，防止删除重建后出现两份互不排斥的锁。数据库应放在本地磁盘，不把网络共享目录的文件锁作为多副本协调机制。

Windows 的可信启动器先等待父进程握手；父进程把启动器绑定到启用 `KILL_ON_JOB_CLOSE` 的 Job 后，才允许实际工具启动。绑定失败直接拒绝执行。启动器以绝对文件路径和 Python `-I` 运行，工作目录不能替换它。工具取消、超时、输出超限和直接父进程提前退出都使用统一清理流程。Windows 宿主进程崩溃时，内核关闭 Job 句柄并终止成员。

Windows CLI 配置使用绝对 `.exe` 路径，或 `${PYTHON}` 加明确的脚本参数；不接受 `.bat` / `.cmd` 作为工具入口，因为它们可能隐式调用 shell。工具自身应支持所选操作系统；Unix 命令不会自动转换为 Windows 命令。Windows 启动器成功启动后，目标程序启动失败以退出码 127 报告，CLI 返回 `CLI_EXIT_ERROR`；启动器或 Job 创建失败返回 `CLI_START_FAILED`。

NTFS ACL 与 POSIX 的 0600 不是同一个权限模型。生产环境通过部署账户和数据目录 ACL 限制数据库与临时文件访问。

## Docker Desktop

Windows 的 Docker 后端要求 Docker Desktop 使用 **Linux containers**，并预先安装所配置的镜像。默认连接 `npipe:////./pipe/docker_engine`；可通过 `client_environment` 指定另一本机 named pipe。远程 TCP、SSH、远程 named pipe 和 Docker Context 均拒绝使用。

宿主挂载路径使用本机格式，容器内的 `/orbit/data/...`、`/tmp` 和 `/usr/bin/timeout` 始终是 Linux 路径。目录挂载继续受授权范围、禁止范围、符号链接与分隔符检查约束。无需 Docker 的运行使用默认 LocalExecutionBackend。

## 验证范围

CI 对 Windows、Linux、macOS 分别运行 Python 3.11 / 3.12 的 lint、格式、类型检查、完整测试和 wheel 构建，并在独立环境导入安装后的 wheel。Windows CI 包含真实 Job Object 测试和宿主进程崩溃后的后代回收测试。

本次本地验证环境为 macOS。Windows 分支的环境构建、端点校验、Job API 参数和启动握手可以在本机测试；真实 Windows 内核行为需由 Windows CI 或实机测试确认。Docker 命令生成与清理已测试，Docker Desktop 实际容器执行需有可用 daemon。

符号链接安全测试需要 Windows 开发者模式或账户的创建符号链接权限。CI 启用开发者模式；受限本机只对缺少该权限的符号链接测试标记跳过，路径穿越和普通资源读取继续执行。
