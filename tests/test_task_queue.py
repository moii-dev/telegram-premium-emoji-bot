import asyncio
import time
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramNetworkError, TelegramRetryAfter
from aiogram.methods import GetMe

from config.settings import Settings
from services.task_context import current_task
from services.task_queue import TaskQueueManager, TaskType


async def setup(db, tmp_path, **changes):
    settings = Settings(
        _env_file=None,
        bot_token="123:token",
        data_dir=tmp_path,
        min_available_ram_mb=0,
        min_free_disk_mb=0,
        **changes,
    )
    queue = TaskQueueManager(db, settings, 123, AsyncMock())
    await queue.initialize()
    return queue


async def submit(queue, uid, kind="PHOTO", key=None, **kwargs):
    row, _ = await queue.enqueue(uid, uid, kind, {}, key or f"{uid}:{kind}", **kwargs)
    return row


async def drain(queue):
    while queue.running:
        await asyncio.gather(*(task for _, task in list(queue.running.values())))


async def test_twenty_photos_keep_event_loop_responsive_and_two_slots(db, tmp_path):
    queue = await setup(db, tmp_path)
    gate = asyncio.Event()
    queue.handlers["PHOTO"] = AsyncMock(side_effect=lambda *_: None)

    async def work(*_):
        await gate.wait()

    queue.handlers["PHOTO"] = work
    for uid in range(20):
        await submit(queue, uid)
    await queue.tick()
    assert len(queue.running) == 2
    assert len(await queue.pending()) == 18
    await asyncio.wait_for(asyncio.sleep(0), 0.1)
    gate.set()
    await drain(queue)
    await queue.close()


async def test_five_gifs_and_two_packs_share_one_heavy_slot(db, tmp_path):
    queue = await setup(db, tmp_path)
    gate = asyncio.Event()

    async def work(*_):
        await gate.wait()

    queue.handlers.update(GIF=work, STICKER_PACK=work)
    for uid in range(5):
        await submit(queue, uid, "GIF")
    for uid in (10, 11):
        await submit(queue, uid, "STICKER_PACK")
    await queue.tick()
    assert len(queue.running) == 1
    assert len(await queue.pending()) == 6
    gate.set()
    await drain(queue)
    await queue.close()


async def test_atomic_dedup_and_user_limit(db, tmp_path):
    queue = await setup(db, tmp_path, max_user_pending_tasks=3)
    results = await asyncio.gather(*(queue.enqueue(1, 1, "PHOTO", {}, "same-update") for _ in range(10)))
    assert sum(created for _, created in results) == 1
    await submit(queue, 1, key="two")
    await submit(queue, 1, key="three")
    with pytest.raises(ValueError):
        await submit(queue, 1, key="four")


async def test_cancel_pending_and_running_releases_slot_after_cleanup(db, tmp_path):
    queue = await setup(db, tmp_path)
    entered, cleaned = asyncio.Event(), asyncio.Event()

    async def work(*_):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0.01)
            cleaned.set()

    queue.handlers["VIDEO"] = work
    active = await submit(queue, 1, "VIDEO")
    waiting = await submit(queue, 2, "VIDEO")
    await queue.tick()
    await entered.wait()
    await queue.cancel(2, waiting["id"])
    await queue.cancel(1, active["id"])
    await drain(queue)
    assert cleaned.is_set()
    assert (await queue.get(active["id"]))["status"] == "CANCELLED"
    assert (await queue.get(waiting["id"]))["status"] == "CANCELLED"


async def test_recovery_requeues_safe_tasks_but_fences_unknown_mutations(db, tmp_path):
    queue = await setup(db, tmp_path)
    safe = await submit(queue, 1)
    uncertain = await submit(queue, 2)
    missing = await submit(queue, 3, input_file=str(tmp_path / "missing"))
    await db.execute("UPDATE processing_tasks SET status='PROCESSING'")
    await db.execute("UPDATE processing_tasks SET mutation_uncertain=1 WHERE id=?", (uncertain["id"],))
    await queue.recover()
    assert (await queue.get(safe["id"]))["status"] == "PENDING"
    assert (await queue.get(uncertain["id"]))["status"] == "FAILED"
    assert (await queue.get(missing["id"]))["status"] == "FAILED"


async def test_low_ram_waits_without_blocking_handlers(db, tmp_path, monkeypatch):
    queue = await setup(db, tmp_path)
    queue.handlers["VIDEO"] = AsyncMock()
    await submit(queue, 1, "VIDEO")
    monkeypatch.setattr(queue, "memory_ok", lambda: False)
    await queue.tick()
    assert not queue.running
    await asyncio.wait_for(asyncio.sleep(0), 0.1)


async def test_low_disk_rejects_heavy_admission_and_pauses_launch(db, tmp_path, monkeypatch):
    queue = await setup(db, tmp_path)
    await submit(queue, 1)
    queue.handlers["PHOTO"] = AsyncMock()
    monkeypatch.setattr(queue, "disk_ok", lambda: False)
    with pytest.raises(ValueError):
        await submit(queue, 2, "VIDEO")
    await queue.tick()
    assert not queue.running


