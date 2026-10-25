import asyncio
import hashlib
import json
import logging
import os
import secrets
import time
from pathlib import Path

from services.task_context import current_task

logger = logging.getLogger(__name__)


def atomic_write(path, data):
    temporary = path.with_name(path.name + "." + secrets.token_hex(8) + ".tmp")
    try:
        temporary.write_bytes(data)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


class EmojiService:
    def __init__(self, db, processor, settings, bot=None):
        self.db, self.processor, self.settings = db, processor, settings
        self.bot = bot
        self.root = settings.data_dir / "images-v2"
        self.root.mkdir(parents=True, exist_ok=True)
        self.slots = asyncio.Semaphore(settings.max_concurrent_jobs)
        self._inflight = {}
        self._uploads = 0
        self.db.media_loader = self.ensure_result

    async def create(self, uid, raw, options, batch=None, source_file_id=None, source_reference=None):
        if len(raw) > self.settings.max_file_mb * 1024**2:
            raise ValueError("Файл слишком большой.")
        content_hash = hashlib.sha256(raw)
        signature = json.dumps(
            [self.processor.VERSION, self.settings.rembg_model, options.dict()], sort_keys=True
        ).encode()
        # Keep the existing cache key without allocating another copy of the upload.
        cache_hash = content_hash.copy()
        cache_hash.update(signature)
        key = cache_hash.hexdigest()
        source = "telegram:" + source_file_id if source_file_id else source_reference or ""
        result = self.root / (key + ".png")
        if current_task.get():
            # Queue cancellation owns its subprocess; don't leave shielded CPU work alive.
            await self._prepare(raw, options, result)
        else:
            task = self._shared_task(self._inflight, key, self._prepare, raw, options, result)
            await asyncio.shield(task)
        return await self.save_result(uid, source, result, options.dict(), batch)

    async def save_result(self, uid, source, result, options, batch=None):
        self._uploads += 1
        try:
            return await self._save_result(uid, source, result, options, batch)
        finally:
            self._uploads -= 1

    async def _save_result(self, uid, source, result, options, batch=None):
        remote = None
        if self.bot:
            from aiogram.types import FSInputFile

            remote = await self.bot.upload_sticker_file(
                user_id=uid, sticker=FSInputFile(result),
                sticker_format={".webm": "video", ".tgs": "animated"}.get(result.suffix, "static"),
            )
        media = (self.bot.id, remote.file_id, remote.file_unique_id) if remote else None
        return await self.db.add_emoji(uid, source, str(result), options, batch, media=media)

    async def source_media(self, record, verified=True):
        """Row of emoji_source_media (originals only; results live in emoji_media)."""
        if not self.bot:
            return None
        sql = "SELECT * FROM emoji_source_media WHERE emoji_id=? AND bot_id=?"
        if verified:
            sql += " AND verified_at IS NOT NULL"
        rows = await self.db.rows(sql, (record["id"], self.bot.id))
        return rows[0] if rows else None

    async def source_file_id(self, record):
        """Telegram file_id of the original: native ``telegram:`` reference or migrated legacy file."""
        source = record["source"]
        if source.startswith("telegram:"):
            return source.removeprefix("telegram:")
        row = await self.source_media(record)
        return row["file_id"] if row else None

    async def source_suffix(self, record):
        suffix = json.loads(record["options"]).get("source_suffix")
        if suffix:
            return suffix
        if record["source"].startswith("telegram:"):
            return ""
        row = await self.source_media(record, verified=False)
        return row["suffix"] if row else Path(record["source"]).suffix

    async def _download_original(self, file_id, expected_sha256=None):
        from utils.files import LimitedBuffer

        if not self.bot:
            raise ValueError("Для загрузки оригинала нужен Telegram. Отправьте файл снова.")
        with LimitedBuffer(self.settings.max_file_mb * 1024**2) as buffer:
            await self.bot.download(file_id, destination=buffer, timeout=self.settings.media_timeout)
            data = buffer.getvalue()
        if expected_sha256 and hashlib.sha256(data).hexdigest() != expected_sha256:
            raise ValueError("Оригинал в Telegram не совпал с сохранённым. Отправьте файл снова.")
        return data

    async def source_bytes(self, record):
        source = record["source"]
        if source.startswith("telegram:"):
            return await self._download_original(source.removeprefix("telegram:"))
        if source:
            path = Path(source)
            # Legacy compatibility: a file still on disk is read as before, without network.
            if await asyncio.to_thread(path.is_file):
                return await asyncio.to_thread(path.read_bytes)
            row = await self.source_media(record)
            if row:
                return await self._download_original(row["file_id"], row["sha256"])
        raise ValueError("Оригинал не хранится на сервере. Отправьте файл снова.")
    async def ensure_result(self, record):
        path = Path(record["result"])
        if path.is_file():
            if path.parent.resolve() == self.root.resolve():
                path.touch()
            return
        if not self.bot or path.parent.resolve() != self.root.resolve():
            return
        rows = await self.db.rows(
            "SELECT file_id FROM emoji_media WHERE emoji_id=? AND bot_id=?", (record["id"], self.bot.id)
        )
        if rows:
            from utils.files import LimitedBuffer

            with LimitedBuffer(512 * 1024) as buffer:
                await self.bot.download(rows[0]["file_id"], destination=buffer,
                                        timeout=self.settings.media_timeout)
                atomic_write(path, buffer.getvalue())

    def _shared_task(self, registry, key, operation, *args):
        task = registry.get(key)
        if task is None:
            task = asyncio.create_task(operation(*args))
            registry[key] = task
            task.add_done_callback(lambda completed: self._finish(registry, key, completed))
        return task

    def _finish(self, registry, key, task):
        if registry.get(key) is task:
            del registry[key]
        # Retrieve failures even when every waiting request has been cancelled.
        if not task.cancelled():
            task.exception()

    async def _prepare(self, raw, options, result):
        """Prepare shared files once; each caller writes its own history entry."""
        async with self.slots:
            if not result.exists():
                if current_task.get():
                    from services.cpu_runner import run_cpu

                    data = await run_cpu(raw, self.settings, options=options)
                else:
                    data = await asyncio.to_thread(self.processor.process, raw, options)
                atomic_write(result, data)
            # Touch shared cache entries so a concurrent cleanup can't expire a reused file.
            result.touch()

    async def reprocess(self, uid, eid, options):
        record = await self.db.emoji(uid, eid)
        raw = await self.source_bytes(record)
        file_id = await self.source_file_id(record)
        return await self.create(uid, raw, options, source_file_id=file_id, source_reference=record["source"])

    async def analyze(self, record):
        raw = await self.source_bytes(record)
        async with self.slots:
            if current_task.get():
                from services.cpu_runner import run_cpu

                return json.loads(await run_cpu(raw, self.settings, operation="analyze"))
            return await asyncio.to_thread(self.processor.analyze, raw)

    async def cleanup(self):
        # Legacy images/scratch/history are deliberately excluded pending approval.
        now = time.time()
        ttl = getattr(self.settings, "image_cache_ttl_seconds", 86400)
        limit = getattr(self.settings, "image_cache_max_mb", 128) * 1024**2
        protected = set()
        active_ids = set()
        tables = await self.db.rows("SELECT name FROM sqlite_master WHERE name='processing_tasks'")
        if tables:
            active = await self.db.rows(
                "SELECT id,input_file,output_file,payload FROM processing_tasks WHERE status IN ('PENDING','PROCESSING')"
            )
            for row in active:
                active_ids.add(row["id"])
                protected.update(p for p in (row["input_file"], row["output_file"]) if p)
                protected.update(json.loads(row["payload"]).get("dependencies", []))
            # Queue checkpoints also protect outputs of partially completed albums.
            results = await self.db.rows(
                "SELECT e.result FROM emojis e JOIN task_results r ON e.id=r.emoji_id "
                "JOIN processing_tasks t ON t.id=r.task_id WHERE t.status IN ('PENDING','PROCESSING')"
            )
            protected.update(row["result"] for row in results)
        # Only remotely recoverable results may be evicted; unreferenced partial outputs
        # expire too. Keep recent files for in-progress non-queue delivery.
        records = await self.db.rows(
            "SELECT e.result,m.emoji_id FROM emojis e LEFT JOIN emoji_media m ON e.id=m.emoji_id"
        )
        local_only = {r["result"] for r in records if r["emoji_id"] is None}
        files = [p for p in self.root.iterdir() if p.is_file() and not p.is_symlink()]
        total = sum(p.stat().st_size for p in files)
        for path in sorted(files, key=lambda p: p.stat().st_mtime):
            age = now - path.stat().st_mtime
            if str(path) in protected or str(path) in local_only or self._inflight or self._uploads:
                continue
            if age > ttl or (total > limit and age > 60):
                total -= path.stat().st_size
                path.unlink(missing_ok=True)
        from services.task_files import cleanup_scratch

        cleanup_scratch(self.settings, active_ids)

    async def maintenance(self):
        while True:
            try:
                await self.cleanup()
            except Exception:
                logger.exception("Storage cleanup failed")
            await asyncio.sleep(60)
