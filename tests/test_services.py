import asyncio
import io
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiogram.fsm.storage.base import StorageKey
from aiogram.methods import CreateNewStickerSet
from PIL import Image

from bot.states import Flow
from bot.states.storage import SQLiteStorage
from services.emoji_service import EmojiService
from services.image_processor import ImageProcessor, Options
from services.sticker_service import StickerService


async def test_owner_isolation_and_storage(db):
    eid = await db.add_emoji(1, "source", "result", {})
    assert (await db.emoji(1, eid))["id"] == eid
    with pytest.raises(ValueError):
        await db.emoji(2, eid)
    await db.save_pack(1, "test_by_bot", "Title", 10)
    with pytest.raises(ValueError):
        await db.pack(2, 1, 10)
    with pytest.raises(ValueError):
        await db.pack(1, 1, 11)
    store = SQLiteStorage(db)
    key = StorageKey(bot_id=10, chat_id=1, user_id=1)
    await store.set_state(key, Flow.title)
    await store.set_data(key, {"ids": [eid]})
    recreated = SQLiteStorage(db)
    assert await recreated.get_state(key) == Flow.title.state
    assert await recreated.get_data(key) == {"ids": [eid]}


async def test_cache_and_retention(db, tmp_path):
    processor = ImageProcessor(None)
    original = processor.process
    count = 0

    def process(*args):
        nonlocal count
        count += 1
        return original(*args)

    processor.process = process
    settings = SimpleNamespace(
        data_dir=tmp_path, max_file_mb=1, max_concurrent_jobs=2, rembg_model="fake", retention_days=1
    )
    service = EmojiService(db, processor, settings)
    stream = io.BytesIO()
    Image.new("RGB", (100, 80), "blue").save(stream, "PNG")
    eid = await service.create(1, stream.getvalue(), Options(remove_bg=False), "album")
    second = await service.create(2, stream.getvalue(), Options(remove_bg=False))
    assert count == 1
    assert len(await db.batch(1, "album")) == 1
    assert (await db.emoji(1, eid))["result"] == (await db.emoji(2, second))["result"]
    old = service.root / "orphan.source"
    old.write_bytes(b"old")
    import os

    os.utime(old, (0, 0))
    await service.cleanup()
    assert not old.exists()
    assert Path((await db.emoji(1, eid))["result"]).exists()
    await db.execute("UPDATE emojis SET created=0")
    await service.cleanup()
    assert len(await db.history(1)) == 1


def bot_mock():
    bot = SimpleNamespace(id=123)
    bot.create_new_sticker_set = AsyncMock(return_value=True)
    bot.get_sticker_set = AsyncMock(
        return_value=SimpleNamespace(sticker_type="custom_emoji", title="Title", stickers=[])
    )
    bot.add_sticker_to_set = AsyncMock(return_value=True)
    bot.set_sticker_set_title = AsyncMock(return_value=True)
    bot.delete_sticker_from_set = AsyncMock(return_value=True)
    return bot


async def test_create_uses_real_contract_and_persists_after_success(db, tmp_path):
    bot = bot_mock()
    service = StickerService(bot, db, "photo_test_bot")
    result = tmp_path / "emoji.png"
    Image.new("RGBA", (100, 100), "red").save(result)
    name = await service.create(1, "Title", [{"result": str(result)}])
    assert name.endswith("_by_photo_test_bot") and len(name) <= 64
    args = bot.create_new_sticker_set.call_args.kwargs
    assert args["sticker_type"] == "custom_emoji"
    assert args["stickers"][0].format == "static"
    # Validate against the installed aiogram model, not just mock keyword acceptance.
    method = CreateNewStickerSet(**args)
    assert method.user_id == 1
    assert (await db.packs(1, 123))[0]["name"] == name


async def test_api_failure_is_not_success(db):
    bot = bot_mock()
    bot.create_new_sticker_set.side_effect = TelegramBadRequest(
        method=CreateNewStickerSet(user_id=1, name="a_by_bot", title="T", stickers=[]), message="denied"
    )
    with pytest.raises(TelegramBadRequest):
        await StickerService(bot, db, "test_bot").create(1, "T", [{"result": "file.png"}])
    assert await db.packs(1, 123) == []
    assert await db.rows("SELECT * FROM pending_packs") == []


async def test_lost_response_reconciles_reserved_name(db):
    bot = bot_mock()
    bot.create_new_sticker_set.side_effect = TelegramNetworkError(
        method=CreateNewStickerSet(user_id=1, name="a_by_bot", title="T", stickers=[]), message="lost"
    )
    service = StickerService(bot, db, "test_bot")
    with pytest.raises(TelegramNetworkError):
        await service.create(1, "T", [{"result": "file.png"}])
    assert not await db.packs(1, 123)
    pending = await db.rows("SELECT * FROM pending_packs")
    await service.reconcile(1)
    assert (await db.packs(1, 123))[0]["name"] == pending[0]["name"]


async def test_add_capacity_partial_errors_and_rename(db):
    bot = bot_mock()
    service = StickerService(bot, db, "test_bot")
    await db.save_pack(1, "a_by_test_bot", "Title", 123)
    pack = (await db.packs(1, 123))[0]
    await service.rename(1, pack["id"], "New title")
    assert (await db.packs(1, 123))[0]["title"] == "New title | @test_bot"
    bot.get_sticker_set.return_value.stickers = [object()] * 200
    with pytest.raises(ValueError, match="200"):
        await service.add(1, pack["id"], [{"result": "file.png"}])
    bot.get_sticker_set.return_value.stickers = []
    bot.add_sticker_to_set.side_effect = [True, RuntimeError("network")]
    with pytest.raises(ValueError, match="1 из 2"):
        await service.add(1, pack["id"], [{"result": "a"}, {"result": "b"}])


async def test_database_concurrent_users(db):
    await asyncio.gather(*(db.add_emoji(uid, "s", "r", {}) for uid in range(1, 30)))
    assert len(await db.rows("SELECT * FROM emojis")) == 29


async def test_legacy_defaults_reset_once_without_losing_history(db):
    eid = await db.add_emoji(1, "source", "result", {"remove_bg": True})
    await db.set_options(1, {"mode": "auto", "remove_bg": True})
    await db.execute("DELETE FROM migrations WHERE name='preserve_background_v2'")
    await db.close()
    await db.open()
    assert await db.options(1) == {}
    assert (await db.emoji(1, eid))["source"] == "source"
    await db.set_options(1, {"mode": "remove", "remove_bg": True})
    await db.close()
    await db.open()
    assert (await db.options(1))["remove_bg"] is True


async def test_delete_verifies_identity_and_telegram_result(db):
    bot = bot_mock()
    service = StickerService(bot, db, "test_bot")
    await db.save_pack(1, "a_by_test_bot", "Title", 123)
    pid = (await db.packs(1, 123))[0]["id"]
    bot.get_sticker_set.return_value.stickers = [
        SimpleNamespace(file_id="a", file_unique_id="first"),
        SimpleNamespace(file_id="b", file_unique_id="second"),
    ]
    with pytest.raises(ValueError, match="изменился"):
        await service.delete(1, pid, 1, "first")
    bot.delete_sticker_from_set.assert_not_awaited()
    await service.delete(1, pid, 1, "second")
    bot.delete_sticker_from_set.assert_awaited_once_with(sticker="b")
    bot.delete_sticker_from_set.return_value = False
    with pytest.raises(ValueError, match="не подтвердил"):
        await service.delete(1, pid, 1, "second")
