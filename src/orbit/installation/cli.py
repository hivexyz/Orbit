"""接入组件命令行：安装 Hook、Hook 回调、同步与导入本地 Skill。"""

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

from orbit.installation.component import InstallationComponent
from orbit.installation.daemon import run_supervisor, start_background
from orbit.installation.service import (
    install_services,
    resolve_roles,
    service_status,
    uninstall_services,
)


def _log_error(profile_path: Path, message: str) -> None:
    try:
        profile = json.loads(profile_path.read_text(encoding="utf-8"))
        state_dir = Path(str(profile.get("state_dir") or profile_path.parent))
        state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        with (state_dir / "hook-errors.log").open("a", encoding="utf-8") as stream:
            stream.write(message.replace("\n", " ")[:2000] + "\n")
    except Exception:
        pass


def _print(value: Any) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2))


INSTALLATION_COMMANDS = frozenset(
    {"install", "hook", "sync", "work", "supervise", "service", "status", "import-skill", "remove"}
)


def add_installation_commands(subparsers: Any) -> None:
    install = subparsers.add_parser("install", help="配置 Hook 并执行连通性检查")
    install.add_argument("--profile", required=True)
    install.add_argument("--server", required=True)
    install.add_argument("--token", required=True)
    install.add_argument("--installation-id", required=True)
    install.add_argument(
        "--engine",
        default="claude-code",
        help="执行引擎：claude-code、trae-cli（兼容 traex/traecli）或 codex-cli（兼容 codex）",
    )
    install.add_argument("--config-dir", required=True)
    install.add_argument("--skill-dir")
    install.add_argument("--state-dir", required=True)
    install.add_argument("--engine-version")
    install.add_argument(
        "--start-worker",
        action="store_true",
        help="安装成功后后台启动 orbit work",
    )
    install.add_argument(
        "--start-sync",
        action="store_true",
        help="安装成功后后台启动 orbit sync --watch",
    )

    hook = subparsers.add_parser("hook", help="引擎 Hook 回调入口")
    hook.add_argument("--profile", required=True)
    hook.add_argument("--event", required=True)
    hook.add_argument("--orbit-managed", required=True)

    sync = subparsers.add_parser("sync", help="上传本地队列并同步受管 Skill")
    sync.add_argument("--profile", required=True)
    sync.add_argument("--watch", action="store_true")
    sync.add_argument("--interval", type=float, default=1.5)

    work = subparsers.add_parser("work", help="领取并执行分配到此远端实例的任务")
    work.add_argument("--profile", required=True)
    work.add_argument("--interval", type=float, default=1.5)
    work.add_argument("--once", action="store_true")

    supervise = subparsers.add_parser("supervise", help="守护一个常驻子命令，异常退出后自动重启")
    supervise.add_argument("--profile", required=True)
    supervise.add_argument("--name", required=True, help="进程名，用于 PID 与日志文件")
    supervise.add_argument("--state-dir", required=True)
    supervise.add_argument("--restart-delay", type=float, default=1.0)
    supervise.add_argument(
        "--detach",
        action="store_true",
        help="转入后台运行并立即返回；默认在前台运行",
    )
    supervise.add_argument("child_command", nargs=argparse.REMAINDER)

    service = subparsers.add_parser("service", help="注册跟随系统登录/启动的自启动服务")
    service_commands = service.add_subparsers(dest="service_command", required=True)
    for name, help_text in (
        ("install", "注册自启动服务"),
        ("uninstall", "取消自启动服务"),
        ("status", "查看自启动服务状态"),
    ):
        item = service_commands.add_parser(name, help=help_text)
        item.add_argument("--profile", required=True)
        item.add_argument("--state-dir")
        item.add_argument("--role", choices=["all", "worker", "sync"], default="all")

    status = subparsers.add_parser("status", help="查看接入组件状态")
    status.add_argument("--profile", required=True)

    import_skill = subparsers.add_parser("import-skill", help="把本地 Skill 导入 Orbit")
    import_skill.add_argument("--profile", required=True)
    import_skill.add_argument("--path", required=True)

    remove = subparsers.add_parser("remove", help="移除 Orbit Hook 并保留用户配置")
    remove.add_argument("--profile", required=True)


