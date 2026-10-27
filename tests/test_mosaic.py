import asyncio
import hashlib
import io
import json
import zipfile
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiogram.methods import GetStickerSet, SendMessage
from PIL import Image

from bot.handlers.mosaic import photo
from bot.handlers.workspace import sources
from bot.queue import QueueMiddleware
from bot.states import Flow
from config.settings import Settings
from services.mosaic import Mosaic, composition
from services.mosaic_image import grid, render_archive
from services.task_queue import TaskQueueManager, TaskType


def image(size=(200, 100), color="red"):
    data = io.BytesIO()
    Image.new("RGB", size, color).save(data, "PNG")
    return data.getvalue()


@pytest.mark.parametrize("value,expected", [("4×4", (4, 4)), ("8х5", (8, 5)), ("10", (10, 10)),
                                            (" 2 x 10 ", (2, 10))])
def test_grid(value, expected):
    assert grid(value) == expected


@pytest.mark.parametrize("value", ["1", "11", "0×4", "20x5", "4.5", "-4", "4x", "4x4x4"])
def test_bad_grid(value):
    with pytest.raises(ValueError):
        grid(value)


@pytest.mark.parametrize("size", [(200, 100), (100, 200), (100, 100)])
def test_tiles_preserve_aspect_and_transparent_padding(size):
    raw = render_archive(image(size), {"cols": 4, "rows": 4}, 100_000)
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        assert len(archive.namelist()) == 17
        rebuilt = Image.new("RGBA", (400, 400))
        for i in range(16):
            tile = Image.open(io.BytesIO(archive.read(f"{i}.webp"))).convert("RGBA")
            assert tile.size == (100, 100)
            assert len(archive.read(f"{i}.webp")) < 512 * 1024
            rebuilt.paste(tile, ((i % 4) * 100, (i // 4) * 100))
        bbox = rebuilt.getbbox()
        assert (bbox[2] - bbox[0]) / (bbox[3] - bbox[1]) == size[0] / size[1]


def test_row_major_and_crop():
    source = Image.new("RGB", (200, 200))
    for xy, color in [((0, 0, 100, 100), "red"), ((100, 0, 200, 100), "green"),
                      ((0, 100, 100, 200), "blue"), ((100, 100, 200, 200), "yellow")]:
        source.paste(color, xy)
    data = io.BytesIO()
    source.save(data, "PNG")
    with zipfile.ZipFile(io.BytesIO(render_archive(data.getvalue(), {"cols": 2, "rows": 2}, 100_000))) as archive:
        pixels = [Image.open(io.BytesIO(archive.read(f"{i}.webp"))).getpixel((50, 50))[:3] for i in range(4)]
        assert pixels == [(255, 0, 0), (0, 128, 0), (0, 0, 255), (255, 255, 0)]
    with zipfile.ZipFile(io.BytesIO(render_archive(image(), {"cols": 4, "rows": 4, "mode": "crop"}, 100_000))) as a:
        assert Image.open(io.BytesIO(a.read("0.webp"))).convert("RGBA").getextrema()[3] == (255, 255)


def test_composition_duplicate_ids_and_utf16():
    cells = [{"id": str(i % 2), "emoji": "🟦"} for i in range(100)]
    text, entities = composition(cells, 10)
    assert text.count("\n") == 9
    assert len(entities) == 100
    assert entities[10].offset == 21
    assert entities[-1].offset + entities[-1].length == len(text.encode("utf-16-le")) // 2
    assert {e.custom_emoji_id for e in entities} == {"0", "1"}


def test_input_limits():
    with pytest.raises(ValueError):
        render_archive(image((500, 500)), {"cols": 4, "rows": 4}, 10_000)
    with pytest.raises(ValueError):
        render_archive(b"bad", {"cols": 4, "rows": 4}, 10_000)


async def setup(db, tmp_path, monkeypatch):
    settings = Settings(_env_file=None, bot_token="123:fake", data_dir=tmp_path,
                        min_available_ram_mb=0, min_free_disk_mb=0)
    bot = SimpleNamespace(id=123, send_message=AsyncMock(), send_photo=AsyncMock(),
                          edit_message_text=AsyncMock())
    bot.send_message.return_value = SimpleNamespace(message_id=20, entities=[])
    queue = TaskQueueManager(db, settings, bot.id)
    await queue.initialize()
    service = Mosaic(bot, db, settings, "CreatePremiumEmojiBot", queue)
    await service.initialize()
    raw = image((100, 100))

    async def download(file, destination):
        destination.write(raw)

    async def cpu(raw, settings, operation, options):
        return render_archive(raw, options, settings.max_image_pixels)

    bot.download = AsyncMock(side_effect=download)
    monkeypatch.setattr("services.mosaic.run_cpu", cpu)
    live = SimpleNamespace(stickers=[], sticker_type="custom_emoji")

    async def get_set(**kwargs):
        if not live.stickers:
            raise TelegramBadRequest(method=GetStickerSet(name=kwargs["name"]), message="STICKERSET_INVALID")
        return live

    async def upload(**kwargs):
        digest = hashlib.sha256(kwargs["sticker"].data).hexdigest()
        return SimpleNamespace(file_id=digest, file_unique_id=digest)

    async def add(sticker, **kwargs):
        if not any(s.file_id == sticker.sticker for s in live.stickers):
            live.stickers.append(SimpleNamespace(file_id=sticker.sticker, file_unique_id="custom-" + sticker.sticker,
                custom_emoji_id=str(len(live.stickers) + 1), emoji="🟦"))
        return True

    async def create(stickers, **kwargs):
        for s in stickers:
            await add(s)
        return True

    async def send(chat_id, text, **kwargs):
        return SimpleNamespace(message_id=21, entities=kwargs.get("entities", []))

    bot.get_sticker_set = AsyncMock(side_effect=get_set)
    bot.upload_sticker_file = AsyncMock(side_effect=upload)
    bot.create_new_sticker_set = AsyncMock(side_effect=create)
    bot.add_sticker_to_set = AsyncMock(side_effect=add)
    bot.send_message.side_effect = send
    rid = await service.create(1, {"file_id": "photo", "title": "Test", "cols": 10, "rows": 10, "mode": "pad"})
    return service, queue, bot, rid


async def run(queue):
    row = (await queue.pending())[0]
    await queue.execute(row)
    return await queue.get(row["id"])


async def test_preview_publish_duplicates_resume_and_foreign_access(db, tmp_path, monkeypatch):
    mosaic, queue, bot, rid = await setup(db, tmp_path, monkeypatch)
    with pytest.raises(ValueError):
        await mosaic.get(2, rid)
    with pytest.raises(ValueError, match="предпросмотра"):
        await mosaic.enqueue(1, 1, rid, publish=True)
    await mosaic.enqueue(1, 1, rid)
    assert (await run(queue))["status"] == "COMPLETED"
    bot.create_new_sticker_set.assert_not_called()
    assert bot.send_photo.call_count == 1
    await mosaic.enqueue(1, 1, rid, publish=True)
    with pytest.raises(ValueError, match="уже в очереди"):
        await mosaic.enqueue(1, 1, rid, publish=True)
    assert (await run(queue))["status"] == "COMPLETED"
    render = await mosaic.get(1, rid)
    assert len(json.loads(render["cells"])) == 100
    assert len({c["id"] for c in json.loads(render["cells"])}) == 1
    uploaded = json.loads(render["uploads"])
    assert uploaded["0"]["remote_unique"] != uploaded["0"]["unique"]
    bot.create_new_sticker_set.assert_called_once()
    assert len(bot.create_new_sticker_set.call_args.kwargs["stickers"]) <= 50
    bot.add_sticker_to_set.assert_not_called()
    downloads = bot.download.call_count
    await mosaic.enqueue(1, 1, rid, publish=True, resume=True)
    assert (await run(queue))["status"] == "COMPLETED"
    assert bot.download.call_count == downloads
    bot.create_new_sticker_set.assert_called_once()


async def test_reconcile_lost_creation_response(db, tmp_path, monkeypatch):
    mosaic, queue, bot, rid = await setup(db, tmp_path, monkeypatch)
    await db.execute("UPDATE mosaic_renders SET preview_ready=1 WHERE id=?", (rid,))
    create = bot.create_new_sticker_set.side_effect

    async def lost(**kwargs):
        await create(**kwargs)
        raise TelegramNetworkError(method=GetStickerSet(name="fake"), message="lost")

    bot.create_new_sticker_set.side_effect = lost
    await mosaic.enqueue(1, 1, rid, publish=True)
    row = await run(queue)
    assert row["status"] == "PENDING"
    await db.execute("UPDATE processing_tasks SET status='PROCESSING',mutation_uncertain=1 WHERE id=?", (row["id"],))
    await queue.recover()
    assert (await run(queue))["status"] == "COMPLETED"
    bot.create_new_sticker_set.assert_called_once()


async def test_expiry_keeps_composition_and_packs(db, tmp_path, monkeypatch):
    mosaic, _queue, _bot, rid = await setup(db, tmp_path, monkeypatch)
    await db.execute("UPDATE mosaic_renders SET created=0 WHERE id=?", (rid,))
    await mosaic.purge_sources()
    render = await mosaic.get(1, rid)
    assert "file_id" not in json.loads(render["payload"])
    with pytest.raises(ValueError, match="истёк"):
        await mosaic.enqueue(1, 1, rid)


async def test_permission_rejection_preserves_pack(db, tmp_path, monkeypatch):
    mosaic, queue, bot, rid = await setup(db, tmp_path, monkeypatch)
    await db.execute("UPDATE mosaic_renders SET preview_ready=1 WHERE id=?", (rid,))

    async def reject(chat_id, text, **kwargs):
        if kwargs.get("entities"):
            raise TelegramBadRequest(method=SendMessage(chat_id=1, text=text), message="CUSTOM_EMOJI_INVALID")
        return SimpleNamespace(message_id=21)

    bot.send_message.side_effect = reject
    await mosaic.enqueue(1, 1, rid, publish=True)
    assert (await run(queue))["status"] == "FAILED"
    render = await mosaic.get(1, rid)
    assert render["cells"] and render["pack_name"]
    assert len(await db.packs(1, bot.id)) == 1


async def test_queue_does_not_replay_mosaic_upload_or_overwrite_worker():
    worker = AsyncMock()
    manager = SimpleNamespace(handlers={TaskType.MOSAIC: worker})
    middleware = QueueMiddleware(manager, None, None)
    assert manager.handlers[TaskType.MOSAIC] is worker
    assert await middleware.classify(SimpleNamespace(message=SimpleNamespace(photo=True), callback_query=None),
                                     {"raw_state": Flow.mosaic_photo.state}) is None
    assert any("Мозаика из фото" == b.text for row in sources(1).inline_keyboard for b in row)


async def test_album_rejected_before_source_acceptance():
    message = SimpleNamespace(media_group_id="album")
    with pytest.raises(ValueError, match="без альбома"):
        await photo(message, None, None)


async def test_real_cpu_subprocess(tmp_path):
    from services.cpu_runner import run_cpu

    settings = Settings(_env_file=None, bot_token="123:fake", data_dir=tmp_path)
    async with asyncio.timeout(30):
        raw = await run_cpu(image(), settings, "mosaic", {"cols": 4, "rows": 4})
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        assert "preview.png" in archive.namelist()
        assert len(archive.namelist()) == 17
    assert not list((tmp_path / "scratch-v2").iterdir())


async def test_lost_add_response_with_100_distinct_tiles(db, tmp_path, monkeypatch):
    mosaic, queue, bot, rid = await setup(db, tmp_path, monkeypatch)
    source = Image.new("RGB", (1000, 1000))
    for i in range(100):
        source.paste((i * 2, i, 255 - i), ((i % 10) * 100, (i // 10) * 100,
                                         (i % 10 + 1) * 100, (i // 10 + 1) * 100))
    raw = io.BytesIO()
    source.save(raw, "PNG")

    async def download(file, destination):
        destination.write(raw.getvalue())

    bot.download.side_effect = download
    add = bot.add_sticker_to_set.side_effect
    failed = False

    async def lost(**kwargs):
        nonlocal failed
        result = await add(**kwargs)
        if not failed:
            failed = True
            raise TelegramNetworkError(method=GetStickerSet(name="fake"), message="lost")
        return result

    bot.add_sticker_to_set.side_effect = lost
    await db.execute("UPDATE mosaic_renders SET preview_ready=1 WHERE id=?", (rid,))
    await mosaic.enqueue(1, 1, rid, publish=True)
    assert (await run(queue))["status"] == "PENDING"
    assert (await run(queue))["status"] == "COMPLETED"
    assert bot.add_sticker_to_set.call_count == 99
    assert bot.upload_sticker_file.call_count == 100
    cells = json.loads((await mosaic.get(1, rid))["cells"])
    assert [c["id"] for c in cells] == [str(i) for i in range(1, 101)]


async def test_cancelled_preview_never_creates_set(db, tmp_path, monkeypatch):
    mosaic, queue, bot, rid = await setup(db, tmp_path, monkeypatch)
    await mosaic.enqueue(1, 1, rid)
    row = (await queue.pending())[0]
    await queue.cancel(1, row["id"])
    assert (await queue.get(row["id"]))["status"] == "CANCELLED"
    bot.create_new_sticker_set.assert_not_called()


async def test_real_dispatch_mosaic_flow(db, tmp_path, monkeypatch):
    from datetime import UTC, datetime

    from aiogram import Bot, Dispatcher, F, Router
    from aiogram.fsm.storage.memory import SimpleEventIsolation
    from aiogram.types import CallbackQuery, Chat, Message, PhotoSize, Update, User

    from bot.handlers import mosaic as handlers
    from bot.queue import QueueFSM
    from bot.states.storage import SQLiteStorage

    service, queue, fake, _rid = await setup(db, tmp_path, monkeypatch)
    bot = Bot("123:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijk")
    chat = Chat(id=1, type="private")
    user = User(id=1, is_bot=False, first_name="Test")

    async def request(bot, method, **kwargs):
        return Message(message_id=42, date=datetime.now(UTC), chat=chat,
                       entities=getattr(method, "entities", None))

    bot.session.make_request = AsyncMock(side_effect=request)
    for name in ("download", "upload_sticker_file", "create_new_sticker_set", "get_sticker_set", "add_sticker_to_set"):
        setattr(bot, name, getattr(fake, name))
    service.bot = bot
    dp = Dispatcher(storage=SQLiteStorage(db), events_isolation=SimpleEventIsolation(),
                    disable_fsm=True, mosaic=service, workspace=SimpleNamespace(), settings=service.settings)
    dp.update.outer_middleware(QueueFSM(dp.fsm))
    dp.update.outer_middleware(QueueMiddleware(queue, dp, bot))
    router = Router()
    router.callback_query.register(handlers.start, F.data.startswith("mosaicstart:"))
    router.callback_query.register(handlers.size, Flow.mosaic_grid, F.data.startswith("mosaicsize:"))
    router.callback_query.register(handlers.publish, F.data.startswith("mosaicpublish:"))
    router.message.register(handlers.photo, Flow.mosaic_photo)
    dp.include_router(router)

    async def callback(n, data):
        await dp.feed_update(bot, Update(update_id=n, callback_query=CallbackQuery(id=str(n),
            from_user=user, chat_instance="test", data=data,
            message=Message(message_id=n, date=datetime.now(UTC), chat=chat))))

    try:
        await callback(1, "mosaicstart:0")
        await dp.feed_update(bot, Update(update_id=2, message=Message(message_id=2,
            date=datetime.now(UTC), chat=chat, from_user=user,
            photo=[PhotoSize(file_id="photo", file_unique_id="photo", width=100, height=100)])))
        await callback(3, "mosaicsize:4")
        assert len(await queue.pending()) == 1
        assert (await run(queue))["status"] == "COMPLETED"
        renders = await db.rows("SELECT id FROM mosaic_renders WHERE preview_ready=1")
        assert len(renders) == 1
        await callback(4, f"mosaicpublish:{renders[0]['id']}")
        assert (await run(queue))["status"] == "COMPLETED"
        methods = [call.args[1] for call in bot.session.make_request.call_args_list]
        messages = [m for m in methods if m.__api_method__ == "sendMessage" and getattr(m, "entities", None)]
        assert len(messages) == 1
        assert len(messages[0].entities) == 16
        assert messages[0].text.count("\n") == 3
        assert messages[0].parse_mode is None
    finally:
        await dp.storage.close()
        await dp.fsm.events_isolation.close()
        await bot.session.close()


@pytest.mark.parametrize("reason", ["Bad Request: message is not modified", "Bad Request: message to edit not found"])
async def test_progress_display_rejection_does_not_abort_publication(db, tmp_path, monkeypatch, reason):
    from aiogram.methods import EditMessageText

    mosaic, queue, bot, rid = await setup(db, tmp_path, monkeypatch)
    await db.execute("UPDATE mosaic_renders SET preview_ready=1 WHERE id=?", (rid,))
    bot.edit_message_text.side_effect = TelegramBadRequest(
        method=EditMessageText(text="progress", chat_id=1, message_id=20), message=reason)
    await mosaic.enqueue(1, 1, rid, publish=True)
    assert (await run(queue))["status"] == "COMPLETED"
    assert (await mosaic.get(1, rid))["composition_message"]


async def test_upgrade_partial_pack_created_by_first_release(db, tmp_path, monkeypatch):
    mosaic, queue, bot, rid = await setup(db, tmp_path, monkeypatch)
    await db.execute("UPDATE mosaic_renders SET preview_ready=1 WHERE id=?", (rid,))
    await mosaic.enqueue(1, 1, rid, publish=True)
    assert (await run(queue))["status"] == "COMPLETED"
    render = await mosaic.get(1, rid)
    uploads = json.loads(render["uploads"])
    for u in uploads.values():
        u.pop("remote_unique", None)
    await db.execute("UPDATE mosaic_renders SET cells=NULL,uploads=? WHERE id=?", (json.dumps(uploads), rid))
    await mosaic.enqueue(1, 1, rid, publish=True, resume=True)
    assert (await run(queue))["status"] == "COMPLETED"
    bot.create_new_sticker_set.assert_called_once()
    bot.add_sticker_to_set.assert_not_called()


async def test_bad_request_includes_safe_api_reason(db, tmp_path, monkeypatch):
    mosaic, queue, bot, rid = await setup(db, tmp_path, monkeypatch)
    await db.execute("UPDATE mosaic_renders SET preview_ready=1 WHERE id=?", (rid,))
    bot.get_sticker_set.side_effect = TelegramBadRequest(
        method=GetStickerSet(name="safe"), message="Bad Request: diagnostic reason")
    await mosaic.enqueue(1, 1, rid, publish=True)
    row = await run(queue)
    assert row["status"] == "FAILED"
    assert "getStickerSet: Bad Request: diagnostic reason" in row["error_message"]
