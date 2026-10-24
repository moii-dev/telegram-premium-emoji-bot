import asyncio
import hashlib
import json
import logging
import os
import secrets
import time
from pathlib import Path

logger = logging.getLogger(__name__)


def atomic_write(path, data):
    temporary = path.with_name(path.name + "." + secrets.token_hex(8) + ".tmp")
    try:
        temporary.write_bytes(data)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


class EmojiService:
    def __init__(self, db, processor, settings):
        self.db, self.processor, self.settings = db, processor, settings
        self.root = settings.data_dir / "images"
        self.root.mkdir(parents=True, exist_ok=True)
        self.slots = asyncio.Semaphore(settings.max_concurrent_jobs)

    async def create(self, uid, raw, options, batch=None):
        if len(raw) > self.settings.max_file_mb * 1024**2:
            raise ValueError("Файл слишком большой.")
        digest = hashlib.sha256(raw).hexdigest()
        signature = json.dumps(
            [self.processor.VERSION, self.settings.rembg_model, options.dict()], sort_keys=True
        ).encode()
        key = hashlib.sha256(raw + signature).hexdigest()
        source = self.root / (digest + ".source")
        result = self.root / (key + ".png")
        async with self.slots:
            if not result.exists():
                data = await asyncio.to_thread(self.processor.process, raw, options)
                await asyncio.to_thread(atomic_write, result, data)
            if not source.exists():
                await asyncio.to_thread(atomic_write, source, raw)
            # Touch shared cache entries so a concurrent cleanup can't expire a reused file.
            source.touch()
            result.touch()
            return await self.db.add_emoji(uid, str(source), str(result), options.dict(), batch)

    async def reprocess(self, uid, eid, options):
        record = await self.db.emoji(uid, eid)
        raw = await asyncio.to_thread(Path(record["source"]).read_bytes)
        return await self.create(uid, raw, options)

    async def analyze(self, record):
        raw = await asyncio.to_thread(Path(record["source"]).read_bytes)
        async with self.slots:
            return await asyncio.to_thread(self.processor.analyze, raw)

    async def cleanup(self):
        cutoff = time.time() - self.settings.retention_days * 86400
        await self.db.execute("DELETE FROM photo_albums WHERE created < ?", (cutoff,))
        await self.db.execute("DELETE FROM emojis WHERE created < ?", (cutoff,))
        records = await self.db.rows("SELECT source,result FROM emojis")
        referenced = {row[k] for row in records for k in ("source", "result")}
        for path in self.root.iterdir():
            if str(path) not in referenced and path.stat().st_mtime < cutoff:
                path.unlink(missing_ok=True)

    async def maintenance(self):
        while True:
            try:
                await self.cleanup()
            except Exception:
                logger.exception("Storage cleanup failed")
            await asyncio.sleep(3600)
