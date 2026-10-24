import asyncio
import hashlib
import json
import logging
import re
import tempfile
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

    async def start(self):
        await self.db.execute(
            "UPDATE import_jobs SET status='queued' WHERE bot_id=? AND status='running'", (self.bot.id,)
        )
        self.tasks = [asyncio.create_task(self.worker()) for _ in range(self.settings.max_concurrent_jobs)]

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
        name = self.pack_name(job, part)
        title = pack_title(payload["title"], self.username, part + 1 if len(payload["items"]) > 200 else None)
        sticker = InputSticker(sticker=item["upload"], format=item["kind"], emoji_list=[item["emoji"]])

        async def mutate():
            if not await self.active(job["id"]):
                return False
            try:
                live = await self.bot.get_sticker_set(name=name)
            except TelegramBadRequest as exc:
                if "STICKERSET_INVALID" not in str(exc).upper():
                    raise
                if not await self.active(job["id"]):
                    return False
                ok = await self.bot.create_new_sticker_set(
                    user_id=job["user_id"],
                    name=name,
                    title=title,
                    stickers=[sticker],
                    sticker_type="custom_emoji",
                )
            else:
                if not await self.active(job["id"]):
                    return False
                if live.sticker_type != "custom_emoji":
                    raise ValueError("Конфликт имени набора.")
                if any(s.file_unique_id == item["upload_unique"] for s in live.stickers):
                    return True
                if len(live.stickers) >= 200:
                    raise ValueError("Набор заполнен (200 эмодзи).")
                ok = await self.bot.add_sticker_to_set(user_id=job["user_id"], name=name, sticker=sticker)
            if not ok:
                raise ValueError("Telegram не подтвердил публикацию.")
            return True

        if await retry(mutate):
            await self.db.save_pack(job["user_id"], name, title, self.bot.id)
            return True
        return False

    async def progress(self, job, payload, final=False):
        done = sum(i["status"] == "done" for i in payload["items"])
        failed = sum(i["status"] == "error" for i in payload["items"])
        total = len(payload["items"])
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
            detail += "\n" + "\n".join(
                f"https://t.me/addemoji/{self.pack_name(job, part)}"
                for part in sorted(
                    {idx // 200 for idx, i in enumerate(payload["items"]) if i["status"] == "done"}
                )
            )
            errors = [f"#{n + 1}: {i['error']}" for n, i in enumerate(payload["items"]) if i.get("error")]
            detail += "\n" + "\n".join(errors[:5])
        rows = (
            [[("Отменить создание", f"importcancel:{job['id']}", "danger")]]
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
                    if "upload" not in item:
                        with tempfile.TemporaryDirectory(prefix="emoji-import-") as directory:
                            buffer = LimitedBuffer(self.settings.max_file_mb * 1024**2)
                            await retry(
                                lambda item=item, buffer=buffer: self.download(item["file_id"], buffer)
                            )
                            source = (
                                Path(directory)
                                / {"static": "input.webp", "animated": "input.tgs", "video": "input.webm"}[
                                    item["kind"]
                                ]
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
                if time.monotonic() - updated >= 3:
                    await self.progress(job, payload)
                    updated = time.monotonic()
            if await self.active(job["id"]):
                state = "failed" if any(i["status"] == "error" for i in payload["items"]) else "done"
                await self.db.execute(
                    "UPDATE import_jobs SET status=? WHERE id=? AND status='running'", (state, job["id"])
                )
        except asyncio.CancelledError:
            raise  # running jobs recover at startup
        except Exception as exc:  # noqa: BLE001 - persist job failure before notifying
            logger.warning("Import interrupted: %s", type(exc).__name__)
            await self.db.execute(
                "UPDATE import_jobs SET status='failed' WHERE id=? AND status='running'", (job["id"],)
            )
        await self.progress(job, payload, final=True)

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
