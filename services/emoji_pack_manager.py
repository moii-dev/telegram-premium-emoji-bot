import asyncio


class EmojiPackManager:
    def __init__(self, stickers):
        self.stickers = stickers
        self.db = stickers.db
        self.lock = asyncio.Lock()

    async def default(self, uid):
        rows = await self.db.rows(
            "SELECT pack_id FROM default_packs WHERE user_id=? AND bot_id=?",
            (uid, self.stickers.bot.id),
        )
        return rows[0]["pack_id"] if rows else None

    async def set_default(self, uid, pid):
        await self.db.pack(uid, pid, self.stickers.bot.id)
        await self.db.execute(
            "INSERT OR REPLACE INTO default_packs VALUES (?,?,?)", (uid, self.stickers.bot.id, pid)
        )

    async def add_default(self, uid, eid):
        async with self.lock:
            pid = await self.default(uid)
            if pid is None:
                return None
            record = await self.db.emoji(uid, eid)
            pack = await self.db.pack(uid, pid, self.stickers.bot.id)
            if not await self.db.rows(
                "SELECT 1 FROM publications WHERE user_id=? AND emoji_id=? AND pack_id=?", (uid, eid, pid)
            ):
                await self.stickers.add(uid, pid, [record])
                await self.db.execute("INSERT OR IGNORE INTO publications VALUES (?,?,?)", (uid, eid, pid))
            return pack["name"]
