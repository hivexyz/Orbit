"""本地环境文件、模型配置覆盖与凭据环境变量的校验。"""

import os
import re
from pathlib import Path

from dotenv import load_dotenv

from orbit.config.models import PlannerConfig

MODEL_ENV_FIELDS = {
    "ORBIT_MODEL_BASE_URL": "base_url",
    "ORBIT_MODEL_NAME": "model",
}


def load_dotenv_file(path: str | Path = Path(".env")) -> None:
    """加载本地 .env，不覆盖进程环境中已经显式设置的值。"""
    load_dotenv(path, override=False)


def model_env_settings() -> dict[str, str]:
    """读取非空的模型环境变量；只补全未在 YAML 显式声明的项。"""
    overrides: dict[str, str] = {}
    for name, field in MODEL_ENV_FIELDS.items():
        value = os.environ.get(name, "").strip()
        if value:
            overrides[field] = value
    return overrides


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
