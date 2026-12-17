"""凭据环境变量的名称和可用性校验。"""

import os
import re

from orbit.config.models import PlannerConfig


def environment_value(name: str) -> str:
    if not re.fullmatch(r"[A-Z][A-Z0-9_]+", name):
        raise ValueError("凭据环境变量名称不合法")
    value = os.environ.get(name)
    if not value:
        raise ValueError(f"缺少必要的环境变量 {name}")
    return value


def model_api_key(config: PlannerConfig) -> str:
    # 仅显式设置 null 才关闭模型 HTTP 鉴权；配置了变量名时仍严格检查凭据。
    return environment_value(config.api_key_env) if config.api_key_env is not None else ""
