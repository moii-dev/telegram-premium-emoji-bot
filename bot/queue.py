"""Durable admission before handlers; replay uses the existing aiogram routes."""

from aiogram import BaseMiddleware, F, Router
from aiogram.client.session.middlewares.base import BaseRequestMiddleware
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.filters import Command
from aiogram.types import Message, Update

from bot import templates as ui
from bot.chat_ui import ChatUI
from bot.keyboards import keyboard
from bot.states import Flow
from services.task_context import current_task
from services.task_queue import TaskType

router = Router()


def buttons(jid):
    return keyboard(
        [
            [
                ("Отменить задачу", f"queuecancel:{jid}", "danger"),
                ("Обновить статус", f"queuestatus:{jid}", "primary"),
            ]
        ]
    )


class QueueUI:
    def __init__(self, bot, batch=None, workspace=None, mosaic=None):
        self.bot = bot
        self.batch = batch
        self.workspace = workspace
        self.mosaic = mosaic

    async def __call__(self, row, state):
        context = current_task.get()
        if self.mosaic and await self.mosaic.status(row, state):
            return
        if self.workspace and await self.workspace.task_status(row, state):
            return
        if row["task_type"] == TaskType.STICKER_PACK and self.batch:
            import json

            payload = json.loads(row["payload"])
            if "import_id" in payload and state in {"FAILED", "CANCELLED"}:
                jobs = await self.batch.db.rows(
                    "SELECT * FROM import_jobs WHERE id=?", (payload["import_id"],)
                )
                if jobs:
                    job = jobs[0]
                    job["queue_error"] = row["error_message"]
                    await self.batch.progress(job, json.loads(job["payload"]), final=True)
            return
        if (
            row["task_type"] == TaskType.PACK_EDIT
            and state == "COMPLETED"
            and context
            and context.get("result_delivered")
            and row["message_id"]
            and row["message_id"] != context["result_delivered"]
            and await ChatUI(context["manager"].db, self.bot).delete(row["chat_id"], row["message_id"])
        ):
            return
        if row["task_type"] == TaskType.STICKER_PACK or (
            state == "COMPLETED" and context and context.get("owns_status")
        ):
            return
        if not row["message_id"]:
            return
        details = {
            "PROCESSING": ("Обрабатываем изображение", "Задача выполняется."),
            "PENDING": ("Ваш эмодзи в очереди", "Ожидаем повторную попытку."),
            "COMPLETED": ("Эмодзи готов!", "Результат доступен ниже и в истории."),
            "FAILED": ("Не удалось выполнить задачу", row["error_message"] or "Попробуйте снова."),
            "CANCELLED": ("Задача отменена", "Уже опубликованные эмодзи сохранены."),
        }
        title, detail = details[state]
        if row["task_type"] == TaskType.PACK_EDIT:
            title = {
                "PROCESSING": "Удаление эмодзи",
                "PENDING": "Удаление в очереди",
                "COMPLETED": "Удаление завершено",
            }.get(state, title)
            if state == "COMPLETED":
                detail = "Подробные результаты — в сообщении выбора."

        await self.bot.edit_message_text(
            chat_id=row["chat_id"],
            message_id=row["message_id"],
            text=ui.notice(title, detail, "processing"),
            reply_markup=buttons(row["id"]) if state in {"PENDING", "PROCESSING"} else None,
        )


