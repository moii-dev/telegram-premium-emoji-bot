"""Offline benchmark: real workers/scheduler, local Telegram transport only.

Run only in the dedicated network-disabled loadtest Compose project.
"""

import asyncio
import csv
import json
import os
import time
from pathlib import Path
from types import SimpleNamespace

import psutil
from PIL import Image, ImageDraw

from config.settings import Settings
from database.repository import Database
from services.batch_processor import BatchProcessor
from services.emoji_service import EmojiService
from services.image_processor import ImageProcessor, Options
from services.sticker_converter import StickerConverter
from services.task_files import task_directory
from services.task_queue import TaskQueueManager
from services.video_emoji import VideoEmoji

ROOT = Path("/bench")


class LocalTelegram:
    """No Bot or HTTP session exists. All calls stay in memory/local files."""

    id = 999999

    def __init__(self, media):
        self.media = media
        self.uploads = {}
        self.packs = {}
        self.order = []

    async def download(self, file_id, destination, **kwargs):
        destination.write(self.media[int(file_id)].read_bytes())

    async def upload_sticker_file(self, sticker, **kwargs):
        with Image.open(sticker.path) as image:
            assert image.size == (100, 100)
        key = f"local-{len(self.uploads)}"
        self.uploads[key] = Path(sticker.path).read_bytes()
        return SimpleNamespace(file_id=key, file_unique_id=key)

    async def get_sticker_set(self, name):
        return SimpleNamespace(
            sticker_type="custom_emoji",
            stickers=[SimpleNamespace(file_unique_id=x) for x in self.packs.get(name, [])],
        )

    async def add_sticker_to_set(self, name, sticker, **kwargs):
        key = sticker.sticker
        assert key not in self.packs.setdefault(name, [])
        self.packs[name].append(key)
        self.order.append((name, key))
        return True

    async def edit_message_text(self, **kwargs):
        pass


