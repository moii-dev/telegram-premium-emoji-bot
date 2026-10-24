import asyncio
import base64
import io
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from bot.handlers.extensions import save_video
from config.settings import Settings
from database.repository import Database
from services.batch_processor import BatchProcessor
from services.emoji_service import EmojiService
from services.image_processor import ImageProcessor, Options
from services.task_context import current_task
from services.task_files import cleanup_scratch, task_directory
from services.task_queue import TaskQueueManager, TaskType


def setup(db, tmp_path):
    cfg = Settings(_env_file=None, bot_token="123:test", data_dir=tmp_path,
                   min_available_ram_mb=0, min_free_disk_mb=0)
    stream = io.BytesIO()
    Image.new("RGB", (240, 120), "blue").save(stream, "PNG")
    raw = stream.getvalue()
    media = {"original": raw}

    async def upload(**kwargs):
        data = Path(kwargs["sticker"].path).read_bytes()
        key = "result-" + str(len(media))
        media[key] = data
        return SimpleNamespace(file_id=key, file_unique_id=key)

    async def download(file, destination, **kwargs):
        destination.write(media[file])

    bot = SimpleNamespace(id=123, upload_sticker_file=AsyncMock(side_effect=upload),
                          download=AsyncMock(side_effect=download))
    return cfg, EmojiService(db, ImageProcessor(None), cfg, bot=bot), raw


def assert_no_original(tmp_path, raw):
    encoded = base64.b64encode(raw)
    for path in tmp_path.rglob("*"):
        if path.is_file():
            data = path.read_bytes()
            assert raw not in data, path
            assert encoded not in data, path


async def test_photo_has_remote_history_and_no_original_even_in_sqlite(db, tmp_path):
    _cfg, service, raw = setup(db, tmp_path)
    eid = await service.create(1, raw, Options(), source_file_id="original")
    record = await db.emoji(1, eid)
    assert record["source"] == "telegram:original"
    assert (await db.rows("SELECT * FROM emoji_media"))[0]["file_id"].startswith("result-")
    assert_no_original(tmp_path, raw)
    # Original-dependent editor still works by fetching Telegram, without a disk copy.
    await service.reprocess(1, eid, Options(layout="crop"))
    await service.analyze(record)
    assert_no_original(tmp_path, raw)


@pytest.mark.parametrize("outcome", ["success", "error", "cancel"])
@pytest.mark.parametrize("suffix", [".gif", ".mp4", ".mov", ".webm"])
async def test_video_original_removed_for_every_exit(db, tmp_path, outcome, suffix):
    _cfg, service, _ = setup(db, tmp_path)
    raw = b"private-original-video-sentinel"
    entered = asyncio.Event()

    async def convert(source, target, *args):
        assert source.read_bytes() == raw
        entered.set()
        if outcome == "error":
            raise ValueError("bad video")
        if outcome == "cancel":
            await asyncio.Future()
        target.write_bytes(b"converted-webm")
        return target

    task = asyncio.create_task(save_video(1, raw, suffix, service, SimpleNamespace(convert=convert),
                                          source_file_id="original"))
    await entered.wait()
    if outcome == "cancel":
        task.cancel()
    if outcome == "success":
        eid = await task
        assert (await db.emoji(1, eid))["source"] == "telegram:original"
    else:
        with pytest.raises(asyncio.CancelledError if outcome == "cancel" else ValueError):
            await task
    assert not list((tmp_path / "scratch-v2").iterdir())
    assert_no_original(tmp_path, raw)


@pytest.mark.parametrize("outcome", ["error", "cancel"])
async def test_photo_original_not_persisted_on_failure(db, tmp_path, outcome, monkeypatch):
    cfg, service, raw = setup(db, tmp_path)

    async def process(*args, **kwargs):
        with task_directory(cfg) as name:
            (Path(name) / "input").write_bytes(raw)
            raise asyncio.CancelledError() if outcome == "cancel" else ValueError("failed")

    monkeypatch.setattr("services.cpu_runner.run_cpu", process)
    token = current_task.set({"row": {"id": 1}})
    try:
        with pytest.raises(asyncio.CancelledError if outcome == "cancel" else ValueError):
            await service.create(1, raw, Options(), source_file_id="original")
    finally:
        current_task.reset(token)
    assert_no_original(tmp_path, raw)
    assert await db.history(1) == []


