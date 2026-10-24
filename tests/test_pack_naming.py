import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey

from bot.handlers.pack_creation import ask_title, confirm_title, edit_title, publish
from bot.states import Flow
from bot.states.storage import SQLiteStorage
from services.pack_naming import DEFAULT_TITLE, base_title, pack_title, technical_name

USERNAME = "CreatePremiumEmojiBot"


def test_titles_normalization_suffix_default_and_parts():
    assert pack_title("  Мои   котики\n", USERNAME) == "Мои котики | @CreatePremiumEmojiBot"
    title = pack_title("Мои котики | @createpremiumemojibot | @CreatePremiumEmojiBot", USERNAME)
    assert title == "Мои котики | @CreatePremiumEmojiBot"
    assert pack_title(title, USERNAME) == title
    assert pack_title(DEFAULT_TITLE, USERNAME).startswith("Мои эмодзи | @")
    assert pack_title("Коты", USERNAME, 2) == "Коты #2 | @CreatePremiumEmojiBot"


@pytest.mark.parametrize("value", ["", "  \n ", "@CreatePremiumEmojiBot"])
def test_empty_titles_rejected(value):
    with pytest.raises(ValueError, match="пустым"):
        base_title(value, USERNAME)


@pytest.mark.parametrize("part", [None, 1, 12])
def test_length_includes_suffix_and_part(part):
    limit = 64 - len(f" | @{USERNAME}") - (len(f" #{part}") if part else 0)
    assert len(pack_title("я" * limit, USERNAME, part)) == 64
    with pytest.raises(ValueError, match="Сократи"):
        pack_title("я" * (limit + 1), USERNAME, part)


def test_technical_names_unique_valid_and_retry_stable():
    names = {technical_name(USERNAME) for _ in range(1000)}
    assert len(names) == 1000
    assert all(
        len(n) <= 64
        and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", n)
        and "__" not in n
        and n.endswith(f"_by_{USERNAME}")
        for n in names
    )
    assert technical_name(USERNAME, "retry") == technical_name(USERNAME, "retry")
    with pytest.raises(ValueError):
        technical_name("x" * 64)


async def test_fsm_confirmation_edit_escape_and_stale_buttons(db):
    state = FSMContext(SQLiteStorage(db), StorageKey(bot_id=1, chat_id=1, user_id=1))
    message = SimpleNamespace(answer=AsyncMock())
    stickers = SimpleNamespace(username=USERNAME, create=AsyncMock())
    await state.update_data(ids=[12, 13])
    await ask_title(message, state)
    await confirm_title(message, state, "<Коты & друзья>", stickers)
    assert await state.get_state() == Flow.confirm_pack.state
    assert "&lt;Коты &amp; друзья&gt;" in message.answer.call_args.args[0]
    buttons = message.answer.call_args.kwargs["reply_markup"].inline_keyboard
    assert [row[0].style for row in buttons] == ["success", "primary", "danger"]
    data = await state.get_data()
    call = SimpleNamespace(data="packconfirm:stale", answer=AsyncMock(), message=message)
    await publish(call, state, db, stickers, None, None)
    stickers.create.assert_not_awaited()
    call.data = "packedit:" + data["confirm_token"]
    await edit_title(call, state)
    assert (await state.get_data())["ids"] == [12, 13]
    assert await state.get_state() == Flow.title.state
    with pytest.raises(ValueError):
        await confirm_title(message, state, "я" * 100, stickers)
    assert (await state.get_data())["ids"] == [12, 13]


async def test_import_confirmation_preserves_source_and_split(db):
    state = FSMContext(SQLiteStorage(db), StorageKey(bot_id=1, chat_id=1, user_id=1))
    await state.update_data(import_source="cats", count=201, split=True)
    message = SimpleNamespace(answer=AsyncMock())
    await confirm_title(message, state, "Коты", SimpleNamespace(username=USERNAME))
    text = message.answer.call_args.args[0]
    assert "Коты #1 | @CreatePremiumEmojiBot" in text
    assert "Коты #2 | @CreatePremiumEmojiBot" in text
    assert (await state.get_data())["import_source"] == "cats"


async def test_publish_only_after_confirmation_and_once(db):
    state = FSMContext(SQLiteStorage(db), StorageKey(bot_id=1, chat_id=1, user_id=1))
    eid = await db.add_emoji(1, "source", "emoji.webm", {})
    await state.update_data(ids=[eid])
    status = SimpleNamespace(edit_text=AsyncMock())
    message = SimpleNamespace(answer=AsyncMock(return_value=status))
    stickers = SimpleNamespace(username=USERNAME, create=AsyncMock(return_value="cats_by_bot"))
    await confirm_title(message, state, "Коты", stickers)
    stickers.create.assert_not_awaited()
    token = (await state.get_data())["confirm_token"]
    call = SimpleNamespace(
        data="packconfirm:" + token, answer=AsyncMock(), message=message, from_user=SimpleNamespace(id=1)
    )
    await publish(call, state, db, stickers, None, None)
    assert stickers.create.call_args.args[1] == "Коты"
    assert stickers.create.call_args.args[2][0]["id"] == eid
    assert await state.get_state() is None
    await publish(call, state, db, stickers, None, None)
    stickers.create.assert_awaited_once()


async def test_custom_import_title_persisted_and_parts_published(db, tmp_path):
    import json

    from aiogram.exceptions import TelegramBadRequest
    from aiogram.methods import GetStickerSet

    from services.batch_processor import BatchProcessor
    from services.sticker_pack_importer import StickerPackImporter

    sticker = SimpleNamespace(file_id="f", file_unique_id="u", is_animated=False, is_video=False, emoji="🙂")
    bot = SimpleNamespace(
        id=10,
        get_sticker_set=AsyncMock(
            return_value=SimpleNamespace(title="Original", sticker_type="regular", stickers=[sticker] * 201)
        ),
        create_new_sticker_set=AsyncMock(return_value=True),
    )
    batch = BatchProcessor(bot, db, None, SimpleNamespace(max_pending_jobs=5), USERNAME)
    importer = StickerPackImporter(bot, db, batch)
    jid = await importer.enqueue(1, "cats", 1, 1, permission=True, split=True, title="Коты")
    job = (await db.rows("SELECT * FROM import_jobs WHERE id=?", (jid,)))[0]
    payload = json.loads(job["payload"])
    assert payload["title"] == "Коты"
    await db.execute("UPDATE import_jobs SET status='running' WHERE id=?", (jid,))
    bot.get_sticker_set.side_effect = TelegramBadRequest(
        method=GetStickerSet(name="x"), message="STICKERSET_INVALID"
    )
    item = {"upload": "file", "kind": "static", "emoji": "🙂"}
    for part in (0, 1):
        assert await batch.publish(job, item, part, payload)
    packs = await db.packs(1, 10)
    assert {p["title"] for p in packs} == {pack_title("Коты", USERNAME, i) for i in (1, 2)}
    assert len({p["name"] for p in packs}) == 2
