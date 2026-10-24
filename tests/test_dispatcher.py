import io
import json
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
        data_dir=tmp_path, max_file_mb=1, max_concurrent_jobs=2, rembg_model="fake", retention_days=1,
        media_timeout=60,
    )
    bot.upload_sticker_file = AsyncMock(return_value=SimpleNamespace(file_id="output", file_unique_id="unique"))
    service = EmojiService(db, ImageProcessor(None), settings, bot=bot)
    stream = io.BytesIO()
    Image.new("RGB", (120, 80), "blue").save(stream, "PNG")

    async def download(file, destination, **kwargs):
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
        assert "<b>Создать Premium Emoji</b>" in bot.session.make_request.call_args.args[1].text
        assert bot.session.make_request.call_args.args[1].parse_mode == "HTML"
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
        assert [button.style for row in buttons for button in row] == ["success", "primary", None, "danger"]
        assert "Настройка эмодзи" in bot.session.make_request.call_args.args[1].caption
        await dp.feed_update(
            bot,
            Update(
                update_id=10,
                callback_query=CallbackQuery(
                    id="render",
                    from_user=user,
                    chat_instance="test",
                    data=f"render:{record['id']}",
                    message=Message(message_id=10, date=datetime.now(UTC), chat=chat),
                ),
            ),
        )
        method = bot.session.make_request.call_args.args[1]
        assert "Эмодзи создан" in method.caption
        assert any(
            b.callback_data.startswith("choose:") for row in method.reply_markup.inline_keyboard for b in row
        )
        assert len(await db.history(1)) == 1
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
        latest = (await db.history(1))[0]
        await dp.feed_update(
            bot,
            Update(
                update_id=30,
                callback_query=CallbackQuery(
                    id="background",
                    from_user=user,
                    chat_instance="test",
                    data=f"apply:{latest['id']}:bgkeep",
                    message=Message(message_id=30, date=datetime.now(UTC), chat=chat),
                ),
            ),
        )
        result = (await db.history(1))[0]
        assert json.loads(result["options"])["scale"] == 1.1
        assert not json.loads(result["options"])["remove_bg"]
        assert "Настройка эмодзи" in bot.session.make_request.call_args.args[1].caption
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