async def test_aging_and_user_fairness(db, tmp_path):
    queue = await setup(db, tmp_path)
    gate = asyncio.Event()

    async def work(*_):
        await gate.wait()

    queue.handlers.update(PHOTO=work, STICKER_PACK=work)
    old = await submit(queue, 1, "STICKER_PACK")
    await db.execute("UPDATE processing_tasks SET created_at=? WHERE id=?", (time.time() - 300, old["id"]))
    await submit(queue, 1, key="photo-a")
    await submit(queue, 2, key="photo-b")
    await queue.tick()
    assert {row["user_id"] for row, _ in queue.running.values()} == {1, 2}
    assert old["id"] in queue.running
    gate.set()
    await drain(queue)


async def test_retry_after_backoff_and_unknown_outcome_never_retried(db, tmp_path):
    queue = await setup(db, tmp_path)
    queue.handlers["PHOTO"] = AsyncMock(
        side_effect=TelegramRetryAfter(method=GetMe(), message="flood", retry_after=40)
    )
    row = await submit(queue, 1)
    await queue.tick()
    await drain(queue)
    saved = await queue.get(row["id"])
    assert saved["status"] == "PENDING" and saved["retry_count"] == 1
    assert saved["available_at"] >= time.time() + 39
    await db.execute("UPDATE processing_tasks SET available_at=0,mutation_uncertain=1")
    queue.handlers["PHOTO"] = AsyncMock(side_effect=TelegramNetworkError(method=GetMe(), message="lost"))
    await queue.tick()
    await drain(queue)
    assert (await queue.get(row["id"]))["status"] == "FAILED"


async def test_timeout_ffmpeg_error_pause_and_resume(db, tmp_path):
    queue = await setup(db, tmp_path, video_timeout=0.02)

    async def work(*_):
        await asyncio.Event().wait()

    queue.handlers["VIDEO"] = work
    row = await submit(queue, 1, "VIDEO")
    await queue.pause(True)
    await queue.tick()
    assert not queue.running
    await queue.pause(False)
    await queue.tick()
    await drain(queue)
    assert "Превышено время обработки" in (await queue.get(row["id"]))["error_message"]
    queue.handlers["VIDEO"] = AsyncMock(side_effect=ValueError("FFmpeg failed"))
    row = await submit(queue, 2, "VIDEO")
    await queue.tick()
    await drain(queue)
    assert (await queue.get(row["id"]))["status"] == "FAILED"


async def test_history_checkpoint_is_idempotent(db, tmp_path):
    queue = await setup(db, tmp_path)
    row = await submit(queue, 1)
    token = current_task.set({"row": row, "manager": queue})
    try:
        first = await db.add_emoji(1, "source", "result", {})
        second = await db.add_emoji(1, "source", "result", {})
        assert first == second
        assert len(await db.history(1)) == 1
    finally:
        current_task.reset(token)


async def test_shutdown_preserves_processing_for_recovery(db, tmp_path):
    queue = await setup(db, tmp_path)
    entered = asyncio.Event()

    async def work(*_):
        entered.set()
        await asyncio.Event().wait()

    queue.handlers["PHOTO"] = work
    row = await submit(queue, 1)
    await queue.tick()
    await entered.wait()
    await queue.close()
    assert (await queue.get(row["id"]))["status"] == "PROCESSING"
    replacement = await setup(db, tmp_path)
    await replacement.recover()
    assert (await replacement.get(row["id"]))["status"] == "PENDING"


async def test_history_cleanup_preserves_files_of_pending_edits(db, tmp_path):
    from services.emoji_service import EmojiService
    from services.image_processor import ImageProcessor

    queue = await setup(db, tmp_path)
    service = EmojiService(db, ImageProcessor(None), queue.settings)
    source, result = service.root / "old.source", service.root / "old.png"
    source.write_bytes(b"source")
    result.write_bytes(b"result")
    eid = await db.add_emoji(1, str(source), str(result), {})
    await db.execute("UPDATE emojis SET created=0")
    await queue.enqueue(
        1,
        1,
        "BACKGROUND_REMOVAL",
        {"dependencies": [str(source), str(result)]},
        "edit",
        input_file=str(source),
    )
    await service.cleanup()
    assert (await db.emoji(1, eid))["source"] == str(source)
    assert source.exists() and result.exists()


async def test_admin_commands_reject_other_users_and_persist_pause(db, tmp_path):
    from types import SimpleNamespace

    from bot.queue import queue_admin

    queue = await setup(db, tmp_path)
    queue.settings.admin_ids = [99]
    message = SimpleNamespace(from_user=SimpleNamespace(id=1), text="/queue_pause", answer=AsyncMock())
    await queue_admin(message, queue.settings, queue)
    assert "только администраторам" in message.answer.call_args.args[0]
    assert not (await db.rows("SELECT paused FROM queue_control"))[0]["paused"]
    message.from_user.id = 99
    await queue_admin(message, queue.settings, queue)
    replacement = await setup(db, tmp_path)
    assert (await db.rows("SELECT paused FROM queue_control"))[0]["paused"]
    message.text = "/queue_resume"
    await queue_admin(message, queue.settings, replacement)
    assert not (await db.rows("SELECT paused FROM queue_control"))[0]["paused"]


def test_all_required_task_types_exist():
    assert set(TaskType) == {"PHOTO", "GIF", "VIDEO", "STICKER_PACK", "BACKGROUND_REMOVAL", "PACK_EDIT", "MOSAIC"}
