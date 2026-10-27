import asyncio
import logging
import os
import sys
from contextlib import suppress
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.fsm.storage.memory import SimpleEventIsolation
from aiogram.types import BotCommand

from bot import emoji, keyboards
from bot.chat_ui import ChatUI
from bot.handlers.extensions import router as extensions_router
from bot.handlers.main import router
from bot.handlers.mosaic import router as mosaic_router
from bot.handlers.pack_creation import router as pack_creation_router
from bot.handlers.workspace import router as workspace_router
from bot.middleware import AdmissionMiddleware, AlbumMiddleware, FloodRetry, VisualFallback
from bot.queue import MutationFence, QueueFSM, QueueMiddleware, QueueUI
from bot.queue import router as queue_router
from bot.states.storage import SQLiteStorage
from config.settings import Settings
from database.repository import Database
from services.background_remover import BackgroundRemover
from services.batch_processor import BatchProcessor
from services.emoji_service import EmojiService
from services.image_processor import ImageProcessor
from services.instant_emoji import InstantEmoji
from services.mosaic import Mosaic
from services.pack_workspace import PackWorkspace
from services.photo_album import PhotoAlbum
from services.runtime_health import heartbeat
from services.sticker_converter import StickerConverter
from services.sticker_pack_importer import StickerPackImporter
from services.sticker_service import StickerService
from services.task_queue import TaskQueueManager
from services.video_emoji import VideoEmoji


async def main():
    settings = Settings()
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    # Advisory lock lives on the persistent volume, before opening SQLite or Telegram.
    instance_lock = open(settings.data_dir / "instance.lock", "a+")  # noqa: ASYNC230, SIM115
    if sys.platform != "win32":
        import fcntl
        fcntl.flock(instance_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    os.environ.setdefault("U2NET_HOME", str(settings.data_dir.resolve() / "models"))
    os.environ.setdefault("OMP_NUM_THREADS", "2")
    logging.basicConfig(level=settings.log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("aiohttp").setLevel(logging.WARNING)
    db = Database(settings.data_dir / "bot.sqlite3")
    await db.open()
    bot = Bot(settings.bot_token.get_secret_value(), default=DefaultBotProperties(parse_mode="HTML"))
    bot.session.middleware(FloodRetry())
    bot.session.middleware(VisualFallback())
    bot.session.middleware(MutationFence())
    health_task = None
    health_path = settings.data_dir / "health.json"
    health_path.unlink(missing_ok=True)
    task = None
    batch = None
    queue = None
    workspace = None
    try:
        me = await bot.get_me()
        keyboards.COLORED_BUTTONS = settings.colored_buttons
        await emoji.initialize(bot, settings.custom_emoji_enabled, settings.custom_emoji_set_name)
        processor = ImageProcessor(BackgroundRemover(settings.rembg_model), settings.max_image_pixels)
        emojis = EmojiService(db, processor, settings, bot=bot)
        stickers = StickerService(bot, db, me.username)
        video = VideoEmoji(settings)
        batch = BatchProcessor(bot, db, StickerConverter(processor, video), settings, me.username)
        workspace = PackWorkspace(stickers)
        batch.workspace = workspace
        queue = TaskQueueManager(db, settings, bot.id, QueueUI(bot, batch, workspace))
        await queue.initialize()
        mosaic = Mosaic(bot, db, settings, me.username, queue)
        await mosaic.initialize()
        queue.notify.mosaic = mosaic
        await batch.start(queue)
        dp = Dispatcher(
            storage=SQLiteStorage(db),
            events_isolation=SimpleEventIsolation(),
            disable_fsm=True,
            db=db,
            emojis=emojis,
            stickers=stickers,
            settings=settings,
            instant=InstantEmoji(emojis),
            photo_albums=PhotoAlbum(bot, db, InstantEmoji(emojis), settings),
            video_emoji=video,
            workspace=workspace,
            batch_processor=batch,
            importer=StickerPackImporter(bot, db, batch),
            task_queue=queue,
            chat_ui=ChatUI(db, bot),
            mosaic=mosaic,
        )
        # Register outside built-in FSM middleware to bound tasks waiting on per-user locks.
        dp.update.outer_middleware(AdmissionMiddleware(settings.max_pending_jobs))
        dp.update.outer_middleware(AlbumMiddleware())
        dp.update.outer_middleware(QueueFSM(dp.fsm))
        dp.update.outer_middleware(QueueMiddleware(queue, dp, bot))
        dp.include_router(queue_router)
        dp.include_router(mosaic_router)
        dp.include_router(workspace_router)
        dp.include_router(pack_creation_router)
        dp.include_router(extensions_router)
        dp.include_router(router)
        await bot.set_my_commands(
            [
                BotCommand(command="start", description="Р“Р»Р°РІРЅРѕРµ РјРµРЅСЋ"),
                BotCommand(command="cancel", description="РћС‚РјРµРЅРёС‚СЊ РґРµР№СЃС‚РІРёРµ"),
                BotCommand(command="help", description="РџРѕРјРѕС‰СЊ"),
            ]
        )
        task = asyncio.create_task(emojis.maintenance())
        await queue.start()
        health_task = asyncio.create_task(heartbeat(db, bot, queue, health_path))
        await dp.start_polling(
            bot,
            allowed_updates=["message", "callback_query"],
            close_bot_session=False,
            tasks_concurrency_limit=settings.max_pending_jobs * 2,
        )
    finally:
        health_path.unlink(missing_ok=True)
        if health_task:
            health_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await health_task
        if queue:
            await queue.close()
        if batch:
            await batch.close()
        if workspace:
            await workspace.close()
        if task:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        await bot.session.close()
        await db.close()
        instance_lock.close()


if __name__ == "__main__":
    asyncio.run(main())
