"""Explicit, durable destinations and per-input publication checkpoints."""

import asyncio
import json
import logging
import re
import time
from collections import defaultdict
from contextvars import Context

from aiogram.exceptions import TelegramBadRequest

from bot import templates as ui
from bot.keyboards import keyboard

logger = logging.getLogger(__name__)


def custom_ids(message):
    return list(
        dict.fromkeys(
            e.custom_emoji_id
            for e in [*(message.entities or []), *(message.caption_entities or [])]
            if e.type == "custom_emoji" and e.custom_emoji_id
        )
    )


def input_keys(message):
    ids = custom_ids(message)
    return (
        [f"{message.chat.id}:{message.message_id}:{eid}" for eid in ids]
        if ids
        else [f"{message.chat.id}:{message.message_id}"]
    )


class PackWorkspace:
    def __init__(self, stickers):
        self.stickers, self.db, self.bot = stickers, stickers.db, stickers.bot
        self.locks = defaultdict(asyncio.Lock)
        self.last_progress = {}
        self.progress_locks = defaultdict(asyncio.Lock)
        self.progress_timers = {}
        self.progress_tasks = set()

    async def session(self, uid, sid):
        rows = await self.db.rows(
            "SELECT * FROM pack_sessions WHERE id=? AND user_id=? AND bot_id=?",
            (sid, uid, self.bot.id),
        )
        if not rows:
            raise ValueError("Режим добавления недоступен. Откройте набор заново.")
        return rows[0]

    async def begin(self, uid, chat, message, title, pid=None):
        if pid is not None:
            await self.db.pack(uid, pid, self.bot.id)
        return await self.db.execute(
            "INSERT INTO pack_sessions(user_id,bot_id,pack_id,title,chat_id,message_id) VALUES (?,?,?,?,?,?)",
            (uid, self.bot.id, pid, title, chat, message),
        )

    async def admit(self, uid, sid, messages, task_id=None):
        session = await self.session(uid, sid)
        if session["cancelled"]:
            raise ValueError("Добавление отменено. Нажмите «Добавить» заново.")
        for message in messages:
            for key in input_keys(message):
                await self.db.execute(
                    "INSERT OR IGNORE INTO pack_inputs(session_id,input_key,task_id) VALUES (?,?,?)",
                    (sid, key, task_id),
                )

    async def publish(self, uid, sid, key, eid):
        # Serialize creation of the first emoji and additions to the same pack, including imports.
        async with self.locks[uid]:
            session = await self.session(uid, sid)
            if session["cancelled"]:
                return False
            record = await self.db.emoji(uid, eid)
            if session["pack_id"] is None:
                name = await self.stickers.create(
                    uid, session["title"], [record], creation_key=f"session:{sid}"
                )
                pack = next(p for p in await self.db.packs(uid, self.bot.id) if p["name"] == name)
                await self.db.execute("UPDATE pack_sessions SET pack_id=? WHERE id=?", (pack["id"], sid))
            else:
                pack, live = await self.stickers.get(uid, session["pack_id"])
                media = await self.db.rows(
                    "SELECT file_unique_id FROM emoji_media WHERE emoji_id=? AND bot_id=?", (eid, self.bot.id)
                )
                if media and any(s.file_unique_id == media[0]["file_unique_id"] for s in live.stickers):
                    await self.stickers.record_publications(uid, pack["name"], [record])
                    await self.db.execute(
                        "UPDATE pack_inputs SET status='existing',error=NULL WHERE session_id=? AND input_key=?",
                        (sid, key),
                    )
                    return True
                await self.stickers.add(uid, session["pack_id"], [record])
            await self.db.execute(
                "UPDATE pack_inputs SET status='done',error=NULL WHERE session_id=? AND input_key=?",
                (sid, key),
            )
            return True

    async def task_status(self, row, state):
        sessions = await self.db.rows(
            "SELECT DISTINCT session_id FROM pack_inputs WHERE task_id=?", (row["id"],)
        )
        if not sessions:
            return False
        if state in {"FAILED", "CANCELLED"}:
            await self.db.execute(
                "UPDATE pack_inputs SET status='error',error=? WHERE task_id=? AND status='pending'",
                (row["error_message"] or "Операция отменена", row["id"]),
            )
        for session in sessions:
            await self.progress(row["user_id"], session["session_id"])
        return True

    def _schedule_progress(self, uid, sid, delay):
        if sid in self.progress_timers:
            return

        def refresh():
            self.progress_timers.pop(sid, None)
            task = asyncio.create_task(self.progress(uid, sid, force=True), context=Context())
            self.progress_tasks.add(task)
            task.add_done_callback(self._progress_finished)

        self.progress_timers[sid] = asyncio.get_running_loop().call_later(delay, refresh, context=Context())

    def _progress_finished(self, task):
        self.progress_tasks.discard(task)
        if not task.cancelled() and task.exception():
            logger.info("Deferred progress unavailable: %s", type(task.exception()).__name__)

    async def close(self):
        for timer in self.progress_timers.values():
            timer.cancel()
        self.progress_timers.clear()
        tasks = list(self.progress_tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def progress(self, uid, sid, force=False):
        async with self.progress_locks[sid]:
            await self._progress(uid, sid, force)

    async def _progress(self, uid, sid, force):
        session = await self.session(uid, sid)
        items = await self.db.rows("SELECT * FROM pack_inputs WHERE session_id=?", (sid,))
        done = sum(i["status"] == "done" for i in items)
        existing = sum(i["status"] == "existing" for i in items)
        errors = [i for i in items if i["status"] == "error"]
        remaining = len(items) - done - existing - len(errors)
        now = time.monotonic()
        elapsed = now - self.last_progress.get(sid, 0)
        if remaining and not force and elapsed < 3:
            self._schedule_progress(uid, sid, 3 - elapsed)
            return
        timer = self.progress_timers.pop(sid, None)
        if timer:
            timer.cancel()
        detail = f"Получено: {len(items)}\nГотово: {done}\nОсталось: {remaining}"
        rows = [[("Отменить", f"stopadd:{sid}", "danger")]]
        title = "Добавление эмодзи"
        if not remaining:
            title = "Эмодзи добавлены!" if done and not errors else "Результат добавления"
            detail = f"Добавлено: {done}\nУже в наборе: {existing}\nОшибки / отменены: {len(errors)}"
            if session["pack_id"]:
                try:
                    _, live = await self.stickers.get(uid, session["pack_id"])
                    detail += f"\nВсего в наборе: {len(live.stickers)}"
                except Exception:  # noqa: BLE001 - progress must survive read failures
                    detail += "\nНе удалось обновить количество в Telegram."
                rows = [
                    [("Добавить ещё", f"beginadd:{session['pack_id']}", "success")],
                    [("К набору", f"pack:{session['pack_id']}:0")],
                ]
            else:
                rows = [[("Попробовать ещё", f"sources:{sid}", "primary")], [("Главная", "home")]]
        if errors:
            detail += "\n\n" + "\n".join(f"{i['input_key']}: {i['error']}" for i in errors[:8])
        try:
            from bot.chat_ui import ChatUI

            chat_ui = ChatUI(self.db, self.bot)
            text = ui.notice(
                title, detail[:3500], "success" if not remaining and not errors else "processing"
            )
            markup = keyboard(rows)
            latest_input = max((int(i["input_key"].split(":")[1]) for i in items), default=0)
            previous = await self.db.rows("SELECT * FROM pack_progress WHERE session_id=?", (sid,))
            old_id = session["message_id"]
            if latest_input > old_id:
                # Send below the latest upload before retiring the old instruction/progress.
                sent = await self.bot.send_message(
                    chat_id=session["chat_id"], text=text, reply_markup=markup, parse_mode="HTML"
                )
                session["message_id"] = sent.message_id
                await self.db.execute(
                    "UPDATE pack_sessions SET message_id=? WHERE id=?", (sent.message_id, sid)
                )
                await chat_ui.forget(session["chat_id"], old_id)
                was_result = bool(previous and previous[0]["message_id"] == old_id and previous[0]["final"])
                legacy_result = not previous and any(i["status"] != "pending" for i in items)
                if not was_result and not legacy_result:
                    await chat_ui.delete(session["chat_id"], old_id)
            else:
                try:
                    await self.bot.edit_message_text(
                        chat_id=session["chat_id"],
                        message_id=old_id,
                        text=text,
                        reply_markup=markup,
                        parse_mode="HTML",
                    )
                except TelegramBadRequest as exc:
                    if "message is not modified" not in exc.message.lower():
                        raise
            self.last_progress[sid] = now
            await self.db.execute(
                "INSERT OR REPLACE INTO pack_progress VALUES (?,?,?)",
                (sid, session["message_id"], int(not remaining)),
            )
            if not remaining:
                await chat_ui.forget(session["chat_id"], session["message_id"])

        except Exception as exc:  # noqa: BLE001 - persist partial results or ignore progress delivery
            logger.info("Pack progress unavailable: %s", type(exc).__name__)

    async def delete_many(self, uid, operation_id):
        async with self.locks[uid]:
            rows = await self.db.rows(
                "SELECT * FROM pack_deletions WHERE id=? AND user_id=? AND bot_id=?",
                (operation_id, uid, self.bot.id),
            )
            if not rows:
                raise ValueError("Выбор недоступен.")
            operation = rows[0]
            if operation["status"] == "cancelled":
                raise ValueError("Удаление отменено.")
            await self.db.execute("UPDATE pack_deletions SET status='running' WHERE id=?", (operation_id,))
            results = json.loads(operation["result"])
            for eid in json.loads(operation["selected"]):
                if eid in results:
                    continue
                _, live = await self.stickers.get(uid, operation["pack_id"])
                current = (
                    await self.db.rows("SELECT status FROM pack_deletions WHERE id=?", (operation_id,))
                )[0]
                if current["status"] == "cancelled":
                    break
                sticker = next((s for s in live.stickers if s.custom_emoji_id == eid), None)
                if sticker is None:
                    results[eid] = "Уже отсутствует"
                elif len(live.stickers) <= 1:
                    # Never risk implicit set removal when deleting the final sticker.
                    results[eid] = (
                        "Последний эмодзи сохранён. Полное удаление набора требует отдельного согласия."
                    )
                else:
                    try:
                        ok = await self.bot.delete_sticker_from_set(sticker=sticker.file_id)
                        if not ok:
                            raise ValueError("Telegram не подтвердил удаление.")
                        results[eid] = "Удалён"
                        # Invalidate only matching publications, never user history.
                        await self.db.execute(
                            "DELETE FROM publications WHERE user_id=? AND pack_id=? AND emoji_id IN "
                            "(SELECT emoji_id FROM emoji_media WHERE bot_id=? AND file_unique_id=?)",
                            (uid, operation["pack_id"], self.bot.id, sticker.file_unique_id),
                        )
                    except TelegramBadRequest as exc:
                        results[eid] = exc.message[:200]
                    except Exception as exc:  # noqa: BLE001 - persist partial results or ignore progress delivery
                        # Persist uncertain requests; do not retry a mutation blindly.
                        results[eid] = (
                            re.sub(r"https?://\S+|\d{6,}:[A-Za-z0-9_-]{20,}", "[скрыто]", str(exc))[:200]
                            or type(exc).__name__
                        )
                await self.db.execute(
                    "UPDATE pack_deletions SET result=? WHERE id=?",
                    (json.dumps(results, ensure_ascii=False), operation_id),
                )
            await self.db.execute(
                "UPDATE pack_deletions SET status='done' WHERE id=? AND status!='cancelled'", (operation_id,)
            )
            return operation["pack_id"], results
