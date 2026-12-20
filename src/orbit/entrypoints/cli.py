"""部署入口与本地任务入口。"""

import argparse
import asyncio
import json
import logging
import sys

import uvicorn

from orbit.application.service import TaskService
from orbit.config.environment import environment_value
from orbit.config.settings import Settings
from orbit.domain.models import TERMINAL_STATUSES, TaskRequest, TaskStatus
from orbit.entrypoints.api import create_app
from orbit.installation.cli import (
    INSTALLATION_COMMANDS,
    add_installation_commands,
    run_installation_command,
)
from orbit.skills.catalog import SkillCatalog


async def run_task(settings: Settings, args: argparse.Namespace) -> int:
    inputs = json.loads(args.inputs)
    request = TaskRequest(
        task=args.task, skill=args.skill, tool=args.tool, workflow=args.workflow, inputs=inputs
    )
    service = TaskService(settings)
    await service.start()
    try:
        token = environment_value(args.token_env) if args.token_env else None
        principal = service.auth.authenticate(token)
        record, _ = await service.submit(principal, request)
        while True:
            current = await service.store.get(record.task_id, principal.name)
            assert current is not None
            if current.status in TERMINAL_STATUSES:
                print(current.model_dump_json(indent=2))
                return 0 if current.status == TaskStatus.SUCCEEDED else 1
            if not service.ready:
                raise RuntimeError("任务 Worker 已退出，请检查日志和任务账本")
            await asyncio.sleep(settings.runtime.poll_interval_seconds)
    finally:
        await service.stop()


def main() -> None:
    parser = argparse.ArgumentParser(description="Orbit 业务任务 Agent")
    parser.add_argument("--config", default="config/orbit.yaml", help="YAML 配置文件路径")
    subparsers = parser.add_subparsers(dest="command", required=True)
    serve = subparsers.add_parser("serve", help="启动 HTTP API")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    run = subparsers.add_parser("run", help="独占账本并运行单个本地任务")
    run.add_argument("task")
    run.add_argument("--skill")
    run.add_argument("--workflow", help="显式运行固定 Python 流程")
    run.add_argument("--tool")
    run.add_argument("--inputs", default="{}", help="JSON 输入参数")
    run.add_argument("--token-env", help="启用认证时，从此环境变量读取 API Token")
    subparsers.add_parser("check-config", help="检查配置、工具和必要凭据")
    skills_parser = subparsers.add_parser("skills", help="发现和查看 SKILL.md 文档包")
    skills_commands = skills_parser.add_subparsers(dest="skill_command", required=True)
    skills_commands.add_parser("list", help="只列出元数据和诊断")
    show = skills_commands.add_parser("show", help="加载指定 Skill 的正文和资源目录")
    show.add_argument("name")
    add_installation_commands(subparsers)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    if args.command in INSTALLATION_COMMANDS:
        sys.exit(run_installation_command(args, parser))
    try:
        settings = Settings.load(args.config)
        if args.command == "serve":
            if not settings.auth.enabled and args.host not in {"127.0.0.1", "::1", "localhost"}:
                raise ValueError("监听外部地址前必须启用认证")
            uvicorn.run(
                create_app(settings),
                host=args.host,
                port=args.port,
                workers=1,
                proxy_headers=False,
                timeout_keep_alive=5,
                limit_concurrency=settings.runtime.max_pending_tasks
                + settings.runtime.concurrency
                + 32,
                timeout_graceful_shutdown=int(settings.runtime.shutdown_grace_seconds) + 5,
            )
        elif args.command == "run":
            sys.exit(asyncio.run(run_task(settings, args)))
        elif args.command == "skills":
            catalog = SkillCatalog(settings.skills)
            catalog.discover()
            if args.skill_command == "show":
                print(catalog.activate(args.name).model_dump_json(indent=2))
            else:
                print(
                    json.dumps(
                        {
                            "skills": [entry.disclosure() for entry in catalog.list()],
                            "diagnostics": [item.model_dump() for item in catalog.diagnostics],
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
                )
        else:
            service = TaskService(settings)
            asyncio.run(service.agent.planner.close())
            print("配置校验通过")
    except (ValueError, OSError, RuntimeError) as exc:
        parser.exit(2, f"启动失败：{type(exc).__name__}：{exc}\n")


if __name__ == "__main__":
    main()
