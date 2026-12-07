"""通过公开 Python SDK 执行标准指标 Skill；模型凭据从部署环境读取。"""

import argparse
import asyncio
from uuid import uuid4

from orbit.config import Settings
from orbit.sdk import AgentDefinition, Harness, Principal


async def run(config: str) -> None:
    settings = Settings.load(config)
    async with Harness(settings) as harness:
        agent = await harness.create_agent(
            Principal(name="local"),
            AgentDefinition(
                name="metric-assistant-v1",
                instructions="先加载指标 Skill，核对工具结果，给出指标简报与数据依据。",
                tools=["metric_query", "metric_summary"],
                skills=["metric-brief"],
                planning=True,
            ),
        )
        session = await agent.new_session()
        result = await session.run(
            "生成指标简报",
            inputs={"path": "examples/data/metrics.csv"},
            submission_id="metrics-" + uuid4().hex,
        )
        print(result.model_dump_json(indent=2))


def main() -> None:
    parser = argparse.ArgumentParser(description="运行 Orbit Python Harness 指标 Agent")
    parser.add_argument("--config", default="config/agent-skills.yaml")
    args = parser.parse_args()
    asyncio.run(run(args.config))


if __name__ == "__main__":
    main()
