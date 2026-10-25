"""Shared durable FSM steps for every new Premium Emoji pack."""

import secrets

from aiogram import F, Router
from aiogram.fsm.context import FSMContext

from bot import templates as ui
from bot.keyboards import home, keyboard
from bot.states import Flow
from services.pack_naming import DEFAULT_TITLE, base_title, pack_title

router = Router()


async def ask_title(message, state, chat_ui=None):
    await state.set_state(Flow.title)
    sent = await message.answer(
        ui.notice(
            "Название нового набора",
            "Как назовём твой набор Premium Emoji?\n\nНапиши любое название, например: «Мои котики».",
        ),
        parse_mode="HTML",
        reply_markup=keyboard(
            [[("Использовать стандартное название", "packdefault")], [("Отмена", "home", "danger")]]
        ),
    )
    if chat_ui:
        await chat_ui.replace(state.key.user_id, message.chat.id, sent.message_id)


async def confirm_title(message, state, value, stickers, chat_ui=None):
    data = await state.get_data()
    base = base_title(value, stickers.username)
    count = data.get("count", len(data.get("ids", [])))
    parts = (count + 199) // 200
    titles = [pack_title(base, stickers.username, n if parts > 1 else None) for n in range(1, parts + 1)]
    token = secrets.token_hex(6)
    await state.update_data(pack_title=base, confirm_token=token)
    await state.set_state(Flow.confirm_pack)
    sent = await message.answer(
        ui.notice(
            "Новый набор Premium Emoji",
            "Название: "
            + "\n".join(titles)
            + f"\n\nЭмодзи: {count}\nТип: Premium Emoji\n\nВсё готово к созданию!",
        ),
        parse_mode="HTML",
        reply_markup=keyboard(
            [
                [("Создать набор", f"packconfirm:{token}", "success")],
                [("Изменить название", f"packedit:{token}", "primary")],
                [("Отмена", "home", "danger")],
            ]
        ),
    )
    if chat_ui:
        await chat_ui.replace(state.key.user_id, message.chat.id, sent.message_id)


@router.message(Flow.title, F.text)
async def title(message, state: FSMContext, stickers, chat_ui=None):
    await confirm_title(message, state, message.text, stickers, chat_ui)


@router.callback_query(Flow.title, F.data == "packdefault")
async def default_title(call, state: FSMContext, stickers, chat_ui=None):
    await call.answer()
    await confirm_title(call.message, state, DEFAULT_TITLE, stickers, chat_ui)


@router.callback_query(Flow.confirm_pack, F.data.startswith("packedit:"))
async def edit_title(call, state: FSMContext, chat_ui=None):
    data = await state.get_data()
    if call.data.split(":")[1] != data.get("confirm_token"):
        await call.answer("Кнопка устарела")
        return
    await call.answer()
    await ask_title(call.message, state, chat_ui)


@router.callback_query(Flow.confirm_pack, F.data.startswith("packconfirm:"))
async def publish(call, state: FSMContext, db, stickers, importer, batch_processor, chat_ui=None):
    from bot.handlers.main import operation

    data = await state.get_data()
    if call.data.split(":")[1] != data.get("confirm_token"):
        await call.answer("Кнопка устарела")
        return
    await call.answer()
    if "import_source" in data:
        jid = await importer.enqueue(
            call.from_user.id,
            data["import_source"],
            call.message.chat.id,
            call.message.message_id,
            permission=True,
            split=data["split"],
            title=data["pack_title"],
        )
        if chat_ui:
            await chat_ui.forget(call.message.chat.id, call.message.message_id)
        import json

        job = (await db.rows("SELECT * FROM import_jobs WHERE id=?", (jid,)))[0]
        await batch_processor.progress(job, json.loads(job["payload"]), final=job["status"] == "done")
    else:
        records = [await db.emoji(call.from_user.id, eid) for eid in data["ids"]]
        async with operation(call.message, "Публикация набора") as status:
            name = await stickers.create(call.from_user.id, data["pack_title"], records)
            await status.edit_text(ui.published(name), parse_mode="HTML", reply_markup=home())
            if chat_ui:
                await chat_ui.replace(call.from_user.id, call.message.chat.id, status.message_id)
                await chat_ui.forget(call.message.chat.id, status.message_id)
    await state.clear()
