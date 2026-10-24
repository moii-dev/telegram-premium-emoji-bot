"""Additional deterministic admission/FFmpeg checks, in the offline container."""

import asyncio
import json
import time
from pathlib import Path

import psutil

from config.settings import Settings
from database.repository import Database
from services.task_queue import TaskQueueManager
from services.video_emoji import VideoEmoji


async def main():
    root = Path("/bench")
    cfg = Settings(_env_file=None, bot_token="999999:offline", data_dir=root / "audit")
    cfg.data_dir.mkdir(exist_ok=True)
    db = Database(cfg.data_dir / f"checks-{time.time_ns()}.sqlite3")
    await db.open()
    q = TaskQueueManager(db, cfg, 999998)
    await q.initialize()
    checks = {}
    try:
        for uid in range(100):
            await q.enqueue(uid, uid, "PHOTO", {}, f"cap:{uid}")
        try:
            await q.enqueue(101, 101, "PHOTO", {}, "cap:101")
            checks["queue_101_rejected"] = False
        except ValueError:
            checks["queue_101_rejected"] = len(await q.pending()) == 100
        await db.execute("UPDATE processing_tasks SET status='CANCELLED'")
        video = VideoEmoji(cfg)
        cfg.media_timeout = 0.2
        try:
            await video.command(
                "ffmpeg",
                "-v",
                "error",
                "-re",
                "-f",
                "lavfi",
                "-i",
                "testsrc2=size=640x360:rate=30",
                "-t",
                "60",
                "-f",
                "null",
                "-",
            )
            checks["real_ffmpeg_timeout"] = False
        except TimeoutError:
            checks["real_ffmpeg_timeout"] = True
        checks["timeout_child_reaped"] = not any(
            "ffmpeg" in p.name() for p in psutil.Process().children(recursive=True)
        )
        cfg.media_timeout = 60
        corrupt = cfg.data_dir / "corrupt.mp4"
        corrupt.write_bytes(b"invalid test media")
        try:
            await video.convert(corrupt, cfg.data_dir / "invalid.webm")
            checks["real_ffprobe_bad_input"] = False
        except ValueError:
            checks["real_ffprobe_bad_input"] = True
        original = Database(root / "data" / "loadtest.sqlite3")
        await original.open()
        jobs = await original.rows("SELECT id,status,payload FROM import_jobs ORDER BY id")
        audits = []
        for job in jobs:
            items = json.loads(job["payload"])["items"]
            ids = [int(x["upload"].split("-")[1]) for x in items if x["status"] == "done"]
            audits.append(
                {
                    "id": job["id"],
                    "status": job["status"],
                    "items": len(items),
                    "completed": len(ids),
                    "ordered": ids == sorted(ids),
                    "unique": len(ids) == len(set(ids)),
                }
            )
        checks["import_payloads"] = audits
        checks["all_imports_ordered_complete_unique"] = bool(audits) and all(
            x["ordered"] and x["unique"] and x["completed"] == x["items"] and x["status"] == "done"
            for x in audits
        )
        counts = await original.rows("SELECT status,COUNT(*) n FROM processing_tasks GROUP BY status")
        checks["final_queue_counts"] = counts
        rows = await original.rows(
            "SELECT task_type,started_at,finished_at FROM processing_tasks WHERE started_at IS NOT NULL AND finished_at IS NOT NULL"
        )
        events = []
        for row in rows:
            slot = 0 if row["task_type"] == "PHOTO" else 1
            events.extend([(row["started_at"], 1, slot), (row["finished_at"], -1, slot)])
        active, peaks = [0, 0], [0, 0]
        for _, change, slot in sorted(events):
            active[slot] += change
            peaks[slot] = max(peaks[slot], active[slot])
        checks["measured_peak_light_slots"] = peaks[0]
        checks["measured_peak_heavy_slots"] = peaks[1]
        checks["production_slot_limits_respected"] = peaks[0] <= 2 and peaks[1] <= 1
        checks["scratch_clean_after_all"] = not list((root / "data" / "scratch").iterdir())
        await original.conn.close()
    finally:
        await q.close()
        await db.conn.close()
    (root / "audit.json").write_text(json.dumps(checks, indent=2))
    print(json.dumps(checks, indent=2))
    assert all(v for v in checks.values() if isinstance(v, bool)), "Audit failed"


if __name__ == "__main__":
    asyncio.run(main())
