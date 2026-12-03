"""凭据环境变量的名称和可用性校验。"""

import os
import re


def environment_value(name: str) -> str:
    if not re.fullmatch(r"[A-Z][A-Z0-9_]+", name):
        raise ValueError("凭据环境变量名称不合法")
    value = os.environ.get(name)
    if not value:
        raise ValueError(f"缺少必要的环境变量 {name}")
    return value
