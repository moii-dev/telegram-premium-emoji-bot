import asyncio
import hashlib
import json
import logging
import os
import secrets
import shutil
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
    def __init__(self, db, processor, settings):
        self.db, self.processor, self.settings = db, processor, settings
        self.root = settings.data_dir / "images"
        self.root.mkdir(parents=True, exist_ok=True)
        self.slots = asyncio.Semaphore(settings.max_concurrent_jobs)
        self._inflight = {}
        self._source_tasks = {}

    async def create(self, uid, raw, options, batch=None):
        if len(raw) > self.settings.max_file_mb * 1024**2:
            raise ValueError("Файл слишком большой.")
        content_hash = hashlib.sha256(raw)
        digest = content_hash.hexdigest()
        signature = json.dumps(
            [self.processor.VERSION, self.settings.rembg_model, options.dict()], sort_keys=True
        ).encode()
        # Keep the existing cache key without allocating another copy of the upload.
        cache_hash = content_hash.copy()
        cache_hash.update(signature)
        key = cache_hash.hexdigest()
        source = self.root / (digest + ".source")
        result = self.root / (key + ".png")
        if current_task.get():
            # Queue cancellation owns its subprocess; don't leave shielded CPU work alive.
            await self._prepare(raw, options, source, result)
        else:
            task = self._shared_task(self._inflight, key, self._prepare, raw, options, source, result)
            await asyncio.shield(task)
        return await self.db.add_emoji(uid, str(source), str(result), options.dict(), batch)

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

    async def _prepare(self, raw, options, source, result):
        """Prepare shared files once; each caller writes its own history entry."""
        async with self.slots:
            # Different result variants still share one original file on disk.
            source_task = self._shared_task(self._source_tasks, source, self._prepare_source, source, raw)
            await asyncio.shield(source_task)
            if not result.exists():
                if current_task.get():
                    from services.cpu_runner import run_cpu

                    data = await run_cpu(raw, self.settings, options=options)
                else:
                    data = await asyncio.to_thread(self.processor.process, raw, options)
                await asyncio.to_thread(atomic_write, result, data)
            # Touch shared cache entries so a concurrent cleanup can't expire a reused file.
            source.touch()
            result.touch()

    async def _prepare_source(self, source, raw):
        if not source.exists():
            await asyncio.to_thread(atomic_write, source, raw)
        source.touch()

    async def reprocess(self, uid, eid, options):
        record = await self.db.emoji(uid, eid)
        raw = await asyncio.to_thread(Path(record["source"]).read_bytes)
        return await self.create(uid, raw, options)

    async def analyze(self, record):
        raw = await asyncio.to_thread(Path(record["source"]).read_bytes)
        async with self.slots:
            if current_task.get():
                from services.cpu_runner import run_cpu

                return json.loads(await run_cpu(raw, self.settings, operation="analyze"))
            return await asyncio.to_thread(self.processor.analyze, raw)

    async def cleanup(self):
        cutoff = time.time() - self.settings.retention_days * 86400
        protected = set()
        # Queued editor/clip jobs may depend on old history entries and cached originals.
        tables = await self.db.rows("SELECT name FROM sqlite_master WHERE name='processing_tasks'")
        active_ids = set()
        if tables:
            active = await self.db.rows(
                "SELECT id,input_file,output_file,payload FROM processing_tasks WHERE status IN ('PENDING','PROCESSING')"
            )
            for row in active:
                active_ids.add(row["id"])
                protected.update(p for p in (row["input_file"], row["output_file"]) if p)
                protected.update(json.loads(row["payload"]).get("dependencies", []))
            await self.db.execute(
                "DELETE FROM task_results WHERE task_id IN (SELECT id FROM processing_tasks WHERE finished_at < ? AND status IN ('COMPLETED','FAILED','CANCELLED'))",
                (cutoff,),
            )
            await self.db.execute(
                "DELETE FROM processing_tasks WHERE finished_at < ? AND status IN ('COMPLETED','FAILED','CANCELLED')",
                (cutoff,),
            )
        await self.db.execute("DELETE FROM photo_albums WHERE created < ?", (cutoff,))
        if protected:
            placeholders = ",".join("?" for _ in protected)
            await self.db.execute(
                f"DELETE FROM emojis WHERE created < ? AND source NOT IN ({placeholders}) AND result NOT IN ({placeholders})",
                (cutoff, *protected, *protected),
            )
        else:
            await self.db.execute("DELETE FROM emojis WHERE created < ?", (cutoff,))
        records = await self.db.rows("SELECT source,result FROM emojis")
        referenced = {row[k] for row in records for k in ("source", "result")}
        referenced.update(protected)
        for path in self.root.iterdir():
            if str(path) not in referenced and path.stat().st_mtime < cutoff:
                path.unlink(missing_ok=True)
        scratch = self.settings.data_dir / "scratch"
        if scratch.exists():
            import re

            for path in scratch.iterdir():
                match = re.fullmatch(r"job-(\d+)-.*", path.name)
                if (
                    match
                    and int(match[1]) not in active_ids
                    and path.is_dir()
                    and not path.is_symlink()
                    and path.resolve().is_relative_to(scratch.resolve())
                    and (int(match[1]) != 0 or path.stat().st_mtime < cutoff)
                ):
                    await asyncio.to_thread(shutil.rmtree, path)

    async def maintenance(self):
        while True:
            try:
                await self.cleanup()
            except Exception:
                logger.exception("Storage cleanup failed")
            await asyncio.sleep(3600)
