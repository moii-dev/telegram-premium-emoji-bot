"""Durable mosaic publication and row-major composition, including duplicate tiles."""

import hashlib
import io
import json
import secrets
import time
import zipfile
from html import escape

from aiogram.exceptions import TelegramBadRequest
from aiogram.types import BufferedInputFile, InputSticker, MessageEntity

from bot.keyboards import keyboard
from services.cpu_runner import run_cpu
from services.pack_naming import pack_title, technical_name
from services.task_context import current_task
from services.task_queue import TaskType
from utils.files import LimitedBuffer


def actions(rid):
    return keyboard([
        [("Отправить композицию / продолжить", f"mosaicresume:{rid}")],
        [("Изменить сетку", f"mosaicgrid:{rid}")],
        [("Другое фото", "mosaicstart:0"), ("Главное меню", "home")],
    ])


def composition(cells, cols):
    text, entities, offset = "", [], 0
    for i, cell in enumerate(cells):
        if i and i % cols == 0:
            text += "\n"
            offset += 1
        fallback = cell.get("emoji") or "🟦"
        length = len(fallback.encode("utf-16-le")) // 2
        entities.append(MessageEntity(type="custom_emoji", offset=offset, length=length,
                                      custom_emoji_id=cell["id"]))
        text += fallback
        offset += length
    return text, entities


