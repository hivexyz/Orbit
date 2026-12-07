"""用独立解释器验证安装产物；从仓库外以 python -I 运行。"""

import asyncio
import sys
from importlib.resources import files
from pathlib import Path
from tempfile import TemporaryDirectory

from orbit.sdk import CLITool, Harness, ToolConfig


def verify() -> None:
    package = files("orbit")
    assert Path(str(package)).resolve().is_relative_to(Path(sys.prefix).resolve())
    assert Harness.__module__ == "orbit.application.harness"
    assert (package / "platform/windows_worker.py").is_file()
    assert (package / "bundled_skills/metric-brief/SKILL.md").is_file()
    with TemporaryDirectory(prefix="orbit-wheel-") as directory:
        workdir = Path(directory) / "中文目录 with spaces"
        workdir.mkdir()
        tool = CLITool(
            ToolConfig(
                name="wheel_check",
                kind="cli",
                description="验证安装后的 CLI 平台后端",
                command=[sys.executable, "-c", "print('wheel-ready')"],
                workdir=str(workdir),
            )
        )
        result = asyncio.run(tool.execute({}))
        assert result.ok and result.output == {"text": "wheel-ready"}, result
    print("Installed SDK, bundled skills and native CLI: passed")


if __name__ == "__main__":
    verify()