async def test_cache_limits_preserve_history_and_restore_from_telegram(db, tmp_path):
    cfg, service, raw = setup(db, tmp_path)
    eid = await service.create(1, raw, Options(), source_file_id="original")
    record = await db.emoji(1, eid)
    result = Path(record["result"])
    os.utime(result, (0, 0))
    await service.cleanup()
    assert not result.exists()
    assert len(await db.history(1)) == 1
    await db.emoji(1, eid)
    assert result.exists()
    cfg.image_cache_max_mb = 1
    cfg.image_cache_ttl_seconds = 10**10
    for n in range(3):
        path = service.root / f"partial-{n}.png"
        path.write_bytes(b"x" * 600_000)
        os.utime(path, (1, 1))
    await service.cleanup()
    assert sum(p.stat().st_size for p in service.root.iterdir()) <= 1024**2
    assert len(await db.history(1)) == 1


async def test_restart_preserves_active_task_and_cleans_only_after_terminal_state(db, tmp_path):
    cfg, _service, raw = setup(db, tmp_path)
    manager = TaskQueueManager(db, cfg, 123)
    await manager.initialize()
    row, _ = await manager.enqueue(1, 1, TaskType.VIDEO, {}, "restart", input_file="telegram:original")
    await db.execute("UPDATE processing_tasks SET status='PROCESSING' WHERE id=?", (row["id"],))
    # Real abrupt interpreter exit leaves TemporaryDirectory behind.
    code = """
import os,sys
from pathlib import Path
from types import SimpleNamespace
from services.task_context import current_task
from services.task_files import task_directory
current_task.set({'row': {'id': int(sys.argv[2])}})
with task_directory(SimpleNamespace(data_dir=Path(sys.argv[1]))) as name:
    (Path(name)/'input').write_bytes(b'restart-original-sentinel')
    os._exit(0)
"""
    process = await asyncio.create_subprocess_exec(sys.executable, "-c", code, str(tmp_path), str(row["id"]))
    assert await asyncio.wait_for(process.wait(), 15) == 0
    orphan = tmp_path / "scratch-v2" / "job-999-dead"
    orphan.mkdir()
    (orphan / "input").write_bytes(raw)
    await manager.recover()
    assert not orphan.exists()
    assert list((tmp_path / "scratch-v2").glob(f"job-{row['id']}-*"))
    assert (await manager.get(row["id"]))["status"] == "PENDING"
    await manager.cancel(1, row["id"])
    assert not list((tmp_path / "scratch-v2").iterdir())


async def test_active_results_and_live_scratch_are_protected(db, tmp_path):
    cfg, service, raw = setup(db, tmp_path)
    eid = await service.create(1, raw, Options(), source_file_id="original")
    record = await db.emoji(1, eid)
    manager = TaskQueueManager(db, cfg, 123)
    await manager.initialize()
    row, _ = await manager.enqueue(1, 1, TaskType.PHOTO, {"dependencies": [record["result"]]}, "active")
    os.utime(record["result"], (0, 0))
    with task_directory(cfg) as directory:
        cleanup_scratch(cfg)
        assert Path(directory).exists()
    await service.cleanup()
    assert Path(record["result"]).exists()
    await manager.finish(row, "COMPLETED")
    await service.cleanup()
    assert not Path(record["result"]).exists()


async def test_expired_task_cleanup_and_legacy_untouched(db, tmp_path):
    cfg, service, raw = setup(db, tmp_path)
    manager = TaskQueueManager(db, cfg, 123)
    await manager.initialize()
    row, _ = await manager.enqueue(1, 1, TaskType.VIDEO, {}, "expired")
    await db.execute("UPDATE processing_tasks SET created_at=0 WHERE id=?", (row["id"],))
    for name in ("images", "scratch"):
        directory = tmp_path / name
        directory.mkdir()
        (directory / "legacy.source").write_bytes(raw)
    legacy = await db.add_emoji(1, "old.source", "old.png", {})
    await db.execute("UPDATE emojis SET created=0 WHERE id=?", (legacy,))
    await manager.recover()
    await service.cleanup()
    assert (await manager.get(row["id"]))["status"] == "FAILED"
    assert (tmp_path / "images" / "legacy.source").read_bytes() == raw
    assert (tmp_path / "scratch" / "legacy.source").read_bytes() == raw
    assert len(await db.history(1)) == 1


