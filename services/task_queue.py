"""Single-process durable SQLite scheduler. No binaries or Telegram clients in payloads."""

import asyncio
import json
import logging
import re
import time
from collections import Counter
from contextlib import suppress
from enum import StrEnum
from pathlib import Path

import psutil
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)

from services.task_context import current_task

logger = logging.getLogger(__name__)
TRANSIENT = (TelegramNetworkError, TelegramRetryAfter, TelegramServerError, ConnectionError)


class TaskType(StrEnum):
    PHOTO = "PHOTO"
    MOSAIC = "MOSAIC"
    PACK_EDIT = "PACK_EDIT"
    GIF = "GIF"
    VIDEO = "VIDEO"
    STICKER_PACK = "STICKER_PACK"
    BACKGROUND_REMOVAL = "BACKGROUND_REMOVAL"


class Priority(StrEnum):
    HIGH = "HIGH"
    NORMAL = "NORMAL"
    LOW = "LOW"


class TaskQueueManager:
    def __init__(self, db, settings, bot_id, notify=None):
        self.db, self.settings, self.bot_id, self.notify = db, settings, bot_id, notify
        self.handlers = {}
        self.cleanup_callbacks = []
        self.running = {}
        self.lock = asyncio.Lock()
        self.wake = asyncio.Event()
        self.scheduler = None
        self.stopping = False

    async def initialize(self):
        async with self.db.transaction() as conn:
            await conn.executescript("""
                CREATE TABLE IF NOT EXISTS processing_tasks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, bot_id INTEGER NOT NULL,
                    dedup_key TEXT NOT NULL, user_id INTEGER NOT NULL, chat_id INTEGER NOT NULL,
                    message_id INTEGER, task_type TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'PENDING',
                    priority TEXT NOT NULL, created_at REAL NOT NULL, started_at REAL, finished_at REAL,
                    progress REAL NOT NULL DEFAULT 0, input_file TEXT, output_file TEXT,
                    error_message TEXT, retry_count INTEGER NOT NULL DEFAULT 0,
                    available_at REAL NOT NULL DEFAULT 0, payload TEXT NOT NULL,
                    mutation_uncertain INTEGER NOT NULL DEFAULT 0, UNIQUE(bot_id,dedup_key));
                CREATE INDEX IF NOT EXISTS processing_pending ON processing_tasks(bot_id,status,available_at);
                CREATE TABLE IF NOT EXISTS queue_control (bot_id INTEGER PRIMARY KEY, paused INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS task_results (
                    task_id INTEGER NOT NULL, result_key TEXT NOT NULL, emoji_id INTEGER NOT NULL,
                    PRIMARY KEY(task_id,result_key));
            """)
        await self.db.execute("INSERT OR IGNORE INTO queue_control VALUES (?,0)", (self.bot_id,))

    async def start(self):
        await self.recover()
        self.scheduler = asyncio.create_task(self.loop(), name="task-queue")

    async def recover(self):
        rows = await self.db.rows(
            "SELECT * FROM processing_tasks WHERE bot_id=? AND status IN ('PROCESSING','PENDING')",
            (self.bot_id,),
        )
        for row in rows:
            if time.time() - row["created_at"] > getattr(self.settings, "task_max_age_seconds", 86400):
                await self.finish(row, "FAILED", "Срок ожидания задачи истёк. Отправьте файл снова.")
            elif row["status"] == "PROCESSING" and row["mutation_uncertain"] and row["task_type"] != TaskType.MOSAIC:
                await self.finish(
                    row, "FAILED", "Результат запроса Telegram неизвестен. Проверьте набор перед повтором."
                )
            elif row["input_file"] and not row["input_file"].startswith("telegram:") and not Path(row["input_file"]).is_file():
                await self.finish(row, "FAILED", "Исходный файл недоступен. Отправьте его снова.")
            elif row["status"] == "PROCESSING":
                await self.db.execute(
                    "UPDATE processing_tasks SET status='PENDING',started_at=NULL WHERE id=?", (row["id"],)
                )
            elif row["available_at"] == 1e20:
                await self.db.execute("UPDATE processing_tasks SET available_at=0 WHERE id=?", (row["id"],))
        await self.cleanup_files()

    async def cleanup_files(self):
        from services.task_files import cleanup_scratch

        active = await self.db.rows("SELECT id FROM processing_tasks WHERE status IN ('PENDING','PROCESSING')")
        cleanup_scratch(self.settings, {row["id"] for row in active})
        for cleanup in self.cleanup_callbacks:
            await cleanup()

    async def enqueue(
        self,
        uid,
        chat_id,
        kind,
        payload,
        dedup_key,
        message_id=None,
        priority=None,
        input_file=None,
        ready=True,
    ):
        payload = {**payload, "_storage_policy": 2}
        priority = priority or (
            Priority.HIGH
            if kind in {TaskType.PHOTO, TaskType.PACK_EDIT}
            else Priority.LOW
            if kind == TaskType.STICKER_PACK
            else Priority.NORMAL
        )
        async with self.db.transaction() as conn:
            cursor = await conn.execute(
                "SELECT * FROM processing_tasks WHERE bot_id=? AND dedup_key=?", (self.bot_id, dedup_key)
            )
            existing = await cursor.fetchone()
            if existing:
                return dict(existing), False
            cursor = await conn.execute(
                "SELECT user_id FROM processing_tasks WHERE bot_id=? AND status IN ('PENDING','PROCESSING')",
                (self.bot_id,),
            )
            active = await cursor.fetchall()
            if len(active) >= self.settings.max_queue_size:
                raise ValueError("Очередь заполнена. Попробуйте позже.")
            if sum(row["user_id"] == uid for row in active) >= self.settings.max_user_pending_tasks:
                raise ValueError(
                    f"У вас уже есть {self.settings.max_user_pending_tasks} задачи в очереди или обработке. Дождитесь результата."
                )
            if kind not in {TaskType.PHOTO, TaskType.PACK_EDIT} and not self.disk_ok():
                raise ValueError("Недостаточно места на сервере. Приём тяжёлых задач временно приостановлен.")
            cursor = await conn.execute(
                "INSERT INTO processing_tasks(bot_id,dedup_key,user_id,chat_id,message_id,task_type,priority,created_at,payload,input_file,available_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    self.bot_id,
                    dedup_key,
                    uid,
                    chat_id,
                    message_id,
                    kind,
                    priority,
                    time.time(),
                    json.dumps(payload),
                    input_file,
                    0 if ready else 1e20,
                ),
            )
            jid = cursor.lastrowid
        row = await self.get(jid)
        self.wake.set()
        return row, True

    async def get(self, jid):
        rows = await self.db.rows(
            "SELECT * FROM processing_tasks WHERE id=? AND bot_id=?", (jid, self.bot_id)
        )
        return rows[0] if rows else None

    def disk_ok(self):
        return (
            psutil.disk_usage(str(self.settings.data_dir.resolve())).free
            >= self.settings.min_free_disk_mb * 1024**2
        )

    def memory(self):
        sample = psutil.virtual_memory()
        available, total = sample.available, sample.total
        # Host RAM can exceed the Docker cgroup allowance.
        try:
            limit = Path("/sys/fs/cgroup/memory.max").read_text().strip()
            used = int(Path("/sys/fs/cgroup/memory.current").read_text())
            if limit != "max":
                total = min(total, int(limit))
                available = min(available, int(limit) - used)
        except (OSError, ValueError):
            pass
        return max(0, available), total

    def memory_ok(self):
        return self.memory()[0] >= self.settings.min_available_ram_mb * 1024**2

    def rank(self, row):
        level = {"HIGH": 0, "NORMAL": 1, "LOW": 2}[row["priority"]]
        return (
            max(0, level - (time.time() - row["created_at"]) / self.settings.queue_aging_seconds),
            row["created_at"],
            row["id"],
        )

    async def pending(self):
        return sorted(
            await self.db.rows(
                "SELECT * FROM processing_tasks WHERE bot_id=? AND status='PENDING' ORDER BY created_at,id",
                (self.bot_id,),
            ),
            key=self.rank,
        )

    async def position(self, jid):
        return next((i for i, row in enumerate(await self.pending(), 1) if row["id"] == jid), 0)

    async def tick(self):
        async with self.lock:
            if (
                self.stopping
                or (await self.db.rows("SELECT paused FROM queue_control WHERE bot_id=?", (self.bot_id,)))[0][
                    "paused"
                ]
            ):
                return
            counts = Counter(row["task_type"] for row, _ in self.running.values())
            users = {row["user_id"] for row, _ in self.running.values()}
            heavy = sum(row["task_type"] not in {TaskType.PHOTO, TaskType.PACK_EDIT} for row, _ in self.running.values())
            light = len(self.running) - heavy
            for row in await self.pending():
                if time.time() - row["created_at"] > getattr(self.settings, "task_max_age_seconds", 86400):
                    await self.finish(row, "FAILED", "Срок ожидания задачи истёк. Отправьте файл снова.")
                    continue
                kind = row["task_type"]
                if kind not in self.handlers or row["user_id"] in users or row["available_at"] > time.time():
                    continue
                if counts[kind] >= getattr(self.settings, kind.lower() + "_concurrency"):
                    continue
                if not self.disk_ok() or not self.memory_ok():
                    continue
                if kind in {TaskType.PHOTO, TaskType.PACK_EDIT}:
                    if light >= self.settings.max_light_tasks:
                        continue
                    light += 1
                else:
                    if heavy >= self.settings.max_heavy_tasks:
                        continue
                    heavy += 1
                await self.db.execute(
                    "UPDATE processing_tasks SET status='PROCESSING',started_at=? WHERE id=?",
                    (time.time(), row["id"]),
                )
                users.add(row["user_id"])
                counts[kind] += 1
                task = asyncio.create_task(self.execute(row), name=f"processing-{row['id']}")
                self.running[row["id"]] = (row, task)

    async def loop(self):
        while not self.stopping:
            try:
                self.wake.clear()
                await self.tick()
                with suppress(TimeoutError):
                    await asyncio.wait_for(self.wake.wait(), self.settings.queue_poll_seconds)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Queue scheduler iteration failed")
                await asyncio.sleep(self.settings.queue_poll_seconds)

    async def signal(self, row, state):
        if self.notify:
            try:
                await self.notify(row, state)
            except Exception as exc:  # noqa: BLE001 - notification failure cannot kill durable work
                logger.warning("Queue notification failed: %s", type(exc).__name__)

    async def finish(self, row, status, error=None):
        payload = json.loads(row["payload"])
        async with self.db.transaction() as conn:
            await conn.execute(
                "UPDATE processing_tasks SET status=?,finished_at=?,error_message=?,progress=? WHERE id=?",
                (status, time.time(), error, 100 if status == "COMPLETED" else row["progress"], row["id"]),
            )
            if row["task_type"] == TaskType.STICKER_PACK and status in {"FAILED", "CANCELLED"} and "import_id" in payload:
                await conn.execute(
                    "UPDATE import_jobs SET status=? WHERE id=? AND status IN ('running','queued')",
                    ("failed" if status == "FAILED" else "cancelled", payload["import_id"]),
                )
            if payload.get("_storage_policy") == 2:
                # Retain dedup/status and an import resume pointer, not the Update/FSM snapshot.
                summary = {key: payload[key] for key in ("_storage_policy", "import_id") if key in payload}
                await conn.execute(
                    "UPDATE processing_tasks SET payload=?,input_file=NULL,output_file=NULL WHERE id=?",
                    (json.dumps(summary), row["id"]),
                )
                await conn.execute("DELETE FROM task_results WHERE task_id=?", (row["id"],))
        await self.cleanup_files()
        await self.signal(await self.get(row["id"]), status)

    async def execute(self, row):
        token = current_task.set({"manager": self, "row": row, "failed": None})
        try:
            await self.signal(row, "PROCESSING")
            async with asyncio.timeout(getattr(self.settings, row["task_type"].lower() + "_timeout")):
                await self.handlers[row["task_type"]](row, json.loads(row["payload"]))
                if current_task.get()["failed"]:
                    raise current_task.get()["failed"]
            await self.finish(row, "COMPLETED")
        except asyncio.CancelledError:
            if self.stopping:
                # Preserve the mutation fence across shutdown; recovery decides if replay is safe.
                pass
            else:
                await self.finish(await self.get(row["id"]), "CANCELLED")
        except Exception as exc:  # noqa: BLE001 - persist every worker failure and release its slot
            saved = await self.get(row["id"])
            if (
                isinstance(exc, TRANSIENT)
                and (not saved["mutation_uncertain"] or row["task_type"] == TaskType.MOSAIC)
                and saved["retry_count"] < self.settings.queue_retry_limit
            ):
                delay = max(
                    getattr(exc, "retry_after", 0), self.settings.queue_backoff * 2 ** saved["retry_count"]
                )
                await self.db.execute(
                    "UPDATE processing_tasks SET status='PENDING',retry_count=retry_count+1,available_at=?,error_message=? WHERE id=?",
                    (time.time() + delay, type(exc).__name__, row["id"]),
                )
                if row["task_type"] == TaskType.STICKER_PACK:
                    payload = json.loads(row["payload"])
                    if "import_id" in payload:
                        await self.db.execute(
                            "UPDATE import_jobs SET status='queued' WHERE id=? AND status='failed'",
                            (payload["import_id"],),
                        )
                await self.signal(saved, "PENDING")
            else:
                reason = (
                    "Превышено время обработки. Попробуйте файл меньшего размера."
                    if isinstance(exc, TimeoutError)
                    else f"Telegram отклонил {exc.method.__api_method__}: {exc.message}"
                    if isinstance(exc, TelegramBadRequest)
                    else str(exc)
                    if isinstance(exc, ValueError)
                    else type(exc).__name__
                )
                reason = re.sub(r"https?://\S+|\d{6,}:[A-Za-z0-9_-]{20,}", "[скрыто]", reason)[:350]
                error = (
                    "Результат запроса Telegram неизвестен. Проверьте набор перед повтором."
                    if saved["mutation_uncertain"]
                    else reason
                )
                await self.finish(saved, "FAILED", error)
        finally:
            current_task.reset(token)
            self.running.pop(row["id"], None)
            self.wake.set()

    async def cancel(self, uid, jid):
        async with self.lock:
            row = await self.get(jid)
            if not row or row["user_id"] != uid:
                raise ValueError("Задача недоступна.")
            if jid in self.running:
                self.running[jid][1].cancel()
            elif row["status"] == "PENDING":
                await self.finish(row, "CANCELLED")

    async def pause(self, paused):
        await self.db.execute("UPDATE queue_control SET paused=? WHERE bot_id=?", (int(paused), self.bot_id))
        self.wake.set()

    async def close(self):
        self.stopping = True
        if self.scheduler:
            self.scheduler.cancel()
            with suppress(asyncio.CancelledError):
                await self.scheduler
        tasks = [task for _, task in self.running.values()]
        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=30)
            for task in pending:
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def stats(self):
        available, total = self.memory()
        counts = await self.db.rows(
            "SELECT status,COUNT(*) AS n FROM processing_tasks WHERE bot_id=? GROUP BY status", (self.bot_id,)
        )
        times = (
            await self.db.rows(
                "SELECT AVG(started_at-created_at) AS wait,AVG(finished_at-started_at) AS run FROM processing_tasks WHERE bot_id=? AND status='COMPLETED'",
                (self.bot_id,),
            )
        )[0]
        return {
            "counts": {r["status"]: r["n"] for r in counts},
            "wait": times["wait"] or 0,
            "run": times["run"] or 0,
            "ram_mb": available // 1024**2,
            "ram_used_mb": (total - available) // 1024**2,
            "cpu": psutil.cpu_percent(),
            "disk_mb": psutil.disk_usage(str(self.settings.data_dir.resolve())).free // 1024**2,
        }
