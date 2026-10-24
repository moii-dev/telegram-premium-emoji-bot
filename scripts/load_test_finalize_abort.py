"""Record and clean only interrupted offline background benchmark tasks."""

import asyncio
import csv
import json
import shutil
from pathlib import Path

from config.settings import Settings
from database.repository import Database
from services.task_queue import TaskQueueManager


async def main():
    root = Path("/bench")
    assert (root / "safety-stop.txt").is_file()
    cfg = Settings(_env_file=None, bot_token="999999:offline", data_dir=root / "data")
    db = Database(cfg.data_dir / "loadtest.sqlite3")
    await db.open()
    queue = TaskQueueManager(db, cfg, 999999)
    await queue.initialize()
    try:
        rows = await db.rows(
            "SELECT * FROM processing_tasks WHERE user_id>2000000 AND status IN ('PENDING','PROCESSING')"
        )
        assert len(rows) == 3 and all(r["task_type"] == "BACKGROUND_REMOVAL" for r in rows)
        (root / "aborted-background.json").write_text(json.dumps(rows, indent=2))
        # Supervisor has confirmed both benchmark containers exited before this script.
        scratch = (cfg.data_dir / "scratch").resolve()
        cleaned = []
        for row in rows:
            await queue.finish(row, "CANCELLED", "Host RAM safety guard stopped offline benchmark")
            for directory in scratch.glob(f"job-{row['id']}-*"):
                resolved = directory.resolve()
                assert resolved.parent == scratch and not directory.is_symlink()
                shutil.rmtree(resolved)
                cleaned.append(directory.name)
        results = json.loads((root / "results.json").read_text())
        for result in results:
            if result["name"] == "remove_bg_3":
                result["name"] = "remove_bg_3_initial_readonly_failure"
        metrics = list(csv.DictReader((root / "metrics.csv").open()))
        retry_samples = [m for m in metrics if m["scenario"] == "remove_bg_3"]
        last = max(float(m["timestamp"]) for m in retry_samples)
        saved = [await queue.get(r["id"]) for r in rows]
        results.append(
            {
                "name": "remove_bg_3_retry_aborted",
                "elapsed": last - min(r["created_at"] for r in rows),
                "rejected": 0,
                "tasks": saved,
                "aborted": True,
                "reason": "Host free RAM 532 MiB, below 600 MiB safety threshold",
            }
        )
        (root / "results.json").write_text(json.dumps(results, ensure_ascii=False, indent=2))
        for sample in metrics:
            if sample["scenario"] == "remove_bg_3":
                sample["scenario"] = "remove_bg_3_retry_aborted"
        with (root / "metrics.csv").open("w", newline="") as out:
            writer = csv.DictWriter(out, fieldnames=metrics[0].keys())
            writer.writeheader()
            writer.writerows(metrics)
        (root / "abort-cleanup.json").write_text(
            json.dumps({"cleaned": cleaned, "scratch_empty": not list(scratch.iterdir())}, indent=2)
        )
    finally:
        await queue.close()
        await db.conn.close()


if __name__ == "__main__":
    asyncio.run(main())
