import asyncio
import io
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot, Dispatcher, F, Router
from aiogram.fsm.storage.memory import SimpleEventIsolation
from aiogram.types import Chat, Message, PhotoSize, Update, User
from PIL import Image

from bot.handlers.extensions import upload
from bot.handlers.main import selected
from bot.middleware import AdmissionMiddleware, AlbumMiddleware
from bot.states.storage import SQLiteStorage
from services.emoji_service import EmojiService
from services.image_processor import ImageProcessor
from services.instant_emoji import InstantEmoji
from services.photo_album import PhotoAlbum


def message(number, group="album", uid=1):
    return SimpleNamespace(
        message_id=number,
        media_group_id=group,
        chat=SimpleNamespace(id=uid),
        from_user=SimpleNamespace(id=uid),
        photo=[SimpleNamespace(file_id=str(number), file_size=100)],
        document=None,
        answer=AsyncMock(return_value=SimpleNamespace(message_id=90)),
    )


async def test_album_collection_before_fsm_orders_and_deduplicates():
    middleware = AlbumMiddleware(delay=0.01)
    handler = AsyncMock()
    data = {}
    first = asyncio.create_task(middleware(handler, SimpleNamespace(message=message(2)), data))
    await asyncio.sleep(0)
    await middleware(handler, SimpleNamespace(message=message(1)), {})
    await middleware(handler, SimpleNamespace(message=message(1)), {})
    other = asyncio.create_task(middleware(handler, SimpleNamespace(message=message(3, uid=2)), {}))
    await asyncio.gather(first, other)
    assert handler.await_count == 2
    assert [m.message_id for m in data["album_messages"]] == [1, 2]
    assert middleware.groups == {}


async def test_collection_cancellation_releases_group():
    middleware = AlbumMiddleware(delay=1)
    task = asyncio.create_task(middleware(AsyncMock(), SimpleNamespace(message=message(1)), {}))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert middleware.groups == {}


def album_service(db, tmp_path):
    settings = SimpleNamespace(
        data_dir=tmp_path,
        max_file_mb=1,
        max_concurrent_jobs=2,
        rembg_model="fake",
        retention_days=1,
        media_timeout=10,
    )
    emojis = EmojiService(db, ImageProcessor(None), settings)
    bot = SimpleNamespace(
        id=10,
        download=AsyncMock(),
        edit_message_text=AsyncMock(),
        edit_message_media=AsyncMock(),
        send_photo=AsyncMock(return_value=SimpleNamespace(message_id=91)),
    )
    return PhotoAlbum(bot, db, InstantEmoji(emojis), settings)


async def test_album_retry_persists_results_and_only_downloads_failed(db, tmp_path):
    service = album_service(db, tmp_path)
    stream = io.BytesIO()
    Image.new("RGB", (200, 100), "blue").save(stream, "PNG")
    fail = True

    async def download(file, destination, **kwargs):
        if file == "2" and fail:
            raise RuntimeError("secret transport details")
        destination.write(stream.getvalue())

    service.bot.download.side_effect = download
    messages = [message(1), message(2)]
    await service.create(messages)
    rows = await db.rows("SELECT * FROM photo_albums")
    job = rows[0]
    payload = json.loads(job["payload"])
    first_eid = payload["items"][0]["eid"]
    assert "eid" not in payload["items"][1]
    final = service.bot.edit_message_text.call_args.kwargs
    assert "Обработано 2 из 2" in final["text"]
    assert "secret" not in final["text"]
    buttons = [b for row in final["reply_markup"].inline_keyboard for b in row]
    assert any(b.callback_data == f"albumretry:{job['id']}" for b in buttons)
    assert len(await selected(db, 1, first_eid, "batch")) == 1

    # Recreate service to verify retries use SQLite, not in-memory result state.
    restored = PhotoAlbum(service.bot, db, service.instant, service.settings)
    fail = False
    await restored.resume(1, job["id"])
    assert [call.args[0] for call in service.bot.download.await_args_list] == ["1", "2", "2"]
    assert len(await selected(db, 1, first_eid, "batch")) == 2
    assert len(await db.history(1)) == 2
    service.bot.send_photo.assert_awaited_once()
    service.bot.edit_message_media.assert_awaited_once()
    with Image.open(io.BytesIO(service.bot.send_photo.call_args.kwargs["photo"].data)) as sheet:
        assert sheet.size == (120, 130)
    final = service.bot.edit_message_text.call_args.kwargs
    assert "Добавить 2 эмодзи" in final["reply_markup"].inline_keyboard[0][0].text
    assert "Повторить" not in str(final["reply_markup"])
    assert messages[0].answer.await_count == 1
    messages[1].answer.assert_not_awaited()

    with pytest.raises(ValueError, match="недоступен"):
        await restored.resume(2, job["id"])
    service.bot.id = 11
    with pytest.raises(ValueError, match="недоступен"):
        await restored.resume(1, job["id"])


