import asyncio
import hashlib
import io
import json
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PIL import Image

from services.emoji_service import EmojiService, atomic_write
from services.image_processor import ImageProcessor, Options


def setup_service(db, tmp_path):
    processor = ImageProcessor(None)
    settings = SimpleNamespace(
        data_dir=tmp_path, max_file_mb=1, max_concurrent_jobs=2, rembg_model="fake", retention_days=1
    )
    service = EmojiService(db, processor, settings)
    stream = io.BytesIO()
    Image.new("RGB", (200, 100), "blue").save(stream, "PNG")
    return service, stream.getvalue()


def gate_processing(service):
    entered = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    original = service.processor.process

    def process(raw, options):
        loop.call_soon_threadsafe(entered.set)
        if not release.wait(5):
            raise TimeoutError("Test did not release processing")
        return original(raw, options)

    service.processor.process = Mock(side_effect=process)
    return entered, release


async def test_identical_requests_share_processing_but_keep_owner_and_batch(db, tmp_path):
    service, raw = setup_service(db, tmp_path)
    entered, release = gate_processing(service)
    tasks = [asyncio.create_task(service.create(uid, raw, Options(), f"album-{uid}")) for uid in (1, 2, 3)]
    try:
        await asyncio.wait_for(entered.wait(), 2)
        assert len(service._inflight) == 1
        assert service.processor.process.call_count == 1
    finally:
        release.set()
    ids = await asyncio.gather(*tasks)
    records = [await db.emoji(uid, eid) for uid, eid in zip((1, 2, 3), ids, strict=True)]
    assert len(set(ids)) == 3
    assert len({record["result"] for record in records}) == 1
    assert [record["batch"] for record in records] == ["album-1", "album-2", "album-3"]
    with pytest.raises(ValueError):
        await db.emoji(2, ids[0])
    assert not service._inflight
    # Existing disk cache remains compatible with the old key calculation.
    signature = json.dumps([service.processor.VERSION, "fake", Options().dict()], sort_keys=True).encode()
    assert records[0]["result"].endswith(hashlib.sha256(raw + signature).hexdigest() + ".png")
    await service.create(4, raw, Options())
    assert service.processor.process.call_count == 1


async def test_cancelling_first_waiter_does_not_cancel_shared_work(db, tmp_path):
    service, raw = setup_service(db, tmp_path)
    entered, release = gate_processing(service)
    first = asyncio.create_task(service.create(1, raw, Options()))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        second = asyncio.create_task(service.create(2, raw, Options()))
        await asyncio.sleep(0)
        assert len(service._inflight) == 1
    finally:
        release.set()
    eid = await second
    assert (await db.emoji(2, eid))["user_id"] == 2
    assert await db.history(1) == []
    assert service.processor.process.call_count == 1
    assert not service._inflight


async def test_shared_failure_is_evicted_and_retry_works(db, tmp_path):
    service, raw = setup_service(db, tmp_path)
    entered, release = gate_processing(service)
    original = service.processor.process.side_effect
    failing = True

    def process(raw, options):
        result = original(raw, options)
        if failing:
            raise ValueError("Temporary processing failure")
        return result

    service.processor.process.side_effect = process
    tasks = [asyncio.create_task(service.create(uid, raw, Options())) for uid in (1, 2)]
    try:
        await asyncio.wait_for(entered.wait(), 2)
    finally:
        release.set()
    errors = await asyncio.gather(*tasks, return_exceptions=True)
    assert all(isinstance(error, ValueError) for error in errors)
    assert service.processor.process.call_count == 1
    assert not service._inflight
    assert await db.history(1) == []
    failing = False
    await service.create(1, raw, Options())
    assert service.processor.process.call_count == 2


async def test_different_options_run_separately_without_duplicate_waiters_using_slots(db, tmp_path):
    service, raw = setup_service(db, tmp_path)
    entered, release = gate_processing(service)
    duplicate = [asyncio.create_task(service.create(uid, raw, Options())) for uid in range(1, 5)]
    distinct = asyncio.create_task(service.create(5, raw, Options(layout="crop")))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        # Both distinct variants must enter processing while duplicate callers wait.
        async with asyncio.timeout(2):
            while service.processor.process.call_count < 2:
                await asyncio.sleep(0.001)
        assert len(service._inflight) == 2
        assert service.processor.process.call_count == 2
    finally:
        release.set()
    ids = await asyncio.gather(*duplicate, distinct)
    padded = await db.emoji(1, ids[0])
    cropped = await db.emoji(5, ids[-1])
    assert padded["result"] != cropped["result"]
    assert not service._inflight


async def test_abandoned_failure_is_retrieved_and_removed(db, tmp_path):
    service, raw = setup_service(db, tmp_path)
    entered, release = gate_processing(service)
    original = service.processor.process.side_effect

    def process(raw, options):
        original(raw, options)
        raise ValueError("Failed after caller cancellation")

    service.processor.process.side_effect = process
    caller = asyncio.create_task(service.create(1, raw, Options()))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        shared = next(iter(service._inflight.values()))
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller
    finally:
        release.set()
    done = asyncio.Event()
    shared.add_done_callback(lambda task: done.set())
    await asyncio.wait_for(done.wait(), 2)
    assert not service._inflight
    assert not shared._log_traceback  # Failure consumed even without surviving callers.
    assert await db.history(1) == []


async def test_different_variants_share_one_source_write(db, tmp_path, monkeypatch):
    service, raw = setup_service(db, tmp_path)
    entered = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()

    def write(path, data):
        if path.suffix == ".source":
            loop.call_soon_threadsafe(entered.set)
            if not release.wait(5):
                raise TimeoutError("Test did not release source write")
        atomic_write(path, data)

    writer = Mock(side_effect=write)
    monkeypatch.setattr("services.emoji_service.atomic_write", writer)
    tasks = [
        asyncio.create_task(service.create(uid, raw, options))
        for uid, options in ((1, Options()), (2, Options(layout="crop")))
    ]
    try:
        await asyncio.wait_for(entered.wait(), 2)
        assert len(service._inflight) == 2
        assert len(service._source_tasks) == 1
    finally:
        release.set()
    await asyncio.gather(*tasks)
    assert sum(call.args[0].suffix == ".source" for call in writer.call_args_list) == 1
    assert not service._source_tasks
    assert not service._inflight