def _profile_state_dir(profile: Path, explicit: str | None) -> Path:
    if explicit:
        return Path(explicit).expanduser()
    try:
        data = json.loads(profile.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            value = data.get("state_dir")
            if isinstance(value, str) and value.strip():
                return Path(value).expanduser()
    except (OSError, ValueError):
        pass
    return profile.parent


def run_installation_command(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    if args.command == "service":
        profile = Path(args.profile).expanduser().resolve()
        state_dir = _profile_state_dir(profile, args.state_dir)
        try:
            roles = resolve_roles(args.role)
            if args.service_command == "install":
                result = install_services(profile, state_dir, roles)
            elif args.service_command == "uninstall":
                result = uninstall_services(profile, state_dir, roles)
            else:
                result = service_status(profile, state_dir, roles)
        except (OSError, RuntimeError, ValueError) as exc:
            parser.exit(2, f"服务操作失败：{exc}\n")
        _print(result)
        return 0
    if args.command == "supervise":
        child_command = list(args.child_command)
        if child_command and child_command[0] == "--":
            child_command = child_command[1:]
        if not child_command:
            parser.error("supervise 需要提供子命令，例如：orbit supervise ... -- work")
        profile = Path(args.profile).expanduser().resolve()
        state_dir = Path(args.state_dir).expanduser()
        if args.detach:
            try:
                result = start_background(profile, state_dir, args.name, child_command)
            except OSError as exc:
                parser.exit(2, f"启动守护进程失败：{exc}\n")
            _print(result)
            return 0
        return run_supervisor(
            profile,
            state_dir,
            args.name,
            child_command,
            restart_delay=args.restart_delay,
        )
    if args.command == "install":
        try:
            component, result = InstallationComponent.install(
                Path(args.profile).expanduser(),
                server_url=args.server,
                installation_id=args.installation_id,
                token=args.token,
                engine=args.engine,
                config_dir=Path(args.config_dir).expanduser(),
                skill_dir=Path(args.skill_dir).expanduser() if args.skill_dir else None,
                state_dir=Path(args.state_dir).expanduser(),
                engine_version=args.engine_version,
            )
        except (ValueError, OSError) as exc:
            parser.exit(2, f"接入配置失败：{exc}\n")
        component.close()
        if args.start_worker or args.start_sync:
            if not result.get("probe", {}).get("verified"):
                result["background"] = {
                    "started": False,
                    "error": "连通性检查未通过，未启动后台进程",
                }
            else:
                profile = Path(args.profile).expanduser().resolve()
                state_dir = Path(args.state_dir).expanduser()
                if args.start_worker:
                    try:
                        result["worker"] = start_background(profile, state_dir, "worker", ["work"])
                    except OSError as exc:
                        result["worker"] = {"started": False, "error": str(exc)}
                if args.start_sync:
                    try:
                        result["sync"] = start_background(
                            profile, state_dir, "sync", ["sync", "--watch"]
                        )
                    except OSError as exc:
                        result["sync"] = {"started": False, "error": str(exc)}
        _print(result)
        return 0
    if args.command == "hook":
        profile_path = Path(args.profile).expanduser()
        try:
            raw = sys.stdin.read()
            payload = json.loads(raw) if raw.strip() else {}
            component = InstallationComponent.from_profile(profile_path)
            try:
                if args.orbit_managed != component.installation_id:
                    # 旧实例残留 Hook 指向了已被新实例覆盖的 profile，直接忽略避免重复上报。
                    return 0
                result = component.handle_hook(args.event, payload)
                if result.get("critical"):
                    try:
                        component.flush(timeout=1.0)
                    except Exception:
                        pass
            finally:
                component.close()
        except Exception as exc:
            # Hook 失败不能阻断用户原有业务引擎；错误写入本地日志供排查。
            _log_error(profile_path, f"{args.event}: {type(exc).__name__}: {exc}")
        return 0
    if args.command == "sync":
        component = InstallationComponent.from_profile(Path(args.profile).expanduser())
        try:
            if not args.watch:
                _print(component.sync())
                return 0
            while True:
                try:
                    _print(component.sync())
                except Exception as exc:
                    _log_error(component.profile_path, f"sync: {exc}")
                time.sleep(max(0.2, args.interval))
        except KeyboardInterrupt:
            return 0
        finally:
            component.close()
    if args.command == "work":
        from orbit.installation.worker import ExecutionWorker

        component = InstallationComponent.from_profile(Path(args.profile).expanduser())
        try:
            worker = ExecutionWorker(component)
            if args.once:
                _print(worker.run_once() or {"idle": True})
                return 0
            while True:
                try:
                    outcome = worker.run_once()
                    if outcome is None:
                        time.sleep(max(0.2, args.interval))
                    else:
                        _print(outcome)
                except Exception as exc:
                    _log_error(component.profile_path, f"work: {type(exc).__name__}: {exc}")
                    time.sleep(max(0.2, args.interval))
        except KeyboardInterrupt:
            return 0
        finally:
            component.close()
    if args.command == "status":
        component = InstallationComponent.from_profile(Path(args.profile).expanduser())
        try:
            _print(component.status())
        finally:
            component.close()
        return 0
    if args.command == "import-skill":
        component = InstallationComponent.from_profile(Path(args.profile).expanduser())
        try:
            _print(component.import_skill(Path(args.path).expanduser()))
        finally:
            component.close()
        return 0
    if args.command == "remove":
        component = InstallationComponent.from_profile(Path(args.profile).expanduser())
        try:
            _print(component.remove_hooks())
        finally:
            component.close()
        return 0
    parser.error("未知命令")
    return 2


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Orbit 接入组件")
    subparsers = parser.add_subparsers(dest="command", required=True)
    add_installation_commands(subparsers)
    args = parser.parse_args(argv)
    return run_installation_command(args, parser)


if __name__ == "__main__":
    sys.exit(main())