async def test_album_all_invalid_has_retry_without_publication_and_preserves_history(db, tmp_path):
    service = album_service(db, tmp_path)
    invalid = message(1)
    invalid.photo = []
    await service.create([invalid])
    service.bot.download.assert_not_awaited()
    service.bot.send_photo.assert_not_awaited()
    final = service.bot.edit_message_text.call_args.kwargs
    assert "Готово: 0" in final["text"]
    buttons = [b.callback_data for row in final["reply_markup"].inline_keyboard for b in row]
    assert any(b.startswith("albumretry:") for b in buttons)
    assert not any(b.startswith("choose:") for b in buttons)
    await db.execute("UPDATE photo_albums SET created=0")
    await service.instant.emojis.cleanup()
    assert len(await db.rows("SELECT * FROM photo_albums")) == 1


async def test_dispatch_album_reaches_upload_once_before_user_isolation(db, tmp_path):
    service = album_service(db, tmp_path)
    bot = Bot("123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijk")
    chat = Chat(id=1, type="private")
    now = datetime.now(UTC)
    bot.session.make_request = AsyncMock(return_value=Message(message_id=90, date=now, chat=chat).as_(bot))
    stream = io.BytesIO()
    Image.new("RGB", (100, 100), "red").save(stream, "PNG")

    async def download(file, destination, **kwargs):
        destination.write(stream.getvalue())

    bot.download = AsyncMock(side_effect=download)
    service.bot = bot
    manager = SimpleNamespace(add_default=AsyncMock())
    dp = Dispatcher(
        storage=SQLiteStorage(db),
        events_isolation=SimpleEventIsolation(),
        disable_fsm=True,
        db=db,
        emojis=service.instant.emojis,
        settings=service.settings,
        instant=service.instant,
        video_emoji=None,
        pack_manager=manager,
        photo_albums=service,
    )
    dp.update.outer_middleware(AdmissionMiddleware(12))
    dp.update.outer_middleware(AlbumMiddleware(delay=0.01))
    dp.update.outer_middleware(dp.fsm)
    router = Router()
    router.message.register(upload, F.photo)
    dp.include_router(router)
    updates = [
        Update(
            update_id=n,
            message=Message(
                message_id=n,
                date=now,
                chat=chat,
                from_user=User(id=1, is_bot=False, first_name="Test"),
                media_group_id="group",
                photo=[
                    PhotoSize(
                        file_id=str(n),
                        file_unique_id=str(n),
                        width=100,
                        height=100,
                        file_size=100,
                    )
                ],
            ),
        )
        for n in (1, 2)
    ]
    try:
        await asyncio.gather(*(dp.feed_update(bot, update) for update in updates))
        methods = [call.args[1].__api_method__ for call in bot.session.make_request.await_args_list]
        assert methods.count("sendMessage") == 1
        assert methods.count("sendPhoto") == 1
        assert "sendDocument" not in methods
        assert len(await db.batch(1, "album:1")) == 2
        manager.add_default.assert_not_awaited()
    finally:
        await dp.storage.close()
        await dp.fsm.events_isolation.close()
        await bot.session.close()
