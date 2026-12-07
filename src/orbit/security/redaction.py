"""递归字段脱敏与已知凭据清理。"""

import re
from typing import Any


class Redactor:
    _token_counters = {
        "input_tokens",
        "output_tokens",
        "total_tokens",
        "prompt_tokens",
        "completion_tokens",
        "cached_tokens",
        "max_total_tokens",
        "max_output_tokens",
        "max_output_tokens_per_call",
        "summary_tokens",
        "reserved_output_tokens",
        "remaining_tokens",
    }
    _sensitive_key = re.compile(
        r"token|password|passwd|api[_-]?key|secret|authorization|cookie", re.IGNORECASE
    )
    _credential_text = re.compile(
        r"(?i)(bearer\s+)[^\s\"']+|"
        r"((?:token|password|api[_-]?key|secret)\s*[=:]\s*)[^\s,;\"']+"
    )

    def __init__(self, secrets: list[str] | None = None) -> None:
        self._secrets = sorted(set(secrets or []), key=len, reverse=True)

    def text(self, value: str) -> str:
        for secret in self._secrets:
            value = value.replace(secret, "***")
        return self._credential_text.sub(lambda m: (m.group(1) or m.group(2)) + "***", value)

    def redact(self, value: Any) -> Any:
        if isinstance(value, dict):
            return {
                str(key): "***"
                if self._sensitive_key.search(str(key))
                and not (str(key).lower() in self._token_counters and type(item) is int)
                else self.redact(item)
                for key, item in value.items()
            }
        if isinstance(value, (list, tuple)):
            return [self.redact(item) for item in value]
        if isinstance(value, str):
            return self.text(value)
        return value
