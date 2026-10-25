"""Only known bot prompts may be removed, after successful replacement."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiogram.methods import DeleteMessage, SendMessage

from bot.chat_ui import ChatUI
from bot.handlers.main import start


def bot():
    return SimpleNamespace(id=10, delete_message=AsyncMock(return_value=True), edit_message_text=AsyncMock())


async def test_screen_cleanup_is_owned_and_survives_restart(db):
    api = bot()
    ui = ChatUI(db, api)
    await ui.replace(1, 1, 101)
    await ui.replace(2, 2, 201)
    await ChatUI(db, api).replace(1, 1, 102)
    api.delete_message.assert_awaited_once_with(chat_id=1, message_id=101)
    assert len(await db.rows("SELECT * FROM chat_screens")) == 2
    # Re-rendering the same message must not delete it.
    await ui.replace(1, 1, 102)
    assert api.delete_message.await_count == 1


async def test_failed_new_menu_preserves_previous_message_and_state(db):
    api = bot()
    ui = ChatUI(db, api)
    await ui.replace(1, 1, 100)
    message = SimpleNamespace(
        chat=SimpleNamespace(id=1),
        from_user=SimpleNamespace(id=1),
        answer=AsyncMock(
            side_effect=TelegramNetworkError(method=SendMessage(chat_id=1, text="x"), message="offline")
        ),
    )
    state = SimpleNamespace(clear=AsyncMock())
    with pytest.raises(TelegramNetworkError):
        await start(message, state, ui)
    api.delete_message.assert_not_awaited()
    state.clear.assert_not_awaited()
    assert (await db.rows("SELECT message_id FROM chat_screens"))[0]["message_id"] == 100


async def test_warning_is_updated_then_removed_after_correction(db):
    api = bot()
    ui = ChatUI(db, api)
    message = SimpleNamespace(
        chat=SimpleNamespace(id=1),
        from_user=SimpleNamespace(id=1),
        answer=AsyncMock(return_value=SimpleNamespace(message_id=50)),
    )
    await ui.warning(message, "Invalid input")
    await ui.warning(message, "Try again")
    message.answer.assert_awaited_once()
    api.edit_message_text.assert_awaited_once()
    await ui.replace(1, 1, 60)
    api.delete_message.assert_awaited_once_with(chat_id=1, message_id=50)
    assert not await db.rows("SELECT * FROM chat_screens WHERE role='warning'")


async def test_no_deletion_of_final_result(db):
    api = bot()
    ui = ChatUI(db, api)
    await ui.replace(1, 1, 100)
    await ui.forget(1, 100)
    await ui.replace(1, 1, 200)
    api.delete_message.assert_not_awaited()


async def test_deletion_error_does_not_break_navigation(db):
    api = bot()
    api.delete_message.side_effect = TelegramBadRequest(
        method=DeleteMessage(chat_id=1, message_id=50), message="message to delete not found"
    )
    ui = ChatUI(db, api)
    await ui.replace(1, 1, 50)
    await ui.replace(1, 1, 60)
    assert (await db.rows("SELECT message_id FROM chat_screens"))[0]["message_id"] == 60


async def test_active_pack_progress_is_preserved(db):
    api = bot()
    ui = ChatUI(db, api)
    sid = await db.execute(
        "INSERT INTO pack_sessions(user_id,bot_id,title,chat_id,message_id) VALUES (1,10,?,1,100)", ("Pack",)
    )
    await db.execute("INSERT INTO pack_inputs(session_id,input_key) VALUES (?,?)", (sid, "1:99"))
    await ui.replace(1, 1, 100)
    await ui.replace(1, 1, 200)
    api.delete_message.assert_not_awaited()
    assert await ui.protected(1, 100)


async def test_active_import_progress_is_preserved(db):
    api = bot()
    ui = ChatUI(db, api)
    await db.execute(
        "INSERT INTO import_jobs(user_id,bot_id,source,chat_id,message_id,payload) VALUES (1,10,?,1,100,?)",
        ("cats", "{}"),
    )
    await ui.replace(1, 1, 100)
    await ui.replace(1, 1, 200)
    api.delete_message.assert_not_awaited()


async def test_pack_edit_status_is_kept_if_detailed_result_was_not_delivered(db):
    from bot.queue import QueueUI
    from config.settings import Settings
    from services.task_context import current_task
    from services.task_queue import TaskQueueManager

    api = bot()
    queue = TaskQueueManager(db, Settings(_env_file=None, bot_token="123:token"), api.id)
    await queue.initialize()
    row, _ = await queue.enqueue(1, 1, "PACK_EDIT", {}, "x", message_id=77)
    await db.execute("UPDATE processing_tasks SET status='COMPLETED' WHERE id=?", (row["id"],))
    row = await queue.get(row["id"])
    token = current_task.set({"manager": queue, "row": row})
    try:
        await QueueUI(api)(row, "COMPLETED")
    finally:
        current_task.reset(token)
    api.delete_message.assert_not_awaited()
    api.edit_message_text.assert_awaited_once()


async def test_protected_callback_message_is_kept_while_edit_is_pending(db):
    from config.settings import Settings
    from services.task_queue import TaskQueueManager

    api = bot()
    queue = TaskQueueManager(db, Settings(_env_file=None, bot_token="123:token"), api.id)
    await queue.initialize()
    await queue.enqueue(
        1,
        1,
        "PACK_EDIT",
        {"update": {"callback_query": {"message": {"message_id": 99}}}},
        "x",
        message_id=100,
    )
    ui = ChatUI(db, api)
    await ui.replace(1, 1, 99)
    await ui.replace(1, 1, 101)
    api.delete_message.assert_not_awaited()
    assert await ui.protected(1, 100)
