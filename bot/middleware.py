import logging
from collections import Counter

from aiogram import BaseMiddleware
from aiogram.client.session.middlewares.base import BaseRequestMiddleware
from aiogram.exceptions import TelegramRetryAfter

logger = logging.getLogger(__name__)


class AdmissionMiddleware(BaseMiddleware):
    """Runs before FSM isolation: never accumulate an unbounded per-user queue."""

    def __init__(self, limit):
        self.limit, self.total, self.users = limit, 0, Counter()

    async def __call__(self, handler, event, data):
        message = event.message
        callback = event.callback_query
        user = message.from_user if message else callback.from_user if callback else None
        chat = message.chat if message else callback.message.chat if callback and callback.message else None
        if not user or not chat:
            return
        if chat.type != "private":
            return
        if self.total >= self.limit or self.users[user.id] >= 10:
            if callback:
                await callback.answer("Очередь заполнена. Попробуйте через минуту.", show_alert=True)
            elif self.users[user.id] < 10:
                await message.answer("Очередь заполнена. Попробуйте через минуту.")
            return
        self.total += 1
        self.users[user.id] += 1
        try:
            return await handler(event, data)
        finally:
            self.total -= 1
            self.users[user.id] -= 1
            if not self.users[user.id]:
                del self.users[user.id]


class FloodRetry(BaseRequestMiddleware):
    async def __call__(self, make_request, bot, method):
        import asyncio

        for attempt in range(3):
            try:
                return await make_request(bot, method)
            except TelegramRetryAfter as exc:
                if attempt == 2 or exc.retry_after > 30:
                    raise
                await asyncio.sleep(exc.retry_after + 0.2)
