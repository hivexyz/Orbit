"""独立于模型与执行器的保守 token 估算。"""

import json
from typing import Any


def estimate_tokens(value: Any) -> int:
    """使用 UTF-8 字节数保守预估，避免依赖特定模型分词器；报告明确标记估算。"""
    text = (
        value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, allow_nan=False)
    )
    return len(text.encode("utf-8"))
