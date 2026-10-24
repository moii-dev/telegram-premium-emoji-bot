import secrets
import time

from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError, TelegramServerError
from aiogram.types import FSInputFile, InputSticker


class StickerService:
    def __init__(self, bot, db, username):
        self.bot, self.db, self.username = bot, db, username

    @staticmethod
    def sticker(record):
        return InputSticker(
            sticker=FSInputFile(record["result"], filename="emoji.png"), format="static", emoji_list=["🙂"]
        )

    async def create(self, uid, title, records):
        if not 1 <= len(title) <= 64 or not 1 <= len(records) <= 50:
            raise ValueError("Название: 1–64 символа; новый набор: 1–50 эмодзи.")
        suffix = f"_by_{self.username}"
        name = (f"emoji{uid:x}{secrets.token_hex(6)}"[: 64 - len(suffix)]) + suffix
        await self.reconcile(uid)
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
            ok = await self.bot.create_new_sticker_set(
                user_id=uid,
                name=name,
                title=title,
                stickers=[self.sticker(r) for r in records],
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
        await self.db.execute("DELETE FROM pending_packs WHERE name=?", (name,))
        return name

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
        if len(live.stickers) + len(records) > 200:
            raise ValueError("В наборе может быть не более 200 эмодзи.")
        added = 0
        for record in records:
            try:
                ok = await self.bot.add_sticker_to_set(
                    user_id=uid, name=pack["name"], sticker=self.sticker(record)
                )
                if not ok:
                    raise ValueError("Telegram не подтвердил добавление.")
                added += 1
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

    async def rename(self, uid, pid, title):
        if not 1 <= len(title) <= 64:
            raise ValueError("Название должно содержать 1–64 символа.")
        pack, _ = await self.get(uid, pid)
        ok = await self.bot.set_sticker_set_title(name=pack["name"], title=title)
        if not ok:
            raise ValueError("Telegram не подтвердил переименование.")
        await self.db.execute("UPDATE packs SET title=? WHERE id=?", (title, pid))
