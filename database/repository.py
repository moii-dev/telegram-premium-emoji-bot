import asyncio
import json
import time
from contextlib import asynccontextmanager

import aiosqlite


class Database:
    def __init__(self, path):
        self.path = path
        self.lock = asyncio.Lock()

    async def open(self):
        self.conn = await aiosqlite.connect(self.path)
        self.conn.row_factory = aiosqlite.Row
        await self.conn.executescript("""
            PRAGMA journal_mode=WAL;
            PRAGMA foreign_keys=ON;
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY, options TEXT NOT NULL DEFAULT '{}', created REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS emojis (
                id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL REFERENCES users(id),
                source TEXT NOT NULL, result TEXT NOT NULL, options TEXT NOT NULL,
                batch TEXT, created REAL NOT NULL);
            CREATE INDEX IF NOT EXISTS history_idx ON emojis(user_id, id DESC);
            CREATE INDEX IF NOT EXISTS album_idx ON emojis(user_id, batch, id);
            CREATE TABLE IF NOT EXISTS photo_albums (
                id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, bot_id INTEGER NOT NULL,
                media_group TEXT NOT NULL, chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL,
                payload TEXT NOT NULL, created REAL NOT NULL,
                UNIQUE(user_id, bot_id, chat_id, media_group));
            CREATE TABLE IF NOT EXISTS packs (
                id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL REFERENCES users(id),
                name TEXT NOT NULL UNIQUE, title TEXT NOT NULL, bot_id INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS fsm (
                key TEXT PRIMARY KEY, state TEXT, data TEXT NOT NULL DEFAULT '{}');
            CREATE TABLE IF NOT EXISTS pending_packs (
                name TEXT PRIMARY KEY, user_id INTEGER NOT NULL, title TEXT NOT NULL,
                bot_id INTEGER NOT NULL, created REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS default_packs (
                user_id INTEGER NOT NULL, bot_id INTEGER NOT NULL, pack_id INTEGER NOT NULL,
                PRIMARY KEY(user_id, bot_id));
            CREATE TABLE IF NOT EXISTS publications (
                user_id INTEGER NOT NULL, emoji_id INTEGER NOT NULL, pack_id INTEGER NOT NULL,
                PRIMARY KEY(user_id, emoji_id, pack_id));
            CREATE TABLE IF NOT EXISTS import_jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, bot_id INTEGER NOT NULL,
                source TEXT NOT NULL, chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'queued', payload TEXT NOT NULL,
                UNIQUE(user_id, bot_id, source));
            CREATE TABLE IF NOT EXISTS import_confirmations (
                id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
                source TEXT NOT NULL, split INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS sticker_uploads (
                user_id INTEGER NOT NULL, bot_id INTEGER NOT NULL, digest TEXT NOT NULL,
                file_id TEXT NOT NULL, file_unique_id TEXT NOT NULL,
                PRIMARY KEY(user_id, bot_id, digest));
        """)
        await self.conn.execute("CREATE TABLE IF NOT EXISTS migrations (name TEXT PRIMARY KEY)")
        cursor = await self.conn.execute("INSERT OR IGNORE INTO migrations VALUES ('preserve_background_v2')")
        if cursor.rowcount:
            # Old defaults enabled segmentation without per-user consent. Reset them once.
            await self.conn.execute("UPDATE users SET options='{}'")
        await self.conn.commit()

    @asynccontextmanager
    async def transaction(self):
        async with self.lock:
            try:
                yield self.conn
                await self.conn.commit()
            except BaseException:
                await self.conn.rollback()
                raise

    async def execute(self, sql, args=()):
        async with self.transaction() as conn:
            cursor = await conn.execute(sql, args)
            return cursor.lastrowid

    async def rows(self, sql, args=()):
        async with self.lock:
            cursor = await self.conn.execute(sql, args)
            return [dict(row) for row in await cursor.fetchall()]

    async def user(self, uid):
        await self.execute("INSERT OR IGNORE INTO users(id,created) VALUES (?,?)", (uid, time.time()))

    async def options(self, uid):
        await self.user(uid)
        return json.loads((await self.rows("SELECT options FROM users WHERE id=?", (uid,)))[0]["options"])

    async def set_options(self, uid, options):
        await self.user(uid)
        await self.execute("UPDATE users SET options=? WHERE id=?", (json.dumps(options), uid))

    async def add_emoji(self, uid, source, result, options, batch=None):
        from services.task_context import current_task

        await self.user(uid)
        context = current_task.get()
        if context:
            # History insertion and queue checkpoint commit together, closing the restart window.
            key = json.dumps([context.get('item_key'), source, result, batch], sort_keys=True)
            async with self.transaction() as conn:
                cursor = await conn.execute(
                    "SELECT emoji_id FROM task_results WHERE task_id=? AND result_key=?",
                    (context["row"]["id"], key),
                )
                existing = await cursor.fetchone()
                if existing:
                    return existing["emoji_id"]
                cursor = await conn.execute(
                    "INSERT INTO emojis(user_id,source,result,options,batch,created) VALUES (?,?,?,?,?,?)",
                    (uid, source, result, json.dumps(options), batch, time.time()),
                )
                eid = cursor.lastrowid
                await conn.execute(
                    "INSERT INTO task_results VALUES (?,?,?)", (context["row"]["id"], key, eid)
                )
                await conn.execute(
                    "UPDATE processing_tasks SET input_file=?,output_file=? WHERE id=?",
                    (source, result, context["row"]["id"]),
                )
                return eid
        return await self.execute(
            "INSERT INTO emojis(user_id,source,result,options,batch,created) VALUES (?,?,?,?,?,?)",
            (uid, source, result, json.dumps(options), batch, time.time()),
        )

    async def emoji(self, uid, eid):
        rows = await self.rows("SELECT * FROM emojis WHERE id=? AND user_id=?", (eid, uid))
        if not rows:
            raise ValueError("Изображение не найдено или срок хранения истёк. Отправьте фото снова.")
        return rows[0]

    async def history(self, uid, offset=0):
        return await self.rows(
            "SELECT * FROM emojis WHERE user_id=? ORDER BY id DESC LIMIT 10 OFFSET ?", (uid, offset)
        )

    async def batch(self, uid, batch):
        return await self.rows("SELECT * FROM emojis WHERE user_id=? AND batch=? ORDER BY id", (uid, batch))

    async def packs(self, uid, bot_id):
        return await self.rows(
            "SELECT * FROM packs WHERE user_id=? AND bot_id=? ORDER BY id DESC", (uid, bot_id)
        )

    async def pack(self, uid, pid, bot_id):
        rows = await self.rows(
            "SELECT * FROM packs WHERE id=? AND user_id=? AND bot_id=?", (pid, uid, bot_id)
        )
        if not rows:
            raise ValueError("Этот набор недоступен.")
        return rows[0]

    async def save_pack(self, uid, name, title, bot_id):
        await self.user(uid)
        await self.execute(
            "INSERT OR IGNORE INTO packs(user_id,name,title,bot_id) VALUES (?,?,?,?)",
            (uid, name, title, bot_id),
        )

    async def close(self):
        await self.conn.close()
