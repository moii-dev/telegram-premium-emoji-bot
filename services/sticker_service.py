import hashlib
import json
import time
from pathlib import Path

from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError, TelegramServerError
from aiogram.types import FSInputFile, InputSticker

from services.pack_naming import pack_title, technical_name


class StickerService:
    def __init__(self, bot, db, username):
        self.bot, self.db, self.username = bot, db, username

    @staticmethod
    def sticker(record):
        if json.loads(record.get("options", "{}")).get("pending_video"):
            raise ValueError("Сначала подготовьте короткий видеофрагмент.")
        suffix = Path(record["result"]).suffix
        fmt = {".webm": "video", ".tgs": "animated"}.get(suffix, "static")
        return InputSticker(
            sticker=FSInputFile(record["result"], filename="emoji" + suffix), format=fmt, emoji_list=["🙂"]
        )

    async def prepare(self, uid, record):
        sticker = self.sticker(record)
        if "id" not in record:
            return sticker, None
        remote = await self.db.rows(
            "SELECT file_id,file_unique_id FROM emoji_media WHERE emoji_id=? AND bot_id=?",
            (record["id"], self.bot.id),
        )
        if remote:
            return sticker.model_copy(update={"sticker": remote[0]["file_id"]}), remote[0]["file_unique_id"]
        from services.batch_processor import retry

        digest = hashlib.sha256(Path(record["result"]).read_bytes()).hexdigest()
        rows = await self.db.rows(
            "SELECT * FROM sticker_uploads WHERE user_id=? AND bot_id=? AND digest=?",
            (uid, self.bot.id, digest),
        )
        if rows:
            uploaded = rows[0]
        else:
            remote = await retry(
                lambda: self.bot.upload_sticker_file(
                    user_id=uid, sticker=sticker.sticker, sticker_format=sticker.format
                )
            )
            await self.db.execute(
                "INSERT OR IGNORE INTO sticker_uploads VALUES (?,?,?,?,?)",
                (uid, self.bot.id, digest, remote.file_id, remote.file_unique_id),
            )
            uploaded = (
                await self.db.rows(
                    "SELECT * FROM sticker_uploads WHERE user_id=? AND bot_id=? AND digest=?",
                    (uid, self.bot.id, digest),
                )
            )[0]
        return sticker.model_copy(update={"sticker": uploaded["file_id"]}), uploaded["file_unique_id"]

    async def create(self, uid, title, records, creation_key=None):
        title = pack_title(title, self.username)
        if not 1 <= len(title) <= 64 or not 1 <= len(records) <= 50:
            raise ValueError("Название: 1–64 символа; новый набор: 1–50 эмодзи.")
        fingerprint = json.dumps([self.bot.id, uid, title, [r["result"] for r in records]]).encode()
        name = technical_name(self.username, f"{self.bot.id}:{uid}:{creation_key}" if creation_key else fingerprint)
        await self.reconcile(uid)
        known = await self.db.rows(
            "SELECT id,name FROM packs WHERE user_id=? AND bot_id=? AND name=?", (uid, self.bot.id, name)
        )
        if known:
            if creation_key:
                await self.add(uid, known[0]["id"], records)
            await self.record_publications(uid, name, records)
            return known[0]["name"]
        pending = await self.db.rows(
            "SELECT name FROM pending_packs WHERE user_id=? AND bot_id=?", (uid, self.bot.id)
        )
        if pending:
            raise ValueError(
                "Остался запрос создания с неизвестным результатом. Откройте «Мои наборы» "
                "через минуту. Если набор не появился, используйте /cancel и повторите позже."
            )
        await self.db.execute(
            "INSERT INTO pending_packs VALUES (?,?,?,?,?)", (name, uid, title, self.bot.id, time.time())
        )
        try:
            prepared = [await self.prepare(uid, r) for r in records]
            ok = await self.bot.create_new_sticker_set(
                user_id=uid,
                name=name,
                title=title,
                stickers=[s for s, _ in prepared],
                sticker_type="custom_emoji",
            )
        except (TelegramNetworkError, TelegramServerError):
            raise  # Keep the reserved name so a lost response can be reconciled.
        except Exception:
            await self.db.execute("DELETE FROM pending_packs WHERE name=?", (name,))
            raise
        if not ok:
            await self.db.execute("DELETE FROM pending_packs WHERE name=?", (name,))
            raise ValueError("Telegram не подтвердил создание набора.")
        # Persist after API success even if subsequent getStickerSet fails on the network.
        await self.db.save_pack(uid, name, title, self.bot.id)
        await self.record_publications(uid, name, records)
        await self.db.execute("DELETE FROM pending_packs WHERE name=?", (name,))
        return name

    async def record_publications(self, uid, name, records):
        packs = await self.db.rows(
            "SELECT id FROM packs WHERE user_id=? AND bot_id=? AND name=?", (uid, self.bot.id, name)
        )
        if packs:
            for record in records:
                if "id" in record:
                    await self.db.execute(
                        "INSERT OR IGNORE INTO publications VALUES (?,?,?)",
                        (uid, record["id"], packs[0]["id"]),
                    )

    async def reconcile(self, uid):
        pending = await self.db.rows(
            "SELECT * FROM pending_packs WHERE user_id=? AND bot_id=?", (uid, self.bot.id)
        )
        for row in pending:
            try:
                live = await self.bot.get_sticker_set(name=row["name"])
            except TelegramBadRequest as exc:
                # Only explicit absence can clear an uncertain creation, after a grace period.
                if "STICKERSET_INVALID" in str(exc).upper() and time.time() - row["created"] > 120:
                    await self.db.execute("DELETE FROM pending_packs WHERE name=?", (row["name"],))
                continue
            if live.sticker_type == "custom_emoji":
                await self.db.save_pack(uid, row["name"], live.title, self.bot.id)
                await self.db.execute("DELETE FROM pending_packs WHERE name=?", (row["name"],))

    async def get(self, uid, pid):
        pack = await self.db.pack(uid, pid, self.bot.id)
        live = await self.bot.get_sticker_set(name=pack["name"])
        if live.sticker_type != "custom_emoji":
            raise ValueError("Набор не является набором кастомных эмодзи.")
        return pack, live

    async def add(self, uid, pid, records):
        pack, live = await self.get(uid, pid)
        records = [
            r
            for r in records
            if "id" not in r
            or not await self.db.rows(
                "SELECT 1 FROM publications WHERE user_id=? AND emoji_id=? AND pack_id=?", (uid, r["id"], pid)
            )
        ]
        if len(live.stickers) + len(records) > 200:
            raise ValueError("В наборе может быть не более 200 эмодзи.")
        added = 0
        for record in records:
            try:
                sticker, unique = await self.prepare(uid, record)
                if unique and any(getattr(s, "file_unique_id", None) == unique for s in live.stickers):
                    await self.record_publications(uid, pack["name"], [record])
                    continue
                ok = await self.bot.add_sticker_to_set(user_id=uid, name=pack["name"], sticker=sticker)
                if not ok:
                    raise ValueError("Telegram не подтвердил добавление.")
                added += 1
                await self.record_publications(uid, pack["name"], [record])
            except Exception as exc:
                raise ValueError(
                    f"Подтверждено {added} из {len(records)} операций добавления. "
                    "Проверьте набор перед повтором; одинаковые эмодзи Telegram не дублирует."
                ) from exc
        return pack["name"]

    async def delete(self, uid, pid, index, expected_unique):
        _, live = await self.get(uid, pid)
        if not 0 <= index < len(live.stickers) or live.stickers[index].file_unique_id != expected_unique:
            raise ValueError("Состав набора изменился. Откройте его заново.")
        if len(live.stickers) <= 1:
            raise ValueError("Последний эмодзи оставьте в наборе; пустой набор не поддерживается этим ботом.")
        ok = await self.bot.delete_sticker_from_set(sticker=live.stickers[index].file_id)
        if not ok:
            raise ValueError("Telegram не подтвердил удаление.")
        await self.db.execute("DELETE FROM publications WHERE user_id=? AND pack_id=?", (uid, pid))

    async def rename(self, uid, pid, title):
        title = pack_title(title, self.username)
        if not 1 <= len(title) <= 64:
            raise ValueError("Название должно содержать 1–64 символа.")
        pack, _ = await self.get(uid, pid)
        ok = await self.bot.set_sticker_set_title(name=pack["name"], title=title)
        if not ok:
            raise ValueError("Telegram не подтвердил переименование.")
        await self.db.execute("UPDATE packs SET title=? WHERE id=?", (title, pid))
