import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramNetworkError, TelegramRetryAfter
from aiogram.methods import GetMe

from bot.middleware import AdmissionMiddleware, FloodRetry


async def test_admission_bounds_tasks():
    middleware = AdmissionMiddleware(1)
    gate = asyncio.Event()
    entered = asyncio.Event()
    message = SimpleNamespace(
        from_user=SimpleNamespace(id=1), chat=SimpleNamespace(type="private"), answer=AsyncMock()
    )
    event = SimpleNamespace(message=message, callback_query=None)

    async def handler(*args):
        entered.set()
        await gate.wait()

    task = asyncio.create_task(middleware(handler, event, {}))
    await entered.wait()
    await middleware(handler, event, {})
    message.answer.assert_awaited_once()
    gate.set()
    await task
    assert middleware.total == 0
    assert not middleware.users


async def test_retry_after_and_no_blind_network_retry(monkeypatch):
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    request = AsyncMock(
        side_effect=[TelegramRetryAfter(method=GetMe(), message="flood", retry_after=1), True]
    )
    assert await FloodRetry()(request, None, GetMe()) is True
    assert request.await_count == 2
    request = AsyncMock(side_effect=TelegramNetworkError(method=GetMe(), message="lost"))
    with pytest.raises(TelegramNetworkError):
        await FloodRetry()(request, None, GetMe())
    assert request.await_count == 1
