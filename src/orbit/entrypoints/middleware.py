"""HTTP 请求体大小和上传期限控制。"""

import asyncio

from fastapi.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send


class BodyLimitMiddleware:
    def __init__(
        self,
        app: ASGIApp,
        max_bytes: int,
        timeout_seconds: float = 10,
        path_limits: dict[str, int] | None = None,
    ) -> None:
        self.app = app
        self.max_bytes = max_bytes
        self.timeout_seconds = timeout_seconds
        # 少数上传接口需要独立预算，避免全局放宽普通请求的上限。
        self.path_limits = path_limits or {}

    def limit_for(self, path: str) -> int:
        limit = self.max_bytes
        for suffix, value in self.path_limits.items():
            if path.endswith(suffix):
                limit = max(limit, value)
                break
        return limit

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        limit = self.limit_for(str(scope.get("path") or ""))
        body = bytearray()
        oversized = False
        try:
            # 计时覆盖整个上传过程，分块请求不能通过持续发小块无限续期。
            async with asyncio.timeout(self.timeout_seconds):
                while True:
                    message = await receive()
                    if message["type"] == "http.disconnect":
                        return
                    chunk = message.get("body", b"")
                    if len(body) + len(chunk) > limit:
                        oversized = True
                        break
                    body.extend(chunk)
                    if not message.get("more_body", False):
                        break
        except TimeoutError:
            response = JSONResponse(status_code=408, content={"detail": "请求体读取超时"})
            await response(scope, receive, send)
            return
        if oversized:
            response = JSONResponse(status_code=413, content={"detail": "请求体超过大小上限"})
            await response(scope, receive, send)
            return

        consumed = False

        async def replay() -> Message:
            nonlocal consumed
            if consumed:
                return await receive()
            consumed = True
            return {"type": "http.request", "body": bytes(body), "more_body": False}

        await self.app(scope, replay, send)
