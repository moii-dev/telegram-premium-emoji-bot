import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from aiogram.exceptions import TelegramRetryAfter
from aiogram.methods import AddStickerToSet

from config.settings import Settings
from services.batch_processor import BatchProcessor
from services.task_queue import TaskQueueManager


async def test_import_flood_retry_preserves_payload_and_really_resumes(db, tmp_path):
    cfg = Settings(
        _env_file=None, bot_token="123:token", data_dir=tmp_path, min_free_disk_mb=0, min_available_ram_mb=0
    )
    bot = SimpleNamespace(
        id=123,
        get_sticker_set=AsyncMock(return_value=SimpleNamespace(sticker_type="custom_emoji", stickers=[])),
        add_sticker_to_set=AsyncMock(
            side_effect=[
                TelegramRetryAfter(
                    method=AddStickerToSet(
                        user_id=1,
                        name="cats",
                        sticker={"sticker": "file", "format": "static", "emoji_list": ["🙂"]},
                    ),
                    message="flood",
                    retry_after=40,
                ),
                True,
            ]
        ),
        edit_message_text=AsyncMock(),
    )
    batch = BatchProcessor(bot, db, None, cfg, "test_bot")
    queue = TaskQueueManager(db, cfg, bot.id)
    await queue.initialize()
    batch.queue = queue
    queue.handlers["STICKER_PACK"] = batch.run_queued
    payload = {
        "title": "Cats",
        "items": [
            {
                "kind": "static",
                "upload": "file",
                "upload_unique": "unique",
                "emoji": "🙂",
                "status": "pending",
            }
        ],
    }
    await db.execute(
        "INSERT INTO import_jobs(user_id,bot_id,source,chat_id,message_id,payload) VALUES (?,?,?,?,?,?)",
        (1, bot.id, "cats", 1, 99, json.dumps(payload)),
    )
    job = (await db.rows("SELECT * FROM import_jobs"))[0]
    row, _ = await batch.schedule(job)
    await queue.tick()
    await asyncio.gather(*(task for _, task in list(queue.running.values())))
    assert (await queue.get(row["id"]))["status"] == "PENDING"
    saved = (await db.rows("SELECT * FROM import_jobs"))[0]
    assert saved["status"] == "queued"
    assert not json.loads(saved["payload"])["items"][0].get("mutation_pending")
    await db.execute("UPDATE processing_tasks SET available_at=0")
    await queue.tick()
    await asyncio.gather(*(task for _, task in list(queue.running.values())))
    assert (await queue.get(row["id"]))["status"] == "COMPLETED"
    assert (await db.rows("SELECT status FROM import_jobs"))[0]["status"] == "done"
    assert bot.add_sticker_to_set.await_count == 2
