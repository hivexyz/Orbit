"""调用方认证与启动时凭据检查。"""

import hmac

from orbit.config.environment import environment_value
from orbit.config.models import AuthConfig
from orbit.domain.models import Principal
from orbit.security.exceptions import AccessDenied


class Authenticator:
    def __init__(self, config: AuthConfig) -> None:
        self.enabled = config.enabled
        self._credentials: list[tuple[str, Principal]] = []
        for item in config.credentials:
            token = environment_value(item.token_env)
            if len(token) < 32:
                raise ValueError("API Token 至少需要 32 个字符")
            if not token.isascii():
                raise ValueError("API Token 必须使用 ASCII 字符")
            if any(hmac.compare_digest(token, existing) for existing, _ in self._credentials):
                raise ValueError("不同调用方不能使用同一个 Token")
            self._credentials.append(
                (
                    token,
                    Principal(
                        name=item.name,
                        allowed_tools=item.allowed_tools,
                        allow_writes=item.allow_writes,
                        allowed_skills=item.allowed_skills,
                    ),
                )
            )

    @property
    def secrets(self) -> list[str]:
        return [token for token, _ in self._credentials]

    def authenticate(self, token: str | None) -> Principal:
        if not self.enabled:
            return Principal(name="local")
        if token and token.isascii() and len(token) <= 1024:
            for expected, principal in self._credentials:
                if hmac.compare_digest(expected, token):
                    return principal.model_copy(deep=True)
        raise AccessDenied("无效的访问凭据")

    def principal(self, name: str) -> Principal:
        if not self.enabled and name == "local":
            return Principal(name="local")
        for _, principal in self._credentials:
            if principal.name == name:
                return principal.model_copy(deep=True)
        raise AccessDenied("任务所属调用方已不可用")