class Mosaic:
    def __init__(self, bot, db, settings, username, queue):
        self.bot, self.db, self.settings, self.username, self.queue = bot, db, settings, username, queue

    async def initialize(self):
        await self.db.execute("""CREATE TABLE IF NOT EXISTS mosaic_renders (
            id TEXT PRIMARY KEY, user_id INTEGER NOT NULL, bot_id INTEGER NOT NULL,
            created REAL NOT NULL, payload TEXT NOT NULL, uploads TEXT NOT NULL DEFAULT '{}',
            pack_name TEXT, cells TEXT, composition_message INTEGER, preview_ready INTEGER NOT NULL DEFAULT 0)""")
        self.queue.handlers[TaskType.MOSAIC] = self.process
        self.queue.cleanup_callbacks.append(self.purge_sources)
        await self.purge_sources()

    async def purge_sources(self):
        # Keep compositions/pack links; expire only this feature's source references and upload cache.
        await self.db.execute("""UPDATE mosaic_renders SET payload=json_remove(payload,'$.file_id'), uploads='{}'
            WHERE created<? AND id NOT IN (
                SELECT json_extract(payload,'$.render_id') FROM processing_tasks
                WHERE task_type='MOSAIC' AND status IN ('PENDING','PROCESSING')
                AND json_extract(payload,'$.render_id') IS NOT NULL)""",
            (time.time() - self.settings.task_max_age_seconds,))

    async def get(self, uid, rid):
        rows = await self.db.rows("SELECT * FROM mosaic_renders WHERE id=? AND user_id=? AND bot_id=?",
                                  (rid, uid, self.bot.id))
        if not rows:
            raise ValueError("Мозаика недоступна. Отправьте фото снова.")
        return rows[0]

    async def create(self, uid, payload):
        await self.purge_sources()
        rid = secrets.token_hex(8)
        await self.db.user(uid)
        await self.db.execute("INSERT INTO mosaic_renders(id,user_id,bot_id,created,payload) VALUES (?,?,?,?,?)",
                              (rid, uid, self.bot.id, time.time(), json.dumps(payload)))
        return rid

    async def enqueue(self, uid, chat_id, rid, publish=False, resume=False):
        render = await self.get(uid, rid)
        payload = json.loads(render["payload"])
        if publish and not render["preview_ready"]:
            raise ValueError("Сначала дождитесь предпросмотра или выберите сетку заново.")
        if time.time() - render["created"] > self.settings.task_max_age_seconds and not render["cells"]:
            raise ValueError("Срок хранения исходника истёк. Отправьте фото снова.")
        active = await self.db.rows(
            "SELECT * FROM processing_tasks WHERE bot_id=? AND user_id=? AND task_type='MOSAIC' "
            "AND status IN ('PENDING','PROCESSING')", (self.bot.id, uid))
        if any(json.loads(r["payload"]).get("render_id") == rid for r in active):
            raise ValueError("Эта мозаика уже в очереди. Дождитесь результата.")
        key = f"mosaic:{rid}:{publish}:" + (secrets.token_hex(6) if resume else "initial")
        row, created = await self.queue.enqueue(uid, chat_id, TaskType.MOSAIC,
            {"render_id": rid, "publish": publish}, key, ready=False)
        if not created:
            raise ValueError("Эта кнопка уже использована. Нажмите «Продолжить» под результатом.")
        from bot.queue import buttons

        try:
            sent = await self.bot.send_message(chat_id, "Мозаика в очереди. Можно отменить задачу.",
                                               reply_markup=buttons(row["id"]))
            await self.db.execute("UPDATE processing_tasks SET message_id=? WHERE id=?",
                                  (sent.message_id, row["id"]))
        finally:
            await self.db.execute("UPDATE processing_tasks SET available_at=0 WHERE id=?", (row["id"],))
            self.queue.wake.set()
        return payload

    async def checkpoint(self, task_id):
        # All mosaic mutations are reconciled by deterministic set name and remote unique IDs.
        await self.db.execute("UPDATE processing_tasks SET mutation_uncertain=0 WHERE id=?", (task_id,))

    async def save_uploads(self, rid, uploads):
        await self.db.execute("UPDATE mosaic_renders SET uploads=? WHERE id=?", (json.dumps(uploads), rid))

    async def resolve_tile(self, rid, uploads, upload, live):
        """Telegram re-encodes custom emoji and changes the upload's file_unique_id.

        Reconcile the single new sticker against the durable pre-mutation snapshot,
        including when the API succeeded but its response or our checkpoint was lost.
        """
        by_unique = {s.file_unique_id: s for s in live.stickers}
        remote = upload.get("remote_unique")
        if not remote:
            remote = next((u["remote_unique"] for u in uploads.values()
                           if u["unique"] == upload["unique"] and u.get("remote_unique")), None)
        if remote:
            if remote not in by_unique:
                raise ValueError("Состав мозаики изменён вручную. Создайте новую мозаику.")
        elif upload["unique"] in by_unique:
            remote = upload["unique"]  # Compatible Bot API servers may retain the ID.
        elif "pending_before" in upload:
            added = [s for s in live.stickers if s.file_unique_id not in upload["pending_before"]]
            if len(added) > 1:
                raise ValueError("Во время создания состав набора изменился. Создайте новую мозаику.")
            if added:
                remote = added[0].file_unique_id
        if remote:
            upload["remote_unique"] = remote
            upload.pop("pending_before", None)
            await self.save_uploads(rid, uploads)
            return by_unique[remote]
        return None

    async def process(self, task, job):
        render = await self.get(task["user_id"], job["render_id"])
        rid = render["id"]
        payload = json.loads(render["payload"])
        if job["publish"] and render["cells"]:
            await self.deliver(task, render)
            return
        raw = LimitedBuffer(self.settings.max_file_mb * 1024**2)
        await self.bot.download(payload["file_id"], destination=raw)
        archive = await run_cpu(raw.getvalue(), self.settings, "mosaic", payload)
        with zipfile.ZipFile(io.BytesIO(archive)) as files:
            if not job["publish"]:
                await self.bot.send_photo(task["chat_id"], BufferedInputFile(files.read("preview.png"), "mosaic.png"),
                    caption=f"Сетка {payload['cols']}×{payload['rows']}. "
                    "Шахматные поля будут прозрачными. Межстрочные зазоры зависят от Telegram.\n"
                    "После создания скопируйте сообщение с эмодзи и вставьте в переписку (нужен Premium).",
                    reply_markup=keyboard([
                        [("Создать набор и композицию", f"mosaicpublish:{rid}", "success")],
                        [("Изменить сетку / поля", f"mosaicgrid:{rid}")],
                        [("Отмена", "home", "danger")],
                    ]))
                await self.db.execute("UPDATE mosaic_renders SET preview_ready=1 WHERE id=?", (rid,))
                return
            await self.publish(task, render, payload, files)

    async def publish(self, task, render, payload, files):
        uid, rid = task["user_id"], render["id"]
        name = technical_name(self.username, f"mosaic:{self.bot.id}:{uid}:{rid}")
        await self.db.execute("UPDATE mosaic_renders SET pack_name=? WHERE id=?", (name, rid))
        uploads = json.loads(render["uploads"])
        count = payload["cols"] * payload["rows"]
        for i in range(count):
            if str(i) not in uploads:
                raw = files.read(f"{i}.webp")
                digest = hashlib.sha256(raw).hexdigest()
                cached = next((u for u in uploads.values() if u.get("digest") == digest), None)
                if cached:
                    uploads[str(i)] = cached
                else:
                    remote = await self.bot.upload_sticker_file(user_id=uid, sticker_format="static",
                        sticker=BufferedInputFile(raw, "emoji.webp"))
                    uploads[str(i)] = {"file_id": remote.file_id, "unique": remote.file_unique_id, "digest": digest}
                await self.db.execute("UPDATE mosaic_renders SET uploads=? WHERE id=?", (json.dumps(uploads), rid))
            await self.progress(task, i + 1, count * 2)
        try:
            live = await self.bot.get_sticker_set(name=name)
        except TelegramBadRequest as exc:
            if "STICKERSET_INVALID" not in exc.message.upper():
                raise
            uploads['0']["pending_before"] = []
            await self.save_uploads(rid, uploads)
            initial = InputSticker(sticker=uploads['0']['file_id'], format="static", emoji_list=["🟦"])
            await self.bot.create_new_sticker_set(user_id=uid, name=name,
                title=pack_title(payload["title"], self.username), stickers=[initial], sticker_type="custom_emoji")
            live = await self.bot.get_sticker_set(name=name)
        if live.sticker_type != "custom_emoji":
            raise ValueError("Набор с этим именем не является набором Premium Emoji.")
        # Repair partial packs made by the first release, which stopped on tile zero
        # after comparing the upload ID with the re-encoded custom emoji ID.
        if (len(live.stickers) == 1 and not any(u.get("remote_unique") or "pending_before" in u
                                              for u in uploads.values())):
            uploads['0']["pending_before"] = []
            await self.save_uploads(rid, uploads)
        await self.db.save_pack(uid, name, pack_title(payload["title"], self.username), self.bot.id)
        await self.checkpoint(task["id"])
        cells = []
        for i in range(count):
            upload = uploads[str(i)]
            sticker = await self.resolve_tile(rid, uploads, upload, live)
            if not sticker:
                upload["pending_before"] = [s.file_unique_id for s in live.stickers]
                await self.save_uploads(rid, uploads)
                await self.bot.add_sticker_to_set(user_id=uid, name=name,
                    sticker=InputSticker(sticker=upload["file_id"], format="static", emoji_list=["🟦"]))
                live = await self.bot.get_sticker_set(name=name)
                sticker = await self.resolve_tile(rid, uploads, upload, live)
            if not sticker or not sticker.custom_emoji_id:
                raise ValueError("Telegram не вернул фрагмент. Нажмите «Продолжить».")
            cells.append({"id": sticker.custom_emoji_id, "emoji": sticker.emoji or "🟦"})
            await self.checkpoint(task["id"])
            await self.progress(task, count + i + 1, count * 2)
        await self.db.execute("UPDATE mosaic_renders SET cells=? WHERE id=?", (json.dumps(cells), rid))
        await self.deliver(task, await self.get(uid, rid))

    async def progress(self, task, done, total):
        await self.db.execute("UPDATE processing_tasks SET progress=? WHERE id=?", (done * 100 / total, task["id"]))
        if task["message_id"] and (done == 1 or done == total or done % 10 == 0):
            from bot.queue import buttons

            try:
                await self.bot.edit_message_text(chat_id=task["chat_id"], message_id=task["message_id"],
                    text=f"Создаю мозаику: {done * 100 // total}%", reply_markup=buttons(task["id"]))
            except TelegramBadRequest as exc:
                if not any(reason in exc.message.lower() for reason in
                           ("message is not modified", "message to edit not found")):
                    raise

    async def deliver(self, task, render):
        payload = json.loads(render["payload"])
        text, entities = composition(json.loads(render["cells"]), payload["cols"])
        try:
            sent = await self.bot.send_message(task["chat_id"], text, entities=entities, parse_mode=None)
        except TelegramBadRequest as exc:
            reason = exc.message.lower().replace("_", " ")
            if not any(word in reason for word in ("custom emoji", "premium", "emoji id")):
                raise
            raise ValueError("Набор сохранён, но Telegram запретил боту отправлять custom emoji. "
                             "Владельцу бота нужен Premium либо дополнительный username через Fragment. "
                             "После настройки нажмите «Продолжить».") from exc
        actual = [e for e in (sent.entities or []) if e.type == "custom_emoji"]
        if len(actual) != len(entities):
            raise ValueError("Telegram не сохранил custom emoji. Владельцу бота нужен Premium либо "
                             "дополнительный username через Fragment. Набор сохранён; после настройки нажмите «Продолжить».")
        await self.db.execute("UPDATE mosaic_renders SET composition_message=? WHERE id=?",
                              (sent.message_id, render["id"]))
        await self.bot.send_message(task["chat_id"],
            f'<a href="https://t.me/addemoji/{escape(render["pack_name"])}">Открыть набор</a>\n\n'
            "Скопируйте сообщение выше целиком и вставьте в нужный чат — с Premium сохранятся эмодзи и строки. "
            "Обычный текст не сохраняет custom emoji. Если строки переносятся, выберите меньше столбцов. "
            "Зазоры между строками и масштаб зависят от клиента Telegram.",
            parse_mode="HTML", reply_markup=actions(render["id"]))
        context = current_task.get()
        if context:
            context["owns_status"] = True

    async def status(self, row, state):
        if row["task_type"] != TaskType.MOSAIC:
            return False
        if state == "COMPLETED" and row["message_id"]:
            rid = row["dedup_key"].split(":")[1]
            await self.bot.edit_message_text(chat_id=row["chat_id"], message_id=row["message_id"],
                text="Готово. Предпросмотр или композиция — ниже.", reply_markup=actions(rid))
            return True
        if state in {"FAILED", "CANCELLED"}:
            # The queue prunes its payload on finish; locate the durable render via dedup key.
            rid = row["dedup_key"].split(":")[1]
            render = await self.get(row["user_id"], rid)
            link = f'\nhttps://t.me/addemoji/{render["pack_name"]}' if render["pack_name"] else ""
            await self.bot.send_message(row["chat_id"],
                ("Мозаика отменена." if state == "CANCELLED" else "Мозаика приостановлена: " +
                 (row["error_message"] or "Ошибка Telegram")) + link,
                parse_mode=None, reply_markup=actions(rid))
            return True
        return False
