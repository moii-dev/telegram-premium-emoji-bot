import asyncio
import io
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

from aiogram import Bot, Dispatcher, F, Router
from aiogram.fsm.storage.memory import SimpleEventIsolation
from aiogram.types import CallbackQuery, Chat, Message, PhotoSize, Update, User
from PIL import Image

from bot.handlers.extensions import upload
from bot.handlers.main import on_error
from bot.middleware import AdmissionMiddleware, AlbumMiddleware
from bot.queue import MutationFence, QueueFSM, QueueMiddleware, QueueUI, cancel_task
from bot.states.storage import SQLiteStorage
from config.settings import Settings
from services.emoji_service import EmojiService
from services.image_processor import ImageProcessor
from services.instant_emoji import InstantEmoji
from services.photo_album import PhotoAlbum
from services.task_queue import TaskQueueManager


async def build(db, tmp_path):
    bot = Bot("123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijk")
    bot.session.middleware(MutationFence())
    settings = Settings(
        _env_file=None, bot_token=bot.token, data_dir=tmp_path, min_available_ram_mb=0, min_free_disk_mb=0
    )
    chat = Chat(id=1, type="private")
    bot.session.make_request = AsyncMock(
        return_value=Message(message_id=90, date=datetime.now(UTC), chat=chat).as_(bot)
    )
    emojis = EmojiService(db, ImageProcessor(None), settings)
    instant = InstantEmoji(emojis)
    queue = TaskQueueManager(db, settings, bot.id, QueueUI(bot))
    await queue.initialize()
    dp = Dispatcher(
        storage=SQLiteStorage(db),
        events_isolation=SimpleEventIsolation(),
        disable_fsm=True,
        db=db,
        settings=settings,
        task_queue=queue,
        emojis=emojis,
        instant=instant,
        photo_albums=PhotoAlbum(bot, db, instant, settings),
        video_emoji=None,
        pack_manager=SimpleNamespace(add_default=AsyncMock(return_value=None)),
    )
    dp.update.outer_middleware(AdmissionMiddleware(100))
    dp.update.outer_middleware(AlbumMiddleware(0.01))
    dp.update.outer_middleware(QueueFSM(dp.fsm))
    dp.update.outer_middleware(QueueMiddleware(queue, dp, bot))
    router = Router()
    router.callback_query.register(cancel_task, F.data.startswith("queuecancel:"))
    router.error.register(on_error)
    dp.include_router(router)
    return bot, dp, queue, router


def photo(n, group=None):
    return Update(
        update_id=n,
        message=Message(
            message_id=n,
            date=datetime.now(UTC),
            chat=Chat(id=1, type="private"),
            from_user=User(id=1, is_bot=False, first_name="Test"),
            media_group_id=group,
            photo=[PhotoSize(file_id=str(n), file_unique_id=str(n), width=100, height=100, file_size=100)],
        ),
    )


async def close(bot, dp, queue):
    await queue.close()
    await dp.fsm.events_isolation.close()
    await bot.session.close()


async def test_actual_router_returns_before_work_and_cancel_bypasses_fsm_lock(db, tmp_path):
    bot, dp, queue, router = await build(db, tmp_path)
    entered = asyncio.Event()

    async def slow(message):
        entered.set()
        await asyncio.Event().wait()

    router.message.register(slow, F.photo)
    try:
        await asyncio.wait_for(dp.feed_update(bot, photo(1)), 2)
        assert not entered.is_set()
        row = (await queue.pending())[0]
        await queue.tick()
        await asyncio.wait_for(entered.wait(), 2)
        callback = Update(
            update_id=2,
            callback_query=CallbackQuery(
                id="cancel",
                chat_instance="test",
                from_user=photo(1).message.from_user,
                message=photo(1).message,
                data=f"queuecancel:{row['id']}",
            ),
        )
        await asyncio.wait_for(dp.feed_update(bot, callback), 2)
        await asyncio.gather(*(task for _, task in list(queue.running.values())))
        assert (await queue.get(row["id"]))["status"] == "CANCELLED"
        await dp.feed_update(bot, photo(1))
        assert not await queue.pending()  # Redelivery never restarts a cancelled task.
    finally:
        await close(bot, dp, queue)


async def test_real_queued_photo_and_album_use_subprocess_and_keep_all_items(db, tmp_path):
    bot, dp, queue, router = await build(db, tmp_path)
    router.message.register(upload, F.photo)
    stream = io.BytesIO()
    Image.new("RGB", (120, 80), "blue").save(stream, "PNG")

    async def download(file, destination, **kwargs):
        destination.write(stream.getvalue())

    bot.download = AsyncMock(side_effect=download)
    try:
        await dp.feed_update(bot, photo(1))
        await queue.tick()
        await asyncio.gather(*(task for _, task in list(queue.running.values())))
        assert len(await db.history(1)) == 1
        row = (await db.rows("SELECT * FROM processing_tasks"))[0]
        assert row["status"] == "COMPLETED", row["error_message"]
        methods = [call.args[1].__api_method__ for call in bot.session.make_request.await_args_list]
        assert methods.count("sendMessage") == 1  # Queue and conversion share one status message.
        await asyncio.gather(dp.feed_update(bot, photo(2, "album")), dp.feed_update(bot, photo(3, "album")))
        await queue.tick()
        await asyncio.gather(*(task for _, task in list(queue.running.values())))
        rows = await db.rows("SELECT status,error_message FROM processing_tasks")
        assert all(row["status"] == "COMPLETED" for row in rows), rows
        assert len(await db.batch(1, "album:1")) == 2
        assert not list((tmp_path / "scratch-v2").iterdir())
    finally:
        await close(bot, dp, queue)


async def test_dispatch_errors_become_failed_tasks(db, tmp_path):
    bot, dp, queue, router = await build(db, tmp_path)

    async def broken(message):
        raise ValueError("invalid image")

    router.message.register(broken, F.photo)
    try:
        await dp.feed_update(bot, photo(1))
        row = (await queue.pending())[0]
        await queue.tick()
        await asyncio.gather(*(task for _, task in list(queue.running.values())))
        assert (await queue.get(row["id"]))["status"] == "FAILED"
    finally:
        await close(bot, dp, queue)
