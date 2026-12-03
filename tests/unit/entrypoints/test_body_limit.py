import asyncio
from unittest.mock import AsyncMock

from orbit.entrypoints.api import BodyLimitMiddleware


async def test_body_limit_rejects_slow_upload():
    application = AsyncMock()
    middleware = BodyLimitMiddleware(application, max_bytes=1024, timeout_seconds=0.02)
    messages = []
    started = asyncio.Event()

    async def receive():
        started.set()
        await asyncio.Event().wait()

    async def send(message):
        messages.append(message)

    # 期限是执行契约；外层超时仅用于避免错误实现让测试永久等待。
    async with asyncio.timeout(0.2):
        await middleware({"type": "http"}, receive, send)
    assert started.is_set()
    assert any(message.get("status") == 408 for message in messages)
    application.assert_not_called()


async def test_body_limit_rejects_oversize_chunks():
    application = AsyncMock()
    receive = AsyncMock(return_value={"type": "http.request", "body": b"a" * 1025})
    send = AsyncMock()
    await BodyLimitMiddleware(application, max_bytes=1024)({"type": "http"}, receive, send)
    assert send.call_args_list[0].args[0]["status"] == 413
    application.assert_not_called()