class Benchmark:
    def __init__(self):
        self.phase = "setup"
        self.results = []
        self.stability = {}
        self.stop = False
        self.uid = 1000000
        self.start = time.time()
        self.cfg = Settings(_env_file=None, bot_token="999999:offline-test", data_dir=ROOT / "data")
        self.cfg.data_dir.mkdir(parents=True, exist_ok=True)

    async def setup(self):
        media = ROOT / "media"
        media.mkdir(exist_ok=True)
        # Distinct uncached 1920x1080 photographic-like textures, deterministic seed.
        import numpy as np

        rng = np.random.default_rng(20261024)
        self.photos = []
        for i in range(120):
            base = rng.integers(0, 256, (270, 480, 3), dtype=np.uint8)
            image = Image.fromarray(base).resize((1920, 1080), Image.Resampling.BICUBIC)
            ImageDraw.Draw(image).ellipse((400 + i, 120, 1300, 1000), fill=(i * 2, 120, 190))
            path = media / f"photo-{i}.jpg"
            image.save(path, quality=88)
            self.photos.append(path)
        frames = []
        for n in range(45):
            image = Image.new("RGB", (480, 360), (25, 35, 55))
            ImageDraw.Draw(image).ellipse((n * 7, 80, n * 7 + 100, 180), fill=(240, 120, 60))
            frames.append(image)
        self.gif = media / "motion.gif"
        frames[0].save(self.gif, save_all=True, append_images=frames[1:], duration=60, loop=0)
        self.video = VideoEmoji(self.cfg)
        self.mp4 = media / "motion.mp4"
        await self.video.command(
            "ffmpeg",
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=1280x720:rate=30",
            "-t",
            "3",
            "-threads",
            "1",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            self.mp4,
        )
        self.bot = LocalTelegram(self.photos)
        self.db = Database(ROOT / "data" / "loadtest.sqlite3")
        await self.db.open()
        self.queue = TaskQueueManager(self.db, self.cfg, self.bot.id)
        await self.queue.initialize()
        self.emojis = EmojiService(self.db, ImageProcessor(None), self.cfg)
        self.batch = BatchProcessor(
            self.bot, self.db, StickerConverter(None, self.video), self.cfg, "offline_test_bot"
        )
        self.batch.queue = self.queue
        self.queue.handlers.update(
            PHOTO=self.photo,
            GIF=self.animation,
            VIDEO=self.animation,
            STICKER_PACK=self.batch.run_queued,
            BACKGROUND_REMOVAL=self.photo,
        )

    async def photo(self, row, payload):
        raw = self.photos[payload["index"]].read_bytes()
        # Per-scenario unique bytes defeat production's on-disk result cache.
        raw += f"loadtest-{row['id']}".encode()
        options = Options(remove_bg=True, mode="remove") if payload.get("remove") else Options(layout="crop")
        eid = await self.emojis.create(row["user_id"], raw, options)
        record = await self.db.emoji(row["user_id"], eid)
        with Image.open(record["result"]) as image:
            assert image.size == (100, 100) and image.format == "PNG"

    async def animation(self, row, payload):
        with task_directory(self.cfg) as directory:
            await self.video.convert(
                self.gif if row["task_type"] == "GIF" else self.mp4, Path(directory) / "emoji.webm"
            )
        # VideoEmoji validates every result with real FFprobe.

    async def monitor(self):
        fields = [
            "timestamp",
            "elapsed_s",
            "scenario",
            "cpu_pct",
            "ram_mb",
            "queue",
            "running",
            "disk_free_mb",
            "data_mb",
            "completed",
            "errors",
        ]
        previous_cpu, previous_time = None, None
        append = os.environ.get("ONLY_BACKGROUND_RETRY") == "1"
        with (ROOT / "metrics.csv").open("a" if append else "w", newline="") as out:
            writer = csv.DictWriter(out, fieldnames=fields)
            if not append:
                writer.writeheader()
            while not self.stop:
                now = time.time()
                cpu = int(
                    next(
                        x.split()[1]
                        for x in Path("/sys/fs/cgroup/cpu.stat").read_text().splitlines()
                        if x.startswith("usage_usec")
                    )
                )
                cpu_pct = 0 if previous_cpu is None else (cpu - previous_cpu) / (now - previous_time) / 10000
                previous_cpu, previous_time = cpu, now
                counts = {
                    x["status"]: x["n"]
                    for x in await self.db.rows(
                        "SELECT status,COUNT(*) n FROM processing_tasks GROUP BY status"
                    )
                }
                writer.writerow(
                    {
                        "timestamp": now,
                        "elapsed_s": now - self.start,
                        "scenario": self.phase,
                        "cpu_pct": cpu_pct,
                        "ram_mb": int(Path("/sys/fs/cgroup/memory.current").read_text()) / 1024**2,
                        "queue": counts.get("PENDING", 0),
                        "running": len(self.queue.running),
                        "disk_free_mb": psutil.disk_usage(ROOT).free / 1024**2,
                        "data_mb": sum(p.stat().st_size for p in self.cfg.data_dir.rglob("*") if p.is_file())
                        / 1024**2,
                        "completed": counts.get("COMPLETED", 0),
                        "errors": counts.get("FAILED", 0),
                    }
                )
                out.flush()
                await asyncio.sleep(1)

    async def add(self, kind, index=0, size=None, remove=False):
        self.uid += 1
        if kind == "STICKER_PACK":
            await self.db.user(self.uid)
            items = [
                {"kind": "static", "file_id": str(i % 120), "emoji": "🙂", "status": "pending"}
                for i in range(size)
            ]
            jid = await self.db.execute(
                "INSERT INTO import_jobs(user_id,bot_id,source,chat_id,message_id,payload) VALUES (?,?,?,?,?,?)",
                (
                    self.uid,
                    self.bot.id,
                    f"local-{self.uid}",
                    self.uid,
                    1,
                    json.dumps({"title": "Offline", "items": items}),
                ),
            )
            job = (await self.db.rows("SELECT * FROM import_jobs WHERE id=?", (jid,)))[0]
            row, _ = await self.batch.schedule(job)
        else:
            row, _ = await self.queue.enqueue(
                self.uid, self.uid, kind, {"index": index, "remove": remove}, f"offline:{self.uid}"
            )
        return row

    async def drain(self, timeout=1800):
        async with asyncio.timeout(timeout):
            while self.queue.running or await self.queue.pending():
                await self.queue.tick()
                await asyncio.sleep(0.05)

    async def scenario(self, name, jobs):
        self.phase = name
        before = time.time()
        # Paused submission models a simultaneous burst, preserving production capacity=100.
        rows = []
        rejected = 0
        for kind, count, size in jobs:
            for i in range(count):
                try:
                    rows.append(await self.add(kind, i, size, kind == "BACKGROUND_REMOVAL"))
                except ValueError:
                    rejected += 1
        await self.drain()
        ids = [r["id"] for r in rows]
        saved = [await self.queue.get(i) for i in ids]
        result = {"name": name, "elapsed": time.time() - before, "rejected": rejected, "tasks": saved}
        self.results.append(result)
        (ROOT / "results.json").write_text(json.dumps(self.results, ensure_ascii=False, indent=2))
        print(name, "done", round(result["elapsed"], 2), "s", flush=True)

    async def check_stability(self):
        self.phase = "stability"
        q = self.queue
        gate = asyncio.Event()
        entered = asyncio.Event()

        async def block(*args):
            entered.set()
            await gate.wait()

        original = q.handlers["VIDEO"]
        q.handlers["VIDEO"] = block
        first, second = await self.add("VIDEO"), await self.add("VIDEO")
        await q.tick()
        await entered.wait()
        await q.cancel(second["user_id"], second["id"])
        await q.cancel(first["user_id"], first["id"])
        await asyncio.gather(*(t for _, t in list(q.running.values())))
        self.stability["cancel_pending_running"] = (
            (await q.get(first["id"]))["status"] == (await q.get(second["id"]))["status"] == "CANCELLED"
        )
        row = await self.add("PHOTO")
        dup = await asyncio.gather(
            *(q.enqueue(row["user_id"], row["chat_id"], "PHOTO", {}, row["dedup_key"]) for _ in range(10))
        )
        self.stability["redelivery"] = all(not created and x["id"] == row["id"] for x, created in dup)
        memory = q.memory_ok
        q.memory_ok = lambda: False
        await q.tick()
        self.stability["low_ram_pauses"] = not q.running
        q.memory_ok = memory
        disk = q.disk_ok
        q.disk_ok = lambda: False
        try:
            await self.add("VIDEO")
            self.stability["low_disk_rejects"] = False
        except ValueError:
            self.stability["low_disk_rejects"] = True
        await q.tick()
        self.stability["low_disk_pauses_photos"] = not q.running
        q.disk_ok = disk
        await self.drain()
        self.cfg.video_timeout = 0.1
        row = await self.add("VIDEO")
        await self.drain()
        self.stability["processing_timeout"] = (await q.get(row["id"]))["status"] == "FAILED"
        self.cfg.video_timeout = 180
        q.handlers["VIDEO"] = original
        # Real FFmpeg process is cancelled/reaped, rather than killing unrelated processes.
        task = asyncio.create_task(
            self.video.command(
                "ffmpeg",
                "-v",
                "error",
                "-re",
                "-f",
                "lavfi",
                "-i",
                "testsrc2=size=1280x720:rate=30",
                "-t",
                "60",
                "-f",
                "null",
                "-",
            )
        )
        await asyncio.sleep(0.5)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        self.stability["ffmpeg_reaped"] = not any(
            "ffmpeg" in p.name() for p in psutil.Process().children(recursive=True)
        )
        self.stability["scratch_clean"] = not list((self.cfg.data_dir / "scratch").iterdir())
        # Restart the real queue and BatchProcessor after a persisted item checkpoint.
        self.phase = "import_restart"
        row = await self.add("STICKER_PACK", size=30)
        await q.tick()
        while True:
            job = (await self.db.rows("SELECT * FROM import_jobs ORDER BY id DESC LIMIT 1"))[0]
            done = sum(x["status"] == "done" for x in json.loads(job["payload"])["items"])
            if done >= 3:
                break
            await asyncio.sleep(0.05)
        await q.close()
        q = TaskQueueManager(self.db, self.cfg, self.bot.id)
        await q.initialize()
        q.handlers.update(self.queue.handlers)
        self.queue = q
        self.batch.queue = q
        await self.db.execute("UPDATE import_jobs SET status='queued' WHERE status='running'")
        await q.recover()
        await self.drain()
        job = (await self.db.rows("SELECT * FROM import_jobs WHERE id=?", (job["id"],)))[0]
        items = json.loads(job["payload"])["items"]
        self.stability["restart_checkpoint_resume"] = job["status"] == "done" and all(
            x["status"] == "done" for x in items
        )
        self.stability["resume_no_duplicates"] = len({x["upload_unique"] for x in items}) == len(items)
        self.stability["checkpoint_before_restart"] = done
        # Explicit cancellation followed by resume through production scheduling.
        row = await self.add("STICKER_PACK", size=30)
        await q.tick()
        await asyncio.sleep(2)
        job = (await self.db.rows("SELECT * FROM import_jobs ORDER BY id DESC LIMIT 1"))[0]
        await self.batch.cancel(job["user_id"], job["id"])
        await asyncio.gather(*(t for _, t in list(q.running.values())))
        self.stability["import_cancel"] = (await q.get(row["id"]))["status"] == "CANCELLED"
        await self.db.execute("UPDATE import_jobs SET status='queued' WHERE id=?", (job["id"],))
        job["status"] = "queued"
        await self.batch.schedule(job)
        await self.drain()
        job = (await self.db.rows("SELECT * FROM import_jobs WHERE id=?", (job["id"],)))[0]
        self.stability["import_cancel_resume"] = job["status"] == "done"
        self.stability["all_local_packs_unique"] = all(len(x) == len(set(x)) for x in self.bot.packs.values())
        self.stability["integrity"] = (await self.db.rows("PRAGMA integrity_check"))[0]["integrity_check"]
        (ROOT / "stability.json").write_text(json.dumps(self.stability, indent=2))

    async def run(self):
        await self.setup()
        retry_background = os.environ.get("ONLY_BACKGROUND_RETRY") == "1"
        if retry_background:
            self.uid = 2000000
            self.results = json.loads((ROOT / "results.json").read_text())
            for result in self.results:
                if result["name"] == "remove_bg_3":
                    result["name"] = "remove_bg_3_initial_readonly_failure"
            self.stability = json.loads((ROOT / "stability.json").read_text())
            with (ROOT / "metrics.csv").open() as stream:
                first = next(csv.DictReader(stream))
            self.start = float(first["timestamp"]) - float(first["elapsed_s"])
        monitor = asyncio.create_task(self.monitor())
        try:
            if retry_background:
                await self.scenario("remove_bg_3", [("BACKGROUND_REMOVAL", 3, None)])
                return
            for n in (10, 20, 50, 100):
                await self.scenario(f"photo_{n}", [("PHOTO", n, None)])
            for n in (5, 10, 20):
                await self.scenario(f"gif_{n}", [("GIF", n, None)])
            for n in (3, 5, 10):
                await self.scenario(f"video_{n}", [("VIDEO", n, None)])
            for count, size in ((1, 30), (2, 50), (3, 100)):
                await self.scenario(f"import_{count}x{size}", [("STICKER_PACK", count, size)])
            await self.scenario(
                "mixed", [("STICKER_PACK", 2, 50), ("VIDEO", 5, None), ("GIF", 10, None), ("PHOTO", 20, None)]
            )
            await self.check_stability()
            await self.scenario("remove_bg_3", [("BACKGROUND_REMOVAL", 3, None)])
        finally:
            await self.queue.close()
            self.stop = True
            await monitor
            await self.db.conn.close()
        assert all(
            r["rejected"] == 0 and all(t["status"] == "COMPLETED" for t in r["tasks"]) for r in self.results
        ), "Load failures persisted in results.json"
        assert all(v for v in self.stability.values() if isinstance(v, bool)), "Stability check failed"


if __name__ == "__main__":
    assert os.environ.get("OFFLINE_LOAD_TEST") == "1", "Dedicated offline container required"
    asyncio.run(Benchmark().run())
