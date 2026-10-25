"""Photo album processing with persistent per-item results and selective retries."""

import asyncio
import io
import json
import logging
import time

from aiogram.exceptions import TelegramAPIError
from aiogram.types import BufferedInputFile, InputMediaPhoto
from PIL import Image, ImageDraw

from bot import templates as ui
from bot.keyboards import keyboard
from utils.files import LimitedBuffer

logger = logging.getLogger(__name__)


def contact_sheet(records):
    columns = min(5, len(records))
    sheet = Image.new("RGB", (columns * 120, ((len(records) + columns - 1) // columns) * 130), "#f0f2f5")
    draw = ImageDraw.Draw(sheet)
    for offset, (number, path) in enumerate(records):
        x, y = (offset % columns) * 120, (offset // columns) * 130
        with Image.open(path) as source:
            image = source.convert("RGBA")
            image.thumbnail((100, 100))
            sheet.paste(image, (x + 10 + (100 - image.width) // 2, y + 5), image)
        draw.text((x + 10, y + 110), str(number), fill="#323842")
    with io.BytesIO() as stream:
        sheet.save(stream, "PNG")
        return stream.getvalue()


class PhotoAlbum:
    def __init__(self, bot, db, instant, settings):
        self.bot, self.db, self.instant, self.settings = bot, db, instant, settings

    async def save(self, job, payload):
        await self.db.execute(
            "UPDATE photo_albums SET payload=? WHERE id=?", (json.dumps(payload), job["id"])
        )

    async def create(self, messages):
        first = messages[0]
        if len(messages) > 10:
            raise ValueError("Отправьте альбом до 10 фото.")
        items = []
        for message in messages:
            file = message.photo[-1] if message.photo else message.document
            supported = bool(message.photo) or bool(
                file and file.mime_type in {"image/png", "image/jpeg", "image/webp"}
            )
            items.append(
                {
                    "file_id": file.file_id if file else None,
                    "size": file.file_size if file else None,
                    "supported": supported,
                }
            )
        rows = await self.db.rows(
            "SELECT * FROM photo_albums WHERE user_id=? AND bot_id=? AND chat_id=? AND media_group=?",
            (first.from_user.id, self.bot.id, first.chat.id, first.media_group_id),
        )
        if rows:
            return await self.run(rows[0])
        from services.task_context import current_task

        context = current_task.get()
        status = None
        if context:
            from aiogram.types import Message

            row = await context["manager"].get(context["row"]["id"])
            if row["message_id"]:
                status = Message(message_id=row["message_id"], date=first.date, chat=first.chat).as_(self.bot)
                context["owns_status"] = True
        status = status or await first.answer(
            ui.notice("Обработка альбома", f"Обработано 0 из {len(items)}", "processing")
        )
        jid = await self.db.execute(
            "INSERT INTO photo_albums(user_id,bot_id,media_group,chat_id,message_id,payload,created) VALUES (?,?,?,?,?,?,?)",
            (
                first.from_user.id,
                self.bot.id,
                first.media_group_id,
                first.chat.id,
                status.message_id,
                json.dumps({"items": items}),
                time.time(),
            ),
        )
        job = (await self.db.rows("SELECT * FROM photo_albums WHERE id=?", (jid,)))[0]
        await self.run(job)

    async def resume(self, uid, jid):
        rows = await self.db.rows(
            "SELECT * FROM photo_albums WHERE id=? AND user_id=? AND bot_id=?", (jid, uid, self.bot.id)
        )
        if not rows:
            raise ValueError("Альбом недоступен. Отправьте фото снова.")
        await self.run(rows[0])

    async def progress(self, job, payload, final=False):
        items = payload["items"]
        ready = [item for item in items if item.get("eid")]
        errors = [f"#{n}: {item['error']}" for n, item in enumerate(items, 1) if item.get("error")]
        detail = f"Обработано {len(ready) + len(errors)} из {len(items)}\nГотово: {len(ready)}"
        rows = []
        if final:
            if ready:
                rows.append(
                    [(f"Добавить {len(ready)} эмодзи в набор", f"choose:{ready[0]['eid']}:batch", "success")]
                )
            if errors:
                detail += "\nОшибки:\n" + "\n".join(errors)
                rows.append([("Повторить неудачные", f"albumretry:{job['id']}", "primary")])
            detail += "\nРезультаты доступны в истории. Оригиналы на сервере не сохраняются."
            rows.append([("История", "history:0"), ("Меню", "home")])
        try:
            await self.bot.edit_message_text(
                chat_id=job["chat_id"],
                message_id=job["message_id"],
                text=ui.notice("Альбом обработан" if final else "Обработка альбома", detail, "photo"),
                parse_mode="HTML",
                reply_markup=keyboard(rows) if rows else None,
            )
            if final:
                from bot.chat_ui import ChatUI

                await ChatUI(self.db, self.bot).forget(job["chat_id"], job["message_id"])
        except TelegramAPIError as exc:
            logger.warning("Album progress delivery failed: %s", type(exc).__name__)

    async def run(self, job):
        payload = json.loads(job["payload"])
        # Successful items are immutable: retries never download or convert them again.
        for item in payload["items"]:
            if not item.get("eid"):
                item.pop("error", None)
        await self.save(job, payload)
        await self.progress(job, payload)
        updated = time.monotonic()
        for item_number, item in enumerate(payload["items"]):
            if item.get("eid"):
                continue
            from services.task_context import current_task

            if current_task.get():
                current_task.get()["item_key"] = f"album:{job['id']}:{item_number}"
            try:
                if not item["supported"]:
                    raise ValueError("Для альбома отправьте статичные фото, PNG, JPEG или WEBP.")
                if item["size"] is None or item["size"] > self.settings.max_file_mb * 1024**2:
                    raise ValueError(f"Максимальный размер файла — {self.settings.max_file_mb} МиБ.")
                with LimitedBuffer(self.settings.max_file_mb * 1024**2) as buffer:
                    await self.bot.download(
                        item["file_id"], destination=buffer, timeout=self.settings.media_timeout
                    )
                    item["eid"] = await self.instant.create(
                        job["user_id"],
                        buffer.getvalue(),
                        f"album:{job['id']}",
                        source_file_id=item["file_id"],
                    )
            except Exception as exc:  # noqa: BLE001 - isolate individual photos
                logger.warning("Album photo failed: %s", type(exc).__name__)
                item["error"] = (
                    str(exc)[:180]
                    if isinstance(exc, ValueError)
                    else "Не удалось обработать. Повторите попытку."
                )
            await self.save(job, payload)
            if time.monotonic() - updated >= 3:
                await self.progress(job, payload)
                updated = time.monotonic()
        records = []
        for number, item in enumerate(payload["items"], 1):
            if item.get("eid"):
                record = await self.db.emoji(job["user_id"], item["eid"])
                records.append((number, record["result"]))
        if records:
            try:
                image = BufferedInputFile(
                    await asyncio.to_thread(contact_sheet, records), filename="album.png"
                )
                if payload.get("preview_id"):
                    await self.bot.edit_message_media(
                        chat_id=job["chat_id"],
                        message_id=payload["preview_id"],
                        media=InputMediaPhoto(
                            media=image, caption="Предпросмотр альбома · номера исходных фото"
                        ),
                    )
                else:
                    preview = await self.bot.send_photo(
                        chat_id=job["chat_id"],
                        photo=image,
                        caption="Предпросмотр альбома · номера исходных фото",
                    )
                    payload["preview_id"] = preview.message_id
                    await self.save(job, payload)
            except (TelegramAPIError, OSError) as exc:
                logger.warning("Album preview delivery failed: %s", type(exc).__name__)
        await self.progress(job, payload, final=True)
