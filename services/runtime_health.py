"""Local readiness: live event loop, scheduler, SQLite and Telegram authentication."""
import asyncio
import json
import os
import time
from pathlib import Path

import psutil


async def heartbeat(db, bot, queue, path):
    while True:
        await db.rows("SELECT 1")
        if queue.scheduler.done():
            raise RuntimeError("Queue scheduler stopped")
        await bot.get_me(request_timeout=10)
        temp = path.with_suffix(".tmp")
        temp.write_text(json.dumps({"pid": os.getpid(), "time": time.time()}))
        temp.replace(path)
        await asyncio.sleep(20)


def check(path):
    state = json.loads(path.read_text())
    # On Windows os.kill(pid, 0) terminates the process instead of probing it.
    if os.name == "nt":
        if not psutil.pid_exists(state["pid"]):
            raise ProcessLookupError(state["pid"])
    else:
        os.kill(state["pid"], 0)
    if not 0 <= time.time() - state["time"] < 90:
        raise RuntimeError("Readiness expired")


if __name__ == "__main__":
    check(Path(os.environ.get("DATA_DIR", "data")) / "health.json")
