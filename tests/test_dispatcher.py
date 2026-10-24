import io
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

from aiogram import Bot, Dispatcher
from aiogram.fsm.storage.memory import SimpleEventIsolation
from aiogram.types import CallbackQuery, Chat, Message, PhotoSize, Update, User
from PIL import Image

from bot.handlers.main import router
from bot.middleware import AdmissionMiddleware
from bot.states.storage import SQLiteStorage
from services.emoji_service import EmojiService
from services.image_processor import ImageProcessor


async def test_real_dispatch_start_upload_edit_and_foreign_history(db, tmp_path):
    bot = Bot("123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijk")
    bot.session.make_request = AsyncMock(
        return_value=Message(
            message_id=999, date=datetime.now(UTC), chat=Chat(id=1, type="private"), text="ok"
        ).as_(bot)
    )
    user = User(id=1, is_bot=False, first_name="Test")
    chat = Chat(id=1, type="private")
    settings = SimpleNamespace(
        data_dir=tmp_path, max_file_mb=1, max_concurrent_jobs=2, rembg_model="fake", retention_days=1
    )
    service = EmojiService(db, ImageProcessor(None), settings)
    stream = io.BytesIO()
    Image.new("RGB", (120, 80), "blue").save(stream, "PNG")

    async def download(file, destination):
        destination.write(stream.getvalue())

    bot.download = AsyncMock(side_effect=download)
    dp = Dispatcher(
        storage=SQLiteStorage(db),
        events_isolation=SimpleEventIsolation(),
        disable_fsm=True,
        db=db,
        emojis=service,
        settings=settings,
    )
    dp.update.outer_middleware(AdmissionMiddleware(12))
    dp.update.outer_middleware(dp.fsm)
    dp.include_router(router)
    try:
        await dp.feed_update(
            bot,
            Update(
                update_id=1,
                message=Message(
                    message_id=1,
                    date=datetime.now(UTC),
                    chat=chat,
                    from_user=user,
                    text="/start",
                    entities=[{"type": "bot_command", "offset": 0, "length": 6}],
                ),
            ),
        )
        assert bot.session.make_request.call_args.args[1].text.startswith("✨")
        await dp.feed_update(
            bot,
            Update(
                update_id=2,
                message=Message(
                    message_id=2,
                    date=datetime.now(UTC),
                    chat=chat,
                    from_user=user,
                    photo=[
                        PhotoSize(
                            file_id="photo", file_unique_id="unique", width=120, height=80, file_size=512
                        )
                    ],
                ),
            ),
        )
        record = (await db.history(1))[0]
        assert record["user_id"] == 1
        assert bot.session.make_request.call_args.args[1].__api_method__ == "sendDocument"
        assert "сохранён" in bot.session.make_request.call_args.args[1].caption
        buttons = bot.session.make_request.call_args.args[1].reply_markup.inline_keyboard
        assert any(button.text == "Обрезать до квадрата" for row in buttons for button in row)
        await dp.feed_update(
            bot,
            Update(
                update_id=20,
                callback_query=CallbackQuery(
                    id="auto",
                    from_user=user,
                    chat_instance="test",
                    data=f"apply:{record['id']}:auto",
                    message=Message(message_id=20, date=datetime.now(UTC), chat=chat),
                ),
            ),
        )
        assert "решение за вами" in bot.session.make_request.call_args.args[1].caption
        await dp.feed_update(
            bot,
            Update(
                update_id=3,
                callback_query=CallbackQuery(
                    id="cb",
                    from_user=user,
                    chat_instance="test",
                    data=f"apply:{record['id']}:bigger",
                    message=Message(message_id=3, date=datetime.now(UTC), chat=chat),
                ),
            ),
        )
        assert len(await db.history(1)) == 3
        foreign = await db.add_emoji(2, "private-source", "private-result", {})
        await dp.feed_update(
            bot,
            Update(
                update_id=4,
                callback_query=CallbackQuery(
                    id="cb2",
                    from_user=user,
                    chat_instance="test",
                    data=f"show:{foreign}",
                    message=Message(message_id=4, date=datetime.now(UTC), chat=chat),
                ),
            ),
        )
        method = bot.session.make_request.call_args.args[1]
        assert method.__api_method__ == "sendMessage"
        assert "не найдено" in method.text
    finally:
        await dp.storage.close()
        await dp.fsm.events_isolation.close()
        await bot.session.close()
