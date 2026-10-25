import asyncio
import hashlib
import json
import re

from services.pack_naming import DEFAULT_TITLE, pack_title


class StickerPackImporter:
    def __init__(self, bot, db, batch):
        self.bot, self.db, self.batch = bot, db, batch
        self.lock = asyncio.Lock()

    @staticmethod
    def name(link):
        match = re.fullmatch(
            r"(?:https?://)?(?:t\.me|telegram\.me)/addstickers/([A-Za-z][A-Za-z0-9_]{0,63})/?", link.strip()
        )
        if not match:
            raise ValueError("Отправьте ссылку https://t.me/addstickers/имя_набора.")
        return match[1]

    async def inspect(self, link):
        pack = await self.bot.get_sticker_set(name=self.name(link))
        if pack.sticker_type != "regular" or not pack.stickers:
            raise ValueError("Нужен непустой обычный стикерпак.")
        return pack

    async def enqueue(
        self, uid, source, chat_id, message_id, permission=False, split=False, title=None, target_session=None
    ):
        async with self.lock:
            return await self._enqueue(
                uid, source, chat_id, message_id, permission, split, title, target_session
            )

    async def _enqueue(self, uid, source, chat_id, message_id, permission, split, title, target_session=None):
        if not permission:
            raise ValueError("Подтвердите разрешение на преобразование и повторную публикацию.")
        source_key = source.lower()
        session = None
        if target_session is not None:
            session = await self.batch.workspace.session(uid, target_session)
            if session["cancelled"]:
                raise ValueError("Добавление отменено.")
            source_key += f":session:{target_session}"
        if title is not None:
            source_key += ":" + hashlib.sha256(title.encode()).hexdigest()[:16]
        existing = await self.db.rows(
            "SELECT id FROM import_jobs WHERE user_id=? AND bot_id=? AND source=?",
            (uid, self.bot.id, source_key),
        )
        if (
            not existing
            and len(
                await self.db.rows(
                    "SELECT id FROM import_jobs WHERE bot_id=? AND status IN ('queued','running')",
                    (self.bot.id,),
                )
            )
            >= self.batch.settings.max_pending_jobs
        ):
            raise ValueError("Очередь заполнена. Попробуйте позже.")
        pack = await self.inspect("https://t.me/addstickers/" + source)
        if len(pack.stickers) > 200 and not split:
            raise ValueError("Подтвердите разделение на наборы по 200 эмодзи.")
        if session:
            count = 0
            if session["pack_id"]:
                _, live = await self.batch.workspace.stickers.get(uid, session["pack_id"])
                count = len(live.stickers)
            if count + len(pack.stickers) > 200:
                raise ValueError(
                    f"Недостаточно места: в наборе {count}, стикеров {len(pack.stickers)}, лимит 200."
                )
        # Metadata only: binary media is downloaded one sticker at a time by workers.
        payload = {
            "title": title if title is not None else DEFAULT_TITLE,
            "items": [
                {
                    "file_id": s.file_id,
                    "unique": s.file_unique_id,
                    "kind": "animated" if s.is_animated else "video" if s.is_video else "static",
                    "emoji": s.emoji or "🙂",
                    "status": "pending",
                }
                for s in pack.stickers
            ],
        }
        if session:
            payload["target_session"] = target_session
        pack_title(
            payload["title"],
            self.batch.username,
            (len(pack.stickers) + 199) // 200 if len(pack.stickers) > 200 else None,
        )
        await self.db.user(uid)
        await self.db.execute(
            "INSERT OR IGNORE INTO import_jobs(user_id,bot_id,source,chat_id,message_id,payload) VALUES (?,?,?,?,?,?)",
            (uid, self.bot.id, source_key, chat_id, message_id, json.dumps(payload)),
        )
        job = (
            await self.db.rows(
                "SELECT * FROM import_jobs WHERE user_id=? AND bot_id=? AND source=?",
                (uid, self.bot.id, source_key),
            )
        )[0]
        if job["status"] in {"cancelled", "failed"}:
            await self.db.execute(
                "UPDATE import_jobs SET status='queued',chat_id=?,message_id=? WHERE id=?",
                (chat_id, message_id, job["id"]),
            )
            job["status"] = "queued"
            job["chat_id"], job["message_id"] = chat_id, message_id
        if self.batch.queue and job["status"] == "queued":
            try:
                await self.batch.schedule(job)
            except ValueError:
                await self.db.execute(
                    "UPDATE import_jobs SET status='failed' WHERE id=? AND status='queued'", (job["id"],)
                )
                raise
        self.batch.wake.set()
        return job["id"]
