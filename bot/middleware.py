import asyncio
import logging
import time
from collections import Counter

from aiogram import BaseMiddleware
from aiogram.client.session.middlewares.base import BaseRequestMiddleware
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter

from bot import emoji, templates


class VisualFallback(BaseRequestMiddleware):
    """Retry only explicit visual-feature rejection, never network/mutation errors."""

    async def __call__(self, make_request, bot, method):
        import re

        def plain(request):
            changes = {}
            for field in ("text", "caption"):
                value = getattr(request, field, None)
                if isinstance(value, str):
                    changes[field] = re.sub(r'<tg-emoji emoji-id="[0-9]+">.*?</tg-emoji> ?', "", value)
            markup = getattr(request, "reply_markup", None)
            if markup and hasattr(markup, "inline_keyboard"):
                changes["reply_markup"] = markup.model_copy(
                    update={
                        "inline_keyboard": [
                            [b.model_copy(update={"icon_custom_emoji_id": None}) for b in row]
                            for row in markup.inline_keyboard
                        ]
                    }
                )
            return request.model_copy(update=changes)

        # Once permission has been rejected, avoid repeating it on every screen.
        if getattr(self, "emoji_rejected", False):
            method = plain(method)
        try:
            return await make_request(bot, method)
        except TelegramBadRequest as exc:
            reason = exc.message.lower().replace("_", " ")
            if not any(
                term in reason
                for term in ("custom emoji", "premium", "emoji id", "emoji identifier", "button icon")
            ):
                raise
            fallback = plain(method)
            if fallback.model_dump() == method.model_dump():
                raise
            self.emoji_rejected = True
            emoji.CATALOG.clear()
            logger.warning("Telegram rejected UI custom emoji; using plain typography")
            return await make_request(bot, fallback)


logger = logging.getLogger(__name__)


class AlbumMiddleware(BaseMiddleware):
    """Collect a media group before FSM isolation serializes its individual updates."""

    def __init__(self, delay=1.0):
        self.delay = delay
        self.groups = {}

    async def __call__(self, handler, event, data):
        from services.task_context import current_task

        if current_task.get():
            return await handler(event, data)
        message = event.message
        if not message or not message.media_group_id:
            return await handler(event, data)
        key = (message.chat.id, message.from_user.id, message.media_group_id)
        if key in self.groups:
            group = self.groups[key]
            group["messages"][message.message_id] = message
            group["updated"] = time.monotonic()
            return
        group = {"messages": {message.message_id: message}, "updated": time.monotonic()}
        self.groups[key] = group
        try:
            while True:
                await asyncio.sleep(self.delay)
                if time.monotonic() - group["updated"] >= self.delay:
                    break
            data["album_messages"] = sorted(group["messages"].values(), key=lambda item: item.message_id)
        finally:
            self.groups.pop(key, None)
        return await handler(event, data)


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
                await message.answer(
                    templates.notice("Очередь заполнена", "Попробуй через минуту.", "processing"),
                    parse_mode="HTML",
                )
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