class QueueMiddleware(BaseMiddleware):
    def __init__(self, manager, dispatcher, bot):
        self.manager, self.dp, self.bot = manager, dispatcher, bot
        for kind in TaskType:
            if kind not in {TaskType.STICKER_PACK, TaskType.MOSAIC}:
                manager.handlers[kind] = self.replay

    async def replay(self, row, payload):
        albums = [Message.model_validate(m, context={"bot": self.bot}) for m in payload.get("album", [])]
        await self.dp.feed_update(
            self.bot,
            Update.model_validate(payload["update"], context={"bot": self.bot}),
            album_messages=albums or None,
            queued_snapshot=payload.get("fsm"),
        )

    async def classify(self, event, data):
        message, call = event.message, event.callback_query
        if message and data.get("raw_state") in {Flow.mosaic_photo.state, Flow.mosaic_grid.state}:
            return None
        if message and data.get("raw_state") in {Flow.new_title.state, Flow.delete.state}:
            return None
        if message and message.sticker:
            return (
                TaskType.VIDEO
                if message.sticker.is_video
                else TaskType.GIF
                if message.sticker.is_animated
                else TaskType.PHOTO
            )
        if (
            message
            and data.get("raw_state") == Flow.add.state
            and any(e.type == "custom_emoji" for e in (message.entities or []))
        ):
            return TaskType.BACKGROUND_REMOVAL
        if call and (call.data or "").startswith("bulkdelete:"):
            return TaskType.PACK_EDIT
        if message and (message.photo or message.document or message.video or message.animation):
            file = message.animation or message.video or message.document
            mime = (getattr(file, "mime_type", "") or "").lower()
            name = (getattr(file, "file_name", "") or "").lower()
            if message.animation or mime == "image/gif" or name.endswith(".gif"):
                return TaskType.GIF
            if message.video or mime.startswith("video/") or name.endswith((".mp4", ".mov", ".webm")):
                return TaskType.VIDEO
            remove_bg = bool(data.get("state") and (await data["state"].get_data()).get("remove_bg"))
            return TaskType.BACKGROUND_REMOVAL if data.get("album_messages") or remove_bg else TaskType.PHOTO
        if call and (call.data or "").startswith(("apply:", "albumretry:")):
            # Editor variants may inherit removal from the previous image.
            return TaskType.BACKGROUND_REMOVAL
        if (
            message
            and message.text
            and not message.text.startswith("/")
            and data.get("raw_state") == Flow.clip.state
        ):
            return TaskType.VIDEO
        return None

    async def __call__(self, handler, event, data):
        context = current_task.get()
        if context:
            # Callback acknowledgements expire while a task waits; replay needn't acknowledge twice.
            snapshot = data.get("queued_snapshot")
            if snapshot:
                data["state"] = SnapshotState(snapshot)
                data["raw_state"] = snapshot["state"]
            return await handler(event, data)
        kind = await self.classify(event, data)
        if not kind:
            return await handler(event, data)
        call = event.callback_query
        message = event.message or call.message
        uid = event.message.from_user.id if event.message else call.from_user.id
        if message.chat.type != "private":
            return
        if call:
            await call.answer("Задача принята")
        state = data.get("state")
        payload = {
            "update": event.model_dump(mode="json", exclude_none=True),
            "album": [m.model_dump(mode="json", exclude_none=True) for m in data.get("album_messages", [])],
            "fsm": {"state": await state.get_state(), "data": await state.get_data()} if state else None,
        }
        input_file = None
        dependencies = []
        if call and call.data.startswith("apply:"):
            record = await self.manager.db.emoji(uid, int(call.data.split(":")[1]))
            input_file = record["source"]
            dependencies = [record["source"], record["result"]]
        elif kind == TaskType.VIDEO and state and data.get("raw_state") == Flow.clip.state:
            record = await self.manager.db.emoji(uid, (await state.get_data())["clip_eid"])
            input_file = record["source"]
            dependencies = [record["source"], record["result"]]
        payload["dependencies"] = dependencies
        # A media group may be delivered again with a different first update.
        key = (
            f"album:{message.chat.id}:{message.media_group_id}"
            if message.media_group_id
            else f"update:{event.update_id}"
        )
        try:
            row, created = await self.manager.enqueue(
                uid, message.chat.id, kind, payload, key, input_file=input_file, ready=False
            )
        except ValueError as exc:
            await message.answer(ui.notice("Очередь занята", str(exc), "processing"))
            return
        if created:
            if call and call.data.startswith("bulkdelete:"):
                await self.manager.db.execute(
                    "UPDATE pack_deletions SET status='queued' WHERE id=? AND user_id=? AND bot_id=? AND status='selecting'",
                    (int(call.data.split(":")[1]), uid, self.bot.id),
                )
            if event.message and event.message.text and data.get("raw_state") == Flow.clip.state:
                await state.clear()
            try:
                workspace = data.get("workspace")
                sid = (payload.get("fsm") or {}).get("data", {}).get("session_id")
                if workspace and sid and event.message:
                    await workspace.admit(uid, sid, data.get("album_messages") or [message], row["id"])
                    await workspace.progress(uid, sid)
                else:
                    position = await self.manager.position(row["id"])
                    status = await message.answer(
                        ui.notice(
                            "Удаление в очереди" if kind == TaskType.PACK_EDIT else "Ваш эмодзи в очереди",
                            f"Позиция: {position}\nЗадач перед вами: {max(0, position - 1)}\nБот автоматически начнёт обработку, когда освободятся ресурсы.",
                            "processing",
                        ),
                        reply_markup=buttons(row["id"]),
                    )
                    await self.manager.db.execute(
                        "UPDATE processing_tasks SET message_id=? WHERE id=?", (status.message_id, row["id"])
                    )
            finally:
                await self.manager.db.execute(
                    "UPDATE processing_tasks SET available_at=0 WHERE id=?", (row["id"],)
                )
                self.manager.wake.set()