async def test_schema_upgrade_backs_up_existing_history(tmp_path):
    import sqlite3

    path = tmp_path / "legacy.sqlite3"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE sentinel (value TEXT)")
        conn.execute("INSERT INTO sentinel VALUES ('preserved')")
    db = Database(path)
    try:
        await db.open()
        backups = list(tmp_path.glob("*.bak"))
        assert len(backups) == 1
        with sqlite3.connect(backups[0]) as conn:
            assert conn.execute("SELECT value FROM sentinel").fetchone()[0] == "preserved"
            assert not conn.execute("SELECT name FROM sqlite_master WHERE name='emoji_media'").fetchall()
    finally:
        await db.close()


async def test_binary_media_cannot_be_inserted_into_history(db):
    with pytest.raises(TypeError, match="never binary"):
        await db.add_emoji(1, b"original", "result.png", {})
    assert await db.history(1) == []


async def test_cancel_during_process_creation_reaps_child(tmp_path, monkeypatch):
    from services.task_files import spawn_process

    original = asyncio.create_subprocess_exec
    started, release = asyncio.Event(), asyncio.Event()
    processes = []

    async def spawn(*args, **kwargs):
        process = await original(*args, **kwargs)
        processes.append(process)
        started.set()
        await release.wait()
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    task = asyncio.create_task(spawn_process(sys.executable, "-c", "import time; time.sleep(60)"))
    await asyncio.wait_for(started.wait(), 5)
    task.cancel()
    await asyncio.sleep(0)
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 5)
    assert processes[0].returncode is not None


@pytest.mark.parametrize("outcome", ["success", "error", "cancel"])
async def test_import_removes_downloaded_media_on_all_exits(db, tmp_path, outcome):
    cfg, service, raw = setup(db, tmp_path)
    entered = asyncio.Event()

    async def convert(source, directory, kind):
        assert source.read_bytes() == raw
        entered.set()
        if outcome == "cancel":
            await asyncio.Future()
        if outcome == "error":
            raise ValueError("conversion failed")
        target = Path(directory) / "result.png"
        target.write_bytes(b"processed-import")
        return target

    manager = TaskQueueManager(db, cfg, 123)
    await manager.initialize()
    batch = BatchProcessor(service.bot, db, SimpleNamespace(convert=convert), cfg, "test_bot")
    batch.queue = manager
    batch.publish = AsyncMock(return_value=True)
    batch.progress = AsyncMock()
    payload = {"items": [{"kind": "static", "file_id": "original", "status": "pending", "emoji": "x"}]}
    jid = await db.execute(
        "INSERT INTO import_jobs(user_id,bot_id,source,chat_id,message_id,payload) VALUES (?,?,?,?,?,?)",
        (1, 123, "test_pack", 1, 1, json.dumps(payload)),
    )
    row, _ = await manager.enqueue(1, 1, TaskType.STICKER_PACK, {"import_id": jid}, "import-test")
    manager.handlers[TaskType.STICKER_PACK] = batch.run_queued
    task = asyncio.create_task(manager.execute(row))
    await entered.wait()
    if outcome == "cancel":
        task.cancel()
    await task
    assert (await manager.get(row["id"]))["status"] == {
        "success": "COMPLETED", "error": "FAILED", "cancel": "CANCELLED",
    }[outcome]
    assert not list((tmp_path / "scratch-v2").iterdir())
    assert_no_original(tmp_path, raw)


@pytest.mark.parametrize("status", ["COMPLETED", "FAILED", "CANCELLED"])
async def test_terminal_queue_scrubs_snapshot_but_keeps_history(db, tmp_path, status):
    cfg, service, raw = setup(db, tmp_path)
    eid = await service.create(1, raw, Options(), source_file_id="original")
    manager = TaskQueueManager(db, cfg, 123)
    await manager.initialize()
    row, _ = await manager.enqueue(1, 1, TaskType.PHOTO,
                                   {"update": {"caption": "private"}, "fsm": {"data": "private"}}, "scrub")
    await manager.finish(row, status)
    saved = await manager.get(row["id"])
    assert json.loads(saved["payload"]) == {"_storage_policy": 2}
    assert saved["input_file"] is None and saved["output_file"] is None
    assert (await db.emoji(1, eid))["source"] == "telegram:original"
