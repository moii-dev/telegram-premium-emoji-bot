import asyncio
import hashlib
import json
import logging
import re
import time
from contextlib import suppress
from pathlib import Path

from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.types import FSInputFile, InputSticker

from bot import templates as ui
from bot.keyboards import keyboard
from services.pack_naming import pack_title, technical_name
from services.task_files import task_directory
from utils.files import LimitedBuffer

logger = logging.getLogger(__name__)
TRANSIENT = (TelegramNetworkError, TelegramServerError, TelegramRetryAfter)


async def retry(operation):
    for attempt in range(4):
        try:
            return await operation()
        except TRANSIENT as exc:
            if attempt == 3:
                raise
            delay = exc.retry_after if isinstance(exc, TelegramRetryAfter) else 2**attempt
            # Long flood waits leave a durable failed job for explicit resume.
            if delay > 60:
                raise
            await asyncio.sleep(delay + 0.2)


class BatchProcessor:
    """Durable bounded queue; a persisted upload ID makes mutation retries idempotent."""

    def __init__(self, bot, db, converter, settings, username):
        self.bot, self.db, self.converter, self.settings, self.username = (
            bot,
            db,
            converter,
            settings,
            username,
        )
        self.wake = asyncio.Event()
        self.tasks = []
        self.claim_lock = asyncio.Lock()
        self.queue = None

    async def start(self, queue=None):
        self.queue = queue
        await self.db.execute(
            "UPDATE import_jobs SET status='queued' WHERE bot_id=? AND status='running'", (self.bot.id,)
        )
        if queue:
            queue.handlers["STICKER_PACK"] = self.run_queued
            self.tasks = [asyncio.create_task(self.bridge())]
        else:
            self.tasks = [
                asyncio.create_task(self.worker()) for _ in range(self.settings.max_concurrent_jobs)
            ]

    async def bridge(self):
        """Bring old imports and explicit resumes into the common resource scheduler."""
        while True:
            for job in await self.db.rows(
                "SELECT * FROM import_jobs WHERE bot_id=? AND status='queued'", (self.bot.id,)
            ):
                try:
                    await self.schedule(job)
                except ValueError:
                    pass  # Admission remains bounded; retry after capacity is released.
            self.wake.clear()
            with suppress(TimeoutError):
                await asyncio.wait_for(self.wake.wait(), 1)

    async def schedule(self, job):
        if not self.queue:
            self.wake.set()
            return
        async with self.claim_lock:
            previous = await self.db.rows(
                "SELECT id,status FROM processing_tasks WHERE bot_id=? AND dedup_key LIKE ? ORDER BY id DESC",
                (self.bot.id, f"import:{job['id']}:%"),
            )
            if previous and previous[0]["status"] in {"PENDING", "PROCESSING"}:
                return
            return await self.queue.enqueue(
                job["user_id"],
                job["chat_id"],
                "STICKER_PACK",
                {"import_id": job["id"]},
                f"import:{job['id']}:{len(previous)}",
                message_id=job["message_id"],
            )

    async def run_queued(self, row, payload):
        job = (
            await self.db.rows(
                "SELECT * FROM import_jobs WHERE id=? AND bot_id=?", (payload["import_id"], self.bot.id)
            )
        )[0]
        if job["status"] != "queued":
            return
        await self.db.execute("UPDATE import_jobs SET status='running' WHERE id=?", (job["id"],))
        try:
            await self.run(job)
        except asyncio.CancelledError:
            if not self.queue.stopping:
                await self.db.execute("UPDATE import_jobs SET status='cancelled' WHERE id=?", (job["id"],))
                await self.progress(
                    job,
                    json.loads(
                        (await self.db.rows("SELECT payload FROM import_jobs WHERE id=?", (job["id"],)))[0][
                            "payload"
                        ]
                    ),
                    final=True,
                )
            raise

    async def close(self):
        for task in self.tasks:
            task.cancel()
        for task in self.tasks:
            with suppress(asyncio.CancelledError):
                await task

    async def cancel(self, uid, jid):
        await self.db.execute(
            "UPDATE import_jobs SET status='cancelled' WHERE id=? AND user_id=? AND bot_id=? AND status IN ('queued','running')",
            (jid, uid, self.bot.id),
        )
        if self.queue:
            rows = await self.db.rows(
                "SELECT id FROM processing_tasks WHERE user_id=? AND bot_id=? AND dedup_key LIKE ? AND status IN ('PENDING','PROCESSING')",
                (uid, self.bot.id, f"import:{jid}:%"),
            )
            for row in rows:
                await self.queue.cancel(uid, row["id"])

    async def active(self, jid):
        return (await self.db.rows("SELECT status FROM import_jobs WHERE id=?", (jid,)))[0][
            "status"
        ] == "running"

    async def save(self, job, payload):
        await self.db.execute("UPDATE import_jobs SET payload=? WHERE id=?", (json.dumps(payload), job["id"]))

    def pack_name(self, job, part):
        digest = hashlib.sha256(
            f"{self.bot.id}:{job['user_id']}:{job['source']}:{part}".encode()
        ).hexdigest()[:24]
        return technical_name(self.username, digest=digest, prefix="import")

    async def publish(self, job, item, part, payload):
        if payload.get("target_session"):
            async with self.workspace.locks[job["user_id"]]:
                return await self._publish(job, item, part, payload)
        return await self._publish(job, item, part, payload)

    async def _publish(self, job, item, part, payload):
        name = self.pack_name(job, part)
        title = pack_title(payload["title"], self.username, part + 1 if len(payload["items"]) > 200 else None)
        session = None
        if payload.get("target_session"):
            session = await self.workspace.session(job["user_id"], payload["target_session"])
            if session["cancelled"]:
                raise ValueError("Добавление отменено.")
            if session["pack_id"] is None:
                name = technical_name(
                    self.username, f"{self.bot.id}:{job['user_id']}:session:{session['id']}"
                )
            if session["pack_id"]:
                pack = await self.db.pack(job["user_id"], session["pack_id"], self.bot.id)
                name, title = pack["name"], pack["title"]
        sticker = InputSticker(sticker=item["upload"], format=item["kind"], emoji_list=[item["emoji"]])

        async def confirmed_request(operation):
            item["mutation_pending"] = True
            await self.save(job, payload)
            try:
                return await operation()
            except (TelegramBadRequest, TelegramRetryAfter):
                # Explicit rejection confirms that the write didn't take effect.
                item.pop("mutation_pending", None)
                await self.save(job, payload)
                raise

        async def mutate():
            if not await self.active(job["id"]):
                return False
            try:
                live = await self.bot.get_sticker_set(name=name)
            except TelegramBadRequest as exc:
                if "STICKERSET_INVALID" not in str(exc).upper():
                    raise
                if session and session["pack_id"]:
                    raise ValueError("Выбранный набор недоступен. Откройте «Мои наборы».")
                if item.get("mutation_pending"):
                    raise ValueError("Предыдущая публикация не подтверждена. Проверьте набор перед повтором.")
                if not await self.active(job["id"]):
                    return False
                ok = await confirmed_request(
                    lambda: self.bot.create_new_sticker_set(
                        user_id=job["user_id"],
                        name=name,
                        title=title,
                        stickers=[sticker],
                        sticker_type="custom_emoji",
                    )
                )
            else:
                if not await self.active(job["id"]):
                    return False
                if live.sticker_type != "custom_emoji":
                    raise ValueError("Конфликт имени набора.")
                if any(s.file_unique_id == item["upload_unique"] for s in live.stickers):
                    return True
                if item.get("mutation_pending"):
                    raise ValueError("Предыдущая публикация не подтверждена. Проверьте набор перед повтором.")
                if len(live.stickers) >= 200:
                    raise ValueError("Набор заполнен (200 эмодзи).")
                ok = await confirmed_request(
                    lambda: self.bot.add_sticker_to_set(user_id=job["user_id"], name=name, sticker=sticker)
                )
            if not ok:
                raise ValueError("Telegram не подтвердил публикацию.")
            return True

        # Network/server errors during mutations have an uncertain outcome. Reconcile on explicit resume.
        try:
            published = await mutate()
        except (TelegramNetworkError, TelegramServerError):
            # Read-only reconciliation is safe even if the mutation response was lost.
            live = await retry(lambda: self.bot.get_sticker_set(name=name))
            if live.sticker_type != "custom_emoji" or not any(
                s.file_unique_id == item["upload_unique"] for s in live.stickers
            ):
                raise
            published = True
        if published:
            item.pop("mutation_pending", None)
            await self.db.save_pack(job["user_id"], name, title, self.bot.id)
            if session and not session["pack_id"]:
                pack = next(p for p in await self.db.packs(job["user_id"], self.bot.id) if p["name"] == name)
                await self.db.execute(
                    "UPDATE pack_sessions SET pack_id=? WHERE id=?", (pack["id"], session["id"])
                )
            return True
        return False

    async def progress(self, job, payload, final=False):
        previous = getattr(self, "_last_progress", {})
        now = time.monotonic()
        if not final and now - previous.get(job["id"], 0) < getattr(
            self.settings, "queue_progress_seconds", 3
        ):
            return
        previous[job["id"]] = now
        self._last_progress = previous
        done = sum(i["status"] == "done" for i in payload["items"])
        failed = sum(i["status"] == "error" for i in payload["items"])
        total = len(payload["items"])
        from services.task_context import current_task

        if current_task.get():
            await self.db.execute(
                "UPDATE processing_tasks SET progress=? WHERE id=?",
                ((done + failed) * 100 / max(1, total), current_task.get()["row"]["id"]),
            )
        state = (await self.db.rows("SELECT status FROM import_jobs WHERE id=?", (job["id"],)))[0]["status"]
        detail = (
            f"Название: {payload['title']}\nОбработано: {done + failed} из {total}\n"
            f"Успешно: {done}\nОшибки: {failed}\nПрогресс: {(done + failed) * 100 // total}%"
        )
        if final:
            detail += "\nСостояние: " + {
                "done": "завершено",
                "cancelled": "отменено",
                "failed": "нужен повтор",
            }.get(state, state)
            target = None
            if payload.get("target_session"):
                session = await self.workspace.session(job["user_id"], payload["target_session"])
                if session["pack_id"]:
                    target = await self.db.pack(job["user_id"], session["pack_id"], self.bot.id)
            detail += "\n" + "\n".join(
                f"https://t.me/addemoji/{target['name'] if target else self.pack_name(job, part)}"
                for part in sorted(
                    {idx // 200 for idx, i in enumerate(payload["items"]) if i["status"] == "done"}
                )
            )
            errors = [f"#{n + 1}: {i['error']}" for n, i in enumerate(payload["items"]) if i.get("error")]
            target = None
            if payload.get("target_session"):
                session = await self.workspace.session(job["user_id"], payload["target_session"])
                if session["pack_id"]:
                    target = await self.db.pack(job["user_id"], session["pack_id"], self.bot.id)
            detail += "\n" + "\n".join(errors[:5])
            if job.get("queue_error"):
                detail += "\n" + job["queue_error"]
        rows = (
            [
                [
                    ("Отменить создание", f"importcancel:{job['id']}", "danger"),
                    ("Обновить статус", f"importstatus:{job['id']}", "primary"),
                ]
            ]
            if not final
            else [[("Мои наборы", "packs")]]
        )
        if final and state in {"failed", "cancelled"}:
            rows.insert(0, [("Продолжить / повторить ошибки", f"importresume:{job['id']}", "primary")])
        try:
            await self.bot.edit_message_text(
                chat_id=job["chat_id"],
                message_id=job["message_id"],
                text=ui.notice("Создание набора Premium Emoji", detail[:3600], "processing"),
                reply_markup=keyboard(rows),
                parse_mode="HTML",
            )
            if final:
                from bot.chat_ui import ChatUI

                await ChatUI(self.db, self.bot).forget(job["chat_id"], job["message_id"])
        except Exception as exc:  # noqa: BLE001 - progress delivery must not stop a durable job
            logger.warning("Import progress delivery failed: %s", type(exc).__name__)

    async def run(self, job):
        payload = json.loads(job["payload"])
        updated = 0
        try:
            for index, item in enumerate(payload["items"]):
                if not await self.active(job["id"]):
                    break
                if item["status"] == "done":
                    continue
                try:
                    async with asyncio.timeout(getattr(self.settings, "sticker_item_timeout", 180)):
                        if "upload" not in item:
                            with task_directory(self.settings) as directory:
                                buffer = LimitedBuffer(self.settings.max_file_mb * 1024**2)
                                await retry(
                                    lambda item=item, buffer=buffer: self.download(item["file_id"], buffer)
                                )
                                source = (
                                    Path(directory)
                                    / {
                                        "static": "input.webp",
                                        "animated": "input.tgs",
                                        "video": "input.webm",
                                    }[item["kind"]]
                                )
                                source.write_bytes(buffer.getvalue())
                                buffer.close()
                                result = await self.converter.convert(source, directory, item["kind"])
                                upload = await retry(
                                    lambda result=result, item=item: self.bot.upload_sticker_file(
                                        user_id=job["user_id"],
                                        sticker=FSInputFile(result),
                                        sticker_format=item["kind"],
                                    )
                                )
                                item.update(upload=upload.file_id, upload_unique=upload.file_unique_id)
                                await self.save(job, payload)
                        if not await self.publish(job, item, index // 200, payload):
                            break
                        item["status"] = "done"
                        item.pop("error", None)
                except TRANSIENT:
                    raise
                except Exception as exc:  # noqa: BLE001 - isolate individual sticker failures
                    logger.warning("Sticker conversion failed: %s", type(exc).__name__)
                    reason = (
                        exc.message
                        if isinstance(exc, TelegramBadRequest)
                        else str(exc)
                        if isinstance(exc, ValueError)
                        else type(exc).__name__
                    )
                    reason = re.sub(r"https?://\S+|\d{6,}:[A-Za-z0-9_-]{20,}", "[скрыто]", reason)
                    item.update(status="error", error=reason[:180])
                await self.save(job, payload)
                if time.monotonic() - updated >= getattr(self.settings, "queue_progress_seconds", 3):
                    await self.progress(job, payload)
                    updated = time.monotonic()
            if await self.active(job["id"]):
                state = "failed" if any(i["status"] == "error" for i in payload["items"]) else "done"
                await self.db.execute(
                    "UPDATE import_jobs SET status=? WHERE id=? AND status='running'", (state, job["id"])
                )
        except asyncio.CancelledError:
            raise  # running jobs recover at startup
        except Exception as exc:
            logger.warning("Import interrupted: %s", type(exc).__name__)
            await self.db.execute(
                "UPDATE import_jobs SET status='failed' WHERE id=? AND status='running'", (job["id"],)
            )
            if self.queue:
                raise
        await self.progress(job, payload, final=True)
        if self.queue and any(i["status"] == "error" for i in payload["items"]):
            raise ValueError("Часть стикеров не обработана. Повторите ошибки из сообщения импорта.")

    async def download(self, file_id, buffer):
        buffer.seek(0)
        buffer.truncate()
        await self.bot.download(file_id, destination=buffer, timeout=self.settings.media_timeout)

    async def worker(self):
        while True:
            async with self.claim_lock:
                rows = await self.db.rows(
                    "SELECT * FROM import_jobs WHERE bot_id=? AND status='queued' ORDER BY id LIMIT 1",
                    (self.bot.id,),
                )
                job = rows[0] if rows else None
                if job:
                    await self.db.execute("UPDATE import_jobs SET status='running' WHERE id=?", (job["id"],))
                else:
                    self.wake.clear()
            if job:
                await self.run(job)
            else:
                with suppress(TimeoutError):
                    await asyncio.wait_for(self.wake.wait(), 5)