class QueueFSM(BaseMiddleware):
    """Queued CPU work must never hold the live user's FSM lock (cancel/menu stay responsive)."""

    def __init__(self, middleware):
        self.middleware = middleware

    async def __call__(self, handler, event, data):
        if current_task.get():
            snapshot = data.get("queued_snapshot") or {"state": None, "data": {}}
            data["state"] = SnapshotState(snapshot)
            data["raw_state"] = snapshot["state"]
            return await handler(event, data)
        return await self.middleware(handler, event, data)


class SnapshotState:
    """A queued render uses submission-time dialog data without reverting the live dialog."""

    def __init__(self, snapshot):
        self.snapshot = snapshot

    async def get_state(self):
        return self.snapshot["state"]

    async def get_data(self):
        return dict(self.snapshot["data"])

    async def clear(self):
        self.snapshot = {"state": None, "data": {}}


class MutationFence(BaseRequestMiddleware):
    async def __call__(self, make_request, bot, method):
        context = current_task.get()
        api = method.__api_method__
        if context and api == "answerCallbackQuery":
            return True
        if context and api in {
            "createNewStickerSet",
            "addStickerToSet",
            "deleteStickerFromSet",
            "setStickerSetTitle",
        }:
            row = context["row"]
            previous = (await context["manager"].get(row["id"]))["mutation_uncertain"]
            await context["manager"].db.execute(
                "UPDATE processing_tasks SET mutation_uncertain=1 WHERE id=?", (row["id"],)
            )
            try:
                return await make_request(bot, method)
            except (TelegramBadRequest, TelegramRetryAfter):
                await context["manager"].db.execute(
                    "UPDATE processing_tasks SET mutation_uncertain=? WHERE id=?", (previous, row["id"])
                )
                raise
        return await make_request(bot, method)


@router.callback_query(F.data.startswith("queuecancel:"))
async def cancel_task(call, task_queue):
    await task_queue.cancel(call.from_user.id, int(call.data.split(":")[1]))
    await call.answer("Отмена запрошена")


@router.callback_query(F.data.startswith("queuestatus:"))
async def task_status(call, task_queue):
    row = await task_queue.get(int(call.data.split(":")[1]))
    if not row or row["user_id"] != call.from_user.id:
        await call.answer("Задача недоступна", show_alert=True)
        return
    position = await task_queue.position(row["id"])
    await call.answer(f"{row['status']} · позиция: {position}" if position else row["status"])


@router.message(Command("queue_stats", "queue_pause", "queue_resume"))
async def queue_admin(message, settings, task_queue):
    if message.from_user.id not in settings.admin_ids:
        await message.answer("Команда доступна только администраторам.")
        return
    command = message.text.split()[0].split("@")[0]
    if command != "/queue_stats":
        await task_queue.pause(command == "/queue_pause")
        await message.answer(
            "Запуск новых задач приостановлен." if command == "/queue_pause" else "Очередь возобновлена."
        )
        return
    stats = await task_queue.stats()
    counts = stats["counts"]
    await message.answer(
        ui.notice(
            "Статистика очереди",
            f"Ожидают: {counts.get('PENDING', 0)}\nВыполняются: {counts.get('PROCESSING', 0)}\n"
            f"Завершены: {counts.get('COMPLETED', 0)}\nОшибки: {counts.get('FAILED', 0)}\n"
            f"Среднее ожидание: {stats['wait']:.1f} с\nСредняя обработка: {stats['run']:.1f} с\n"
            f"Используется RAM: {stats['ram_used_mb']} МиБ\nДоступная RAM: {stats['ram_mb']} МиБ\nCPU: {stats['cpu']}%\nСвободный диск: {stats['disk_mb']} МиБ",
        )
    )
