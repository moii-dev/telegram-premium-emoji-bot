"""Remove only tracked bot prompts, after their replacements have been delivered."""

import logging

from aiogram.exceptions import TelegramAPIError, TelegramBadRequest

logger = logging.getLogger(__name__)


class ChatUI:
    def __init__(self, db, bot):
        self.db, self.bot = db, bot

    async def protected(self, chat_id, message_id):
        # Queue workers can still be editing these messages after navigation or /start.
        tables = {r["name"] for r in await self.db.rows("SELECT name FROM sqlite_master WHERE type='table'")}
        checks = [
            (
                "pack_sessions",
                (
                    "SELECT 1 FROM pack_sessions s JOIN pack_inputs i ON i.session_id=s.id "
                    "WHERE s.bot_id=? AND s.chat_id=? AND s.message_id=? AND i.status='pending'"
                ),
            ),
            (
                "import_jobs",
                (
                    "SELECT 1 FROM import_jobs WHERE bot_id=? AND chat_id=? AND message_id=? "
                    "AND status IN ('queued','running')"
                ),
            ),
            (
                "processing_tasks",
                (
                    "SELECT 1 FROM processing_tasks WHERE bot_id=? AND chat_id=? "
                    "AND status IN ('PENDING','PROCESSING') AND (message_id=? OR "
                    "json_extract(payload,'$.update.callback_query.message.message_id')=?)"
                ),
            ),
        ]
        for table, sql in checks:
            if table not in tables:
                continue
            args = (self.bot.id, chat_id, message_id)
            if table == "processing_tasks":
                args += (message_id,)
            if await self.db.rows(sql, args):
                return True
        return False

    async def delete(self, chat_id, message_id):
        if not message_id or await self.protected(chat_id, message_id):
            return False
        try:
            return bool(await self.bot.delete_message(chat_id=chat_id, message_id=message_id))
        except TelegramAPIError as exc:
            logger.info("Old prompt could not be removed: %s", type(exc).__name__)
            return False

    async def forget(self, chat_id, message_id):
        """A prompt has become a result/progress message; retain it in chat."""
        await self.db.execute(
            "DELETE FROM chat_screens WHERE bot_id=? AND chat_id=? AND message_id=?",
            (self.bot.id, chat_id, message_id),
        )

    async def retire(self, chat_id, message_id):
        if message_id:
            await self.delete(chat_id, message_id)
            await self.forget(chat_id, message_id)

    async def clear_warning(self, uid, chat_id):
        rows = await self.db.rows(
            "SELECT message_id FROM chat_screens WHERE user_id=? AND bot_id=? AND chat_id=? AND role='warning'",
            (uid, self.bot.id, chat_id),
        )
        for row in rows:
            await self.delete(chat_id, row["message_id"])
        await self.db.execute(
            "DELETE FROM chat_screens WHERE user_id=? AND bot_id=? AND chat_id=? AND role='warning'",
            (uid, self.bot.id, chat_id),
        )

    async def replace(self, uid, chat_id, message_id):
        """Call only after send/edit succeeds. User messages and media are never tracked."""
        old = await self.db.rows(
            "SELECT message_id FROM chat_screens WHERE user_id=? AND bot_id=? AND chat_id=? AND role='screen'",
            (uid, self.bot.id, chat_id),
        )
        await self.db.execute(
            "INSERT INTO chat_screens VALUES (?,?,?,'screen',?) "
            "ON CONFLICT(user_id,bot_id,chat_id,role) DO UPDATE SET message_id=excluded.message_id",
            (uid, self.bot.id, chat_id, message_id),
        )
        for row in old:
            if row["message_id"] != message_id:
                await self.delete(chat_id, row["message_id"])
        await self.clear_warning(uid, chat_id)

    async def warning(self, message, text, reply_markup=None):
        uid, chat_id = message.from_user.id, message.chat.id
        rows = await self.db.rows(
            "SELECT message_id FROM chat_screens WHERE user_id=? AND bot_id=? AND chat_id=? AND role='warning'",
            (uid, self.bot.id, chat_id),
        )
        if rows:
            try:
                await self.bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=rows[0]["message_id"],
                    text=text,
                    parse_mode="HTML",
                    reply_markup=reply_markup,
                )
                return
            except TelegramBadRequest as exc:
                if "message is not modified" in exc.message.lower():
                    return
            except TelegramAPIError as exc:
                logger.info("Warning edit failed: %s", type(exc).__name__)
        sent = await message.answer(text, parse_mode="HTML", reply_markup=reply_markup)
        await self.db.execute(
            "INSERT INTO chat_screens VALUES (?,?,?,'warning',?) "
            "ON CONFLICT(user_id,bot_id,chat_id,role) DO UPDATE SET message_id=excluded.message_id",
            (uid, self.bot.id, chat_id, sent.message_id),
        )
        if rows and rows[0]["message_id"] != sent.message_id:
            await self.delete(chat_id, rows[0]["message_id"])
