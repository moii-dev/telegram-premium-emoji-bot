"""Pack-first interface; media still runs through the existing durable queue/converters."""

import json
import re
from pathlib import Path

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import InlineKeyboardButton

from bot import templates as ui
from bot.emoji import icon as emoji_icon
from bot.keyboards import keyboard
from bot.states import Flow
from services.image_processor import Options
from services.pack_naming import base_title, pack_title
from services.pack_workspace import custom_ids, input_keys
from services.task_files import task_directory
from utils.files import LimitedBuffer

router = Router()


def sources(sid, pid=None):
    return keyboard(
        [
            [("Фото", f"source:{sid}:photo", "primary", "photo")],
            [("Мозаика из фото", f"mosaicstart:{sid}", "primary", "photo")],
            [("GIF / Видео", f"source:{sid}:video", None, "video")],
            [("Стикеры", f"source:{sid}:sticker", None, "sticker")],
            [("Стикерпак", f"source:{sid}:pack", None, "sticker_pack")],
            [("Назад", f"pack:{pid}:0" if pid else "home", None, "back")],
        ]
    )


async def show_sources(message, state, workspace, uid, sid, chat_ui=None):
    session = await workspace.session(uid, sid)
    await state.set_state(Flow.add)
    await state.update_data(session_id=sid)
    await message.edit_text(
        ui.notice("Добавить эмодзи", "Что хотите добавить?", "create"),
        reply_markup=sources(sid, session["pack_id"]),
    )
    if chat_ui:
        await chat_ui.replace(uid, message.chat.id, message.message_id)


@router.callback_query(F.data == "newpack")
async def new_pack(call, state, chat_ui=None):
    await call.answer()
    await state.clear()
    await state.set_state(Flow.new_title)
    await call.message.edit_text(
        ui.notice("Новый набор", "Как назовём ваш набор?\n\nНапример:\nМои реакции\nКотики\nМемы", "create"),
        reply_markup=keyboard([[("Отмена", "home", "danger")]]),
    )
    if chat_ui:
        await chat_ui.replace(call.from_user.id, call.message.chat.id, call.message.message_id)


@router.message(Flow.new_title, F.text & ~F.text.startswith("/"))
async def title(message, state, workspace, stickers, chat_ui=None):
    value = base_title(message.text, stickers.username)
    pack_title(value, stickers.username)  # Validate before accepting any uploads.
    status = await message.answer(ui.notice("Первый эмодзи", "Название сохранено. Добавьте первый эмодзи."))
    sid = await workspace.begin(message.from_user.id, message.chat.id, status.message_id, value)
    await state.clear()
    await show_sources(status, state, workspace, message.from_user.id, sid, chat_ui)


@router.message(Flow.new_title, ~F.text.startswith("/"))
async def title_required(message, chat_ui=None):
    if chat_ui:
        await chat_ui.warning(
            message,
            ui.notice(
                "Название набора", "Сначала введите название. После этого можно отправить первый эмодзи."
            ),
            reply_markup=keyboard([[("Отмена", "home", "danger")]]),
        )
        return
    await message.answer(
        ui.notice("Название набора", "Сначала введите название. После этого можно отправить первый эмодзи."),
        reply_markup=keyboard([[("Отмена", "home", "danger")]]),
    )


@router.callback_query(F.data.startswith("beginadd:"))
async def begin_add(call, state, workspace, stickers, chat_ui=None):
    pid = int(call.data.split(":")[1])
    _, live = await stickers.get(call.from_user.id, pid)
    await call.answer()
    sid = await workspace.begin(
        call.from_user.id, call.message.chat.id, call.message.message_id, live.title, pid
    )
    await state.clear()
    await show_sources(call.message, state, workspace, call.from_user.id, sid, chat_ui)


@router.callback_query(F.data.startswith("sources:"))
async def source_menu(call, state, workspace, chat_ui=None):
    await call.answer()
    await show_sources(
        call.message, state, workspace, call.from_user.id, int(call.data.split(":")[1]), chat_ui
    )


@router.callback_query(F.data.startswith("source:"))
async def source(call, state, workspace, chat_ui=None):
    _, sid, kind = call.data.split(":")
    session = await workspace.session(call.from_user.id, int(sid))
    if session["cancelled"]:
        raise ValueError("Добавление отменено. Откройте набор заново.")
    await call.answer()
    await state.set_state(Flow.add)
    await state.update_data(session_id=int(sid), source_kind=kind)
    titles = {
        "photo": "Добавление фото",
        "video": "Анимированные эмодзи",
        "sticker": "Добавление стикеров",
        "pack": "Импорт стикерпака",
    }
    instructions = {
        "photo": "Отправьте одну или несколько фотографий.\nМожно отправить сразу альбом или изображения файлом.\n\nПропорции и исходный фон сохраняются.",
        "video": "Отправьте GIF или видео.\nБот автоматически подготовит анимированные Premium Emoji.\nМожно отправлять несколько файлов подряд.",
        "sticker": "Отправьте один или несколько стикеров из Telegram.\nМожно отправлять их подряд.\n\nГотовые Premium Emoji тоже можно отправить сообщением — импортируем доступные исходники.",
        "pack": "Отправьте ссылку на набор стикеров Telegram.\nМы преобразуем его содержимое в Premium Emoji.",
    }
    rows = [[("Назад", f"sources:{sid}", None, "back")], [("Отменить", f"stopadd:{sid}", "danger")]]
    if kind == "photo":
        rows.insert(
            0,
            [
                (
                    "Фон: " + ("удалить" if (await state.get_data()).get("remove_bg") else "сохранить"),
                    f"togglebg:{sid}",
                )
            ],
        )
    await call.message.edit_text(
        ui.notice(titles[kind], instructions[kind], "create"), reply_markup=keyboard(rows)
    )
    if chat_ui:
        await chat_ui.replace(call.from_user.id, call.message.chat.id, call.message.message_id)
    await workspace.db.execute(
        "UPDATE pack_sessions SET message_id=? WHERE id=?", (call.message.message_id, int(sid))
    )


@router.callback_query(F.data.startswith("togglebg:"))
async def toggle_background(call, state, workspace, chat_ui=None):
    sid = int(call.data.split(":")[1])
    await workspace.session(call.from_user.id, sid)
    data = await state.get_data()
    if data.get("session_id") != sid:
        raise ValueError("Кнопка устарела. Выберите источник заново.")
    await state.update_data(remove_bg=not data.get("remove_bg", False))
    # Reuse the source screen, without another message.
    await source(call.model_copy(update={"data": f"source:{sid}:photo"}), state, workspace, chat_ui)


@router.callback_query(F.data.startswith("stopadd:"))
async def stop_add(call, state, workspace, task_queue):
    sid = int(call.data.split(":")[1])
    await workspace.session(call.from_user.id, sid)
    await workspace.db.execute("UPDATE pack_sessions SET cancelled=1 WHERE id=?", (sid,))
    tasks = await workspace.db.rows("SELECT DISTINCT task_id FROM pack_inputs WHERE session_id=?", (sid,))
    for task in tasks:
        if task["task_id"]:
            await task_queue.cancel(call.from_user.id, task["task_id"])
    await state.clear()
    await call.answer("Добавление отменено; уже добавленные эмодзи сохранены")
    await workspace.progress(call.from_user.id, sid)


@router.message(Flow.add, F.text.regexp(r"^(?:https?://)?(?:t\.me|telegram\.me)/addstickers/"))
async def import_link(message, state, workspace, importer, chat_ui=None):
    data = await state.get_data()
    session = await workspace.session(message.from_user.id, data["session_id"])
    pack = await importer.inspect(message.text)
    if len(pack.stickers) > 200:
        raise ValueError("В наборе максимум 200 эмодзи. Выберите стикеры отдельно.")
    cid = await workspace.db.execute(
        "INSERT INTO import_confirmations(user_id,source,split) VALUES (?,?,0)",
        (message.from_user.id, pack.name),
    )
    sent = await message.answer(
        ui.notice(
            "Импорт стикерпака",
            f"{pack.title}\nСтикеров: {len(pack.stickers)}\n\nПодтвердите разрешение на преобразование и повторную публикацию.",
        ),
        reply_markup=keyboard(
            [
                [("Импортировать", f"importinto:{session['id']}:{cid}", "success")],
                [("Отмена", f"sources:{session['id']}")],
            ]
        ),
    )
    if chat_ui:
        await chat_ui.replace(message.from_user.id, message.chat.id, sent.message_id)
    pending = await workspace.db.rows(
        "SELECT 1 FROM pack_inputs WHERE session_id=? AND status='pending'", (session["id"],)
    )
    if not pending:
        await workspace.db.execute(
            "UPDATE pack_sessions SET message_id=? WHERE id=?", (sent.message_id, session["id"])
        )


@router.callback_query(F.data.startswith("importinto:"))
async def import_confirm(call, workspace, importer, batch_processor, chat_ui=None):
    _, sid, cid = call.data.split(":")
    confirmations = await workspace.db.rows(
        "SELECT source FROM import_confirmations WHERE id=? AND user_id=?", (int(cid), call.from_user.id)
    )
    if not confirmations:
        raise ValueError("Подтверждение недоступно.")
    name = confirmations[0]["source"]
    session = await workspace.session(call.from_user.id, int(sid))
    if session["cancelled"]:
        raise ValueError("Импорт отменён. Выберите набор заново.")
    await call.answer()
    jid = await importer.enqueue(
        call.from_user.id,
        name,
        call.message.chat.id,
        call.message.message_id,
        permission=True,
        title=session["title"],
        target_session=int(sid),
    )
    if chat_ui:
        await chat_ui.forget(call.message.chat.id, call.message.message_id)
    job = (await workspace.db.rows("SELECT * FROM import_jobs WHERE id=?", (jid,)))[0]
    await batch_processor.progress(job, json.loads(job["payload"]), final=job["status"] == "done")


@router.message(
    Flow.add,
    F.photo
    | F.document
    | F.video
    | F.animation
    | F.sticker
    | F.entities.func(lambda entities: any(e.type == "custom_emoji" for e in entities)),
)
async def upload(
    message, state, workspace, emojis, settings, bot, video_emoji, batch_processor, album_messages=None
):
    from bot.handlers.extensions import save_video
    from services.task_context import current_task

    data = await state.get_data()
    sid, uid = data["session_id"], message.from_user.id
    messages = album_messages or [message]
    context = current_task.get()
    if context:
        context["owns_status"] = True
    await workspace.admit(uid, sid, messages, context["row"]["id"] if context else None)
    for msg in messages:
        ids = custom_ids(msg)
        try:
            files = (
                await bot.get_custom_emoji_stickers(custom_emoji_ids=ids)
                if ids
                else [
                    msg.sticker
                    or (msg.photo[-1] if msg.photo else msg.animation or msg.video or msg.document)
                ]
            )
        except TelegramBadRequest as exc:
            files = []
            for key in input_keys(msg):
                await workspace.db.execute(
                    "UPDATE pack_inputs SET status='error',error=? WHERE session_id=? AND input_key=?",
                    (f"Исходник Premium Emoji недоступен: {exc.message}", sid, key),
                )
        by_id = {s.custom_emoji_id: s for s in files} if ids else {}
        for index, key in enumerate(input_keys(msg)):
            if context:
                context["item_key"] = key
            row = (
                await workspace.db.rows(
                    "SELECT * FROM pack_inputs WHERE session_id=? AND input_key=?", (sid, key)
                )
            )[0]
            if row["status"] in {"done", "existing"}:
                continue
            if (await workspace.session(uid, sid))["cancelled"]:
                return
            try:
                file = by_id.get(ids[index]) if ids else files[0]
                if file is None:
                    raise ValueError("Telegram не предоставил исходный файл Premium Emoji.")
                if file.file_size is not None and file.file_size > settings.max_file_mb * 1024**2:
                    raise ValueError(f"Максимальный размер файла — {settings.max_file_mb} МиБ.")
                eid = row["emoji_id"]
                if not eid:
                    with LimitedBuffer(settings.max_file_mb * 1024**2) as buffer:
                        await bot.download(file, destination=buffer, timeout=settings.media_timeout)
                        raw = buffer.getvalue()
                    if msg.sticker or ids:
                        kind = "animated" if file.is_animated else "video" if file.is_video else "static"
                        with task_directory(settings) as directory:
                            source = (
                                Path(directory)
                                / {"static": "input.webp", "animated": "input.tgs", "video": "input.webm"}[
                                    kind
                                ]
                            )
                            source.write_bytes(raw)
                            result = await batch_processor.converter.convert(source, directory, kind)
                            import hashlib

                            from services.emoji_service import atomic_write

                            suffix = Path(result).suffix
                            raw_result = Path(result).read_bytes()
                            target = emojis.root / (hashlib.sha256(raw_result).hexdigest() + suffix)
                            atomic_write(target, raw_result)
                            eid = await emojis.save_result(uid, "telegram:" + file.file_id, target, {})
                    else:
                        suffix = Path(getattr(file, "file_name", "") or "").suffix.lower()
                        mime = getattr(file, "mime_type", "") or ""
                        animated = bool(
                            msg.video
                            or msg.animation
                            or suffix in {".gif", ".mp4", ".mov", ".webm"}
                            or mime.startswith("video/")
                            or mime == "image/gif"
                        )
                        if animated:
                            eid = await save_video(
                                uid, raw, suffix or ".mp4", emojis, video_emoji, source_file_id=file.file_id
                            )
                        else:
                            if (
                                not msg.photo
                                and mime not in {"image/png", "image/jpeg", "image/webp"}
                                and suffix not in {".png", ".jpg", ".jpeg", ".webp"}
                            ):
                                raise ValueError("Отправьте фото, PNG, JPEG, WEBP, GIF, MP4 или WEBM.")
                            eid = await emojis.create(
                                uid,
                                raw,
                                Options(remove_bg=data.get("remove_bg", False)),
                                msg.media_group_id,
                                source_file_id=file.file_id,
                            )
                    await workspace.db.execute(
                        "UPDATE pack_inputs SET emoji_id=? WHERE session_id=? AND input_key=?",
                        (eid, sid, key),
                    )
                await workspace.publish(uid, sid, key, eid)
            except Exception as exc:  # noqa: BLE001 - report each input independently
                reason = (
                    exc.message if isinstance(exc, TelegramBadRequest) else str(exc) or type(exc).__name__
                )
                await workspace.db.execute(
                    "UPDATE pack_inputs SET status='error',error=? WHERE session_id=? AND input_key=?",
                    (re.sub(r"https?://\S+|\d{6,}:[A-Za-z0-9_-]{20,}", "[скрыто]", reason)[:250], sid, key),
                )
            await workspace.progress(uid, sid)


async def pack_screen(uid, pid, stickers):
    pack, live = await stickers.get(uid, pid)
    return (
        ui.pack(live.title, len(live.stickers), pack["name"]),
        keyboard(
            [
                [("Добавить", f"beginadd:{pid}", "success")],
                [("Удалить", f"selectdelete:{pid}", "primary")],
                [("Очистить набор", f"clearpack:{pid}", "danger")],
                [
                    InlineKeyboardButton(
                        text="Открыть в Telegram",
                        url=f"https://t.me/addemoji/{pack['name']}",
                        icon_custom_emoji_id=emoji_icon("packs"),
                    )
                ],
                [("Переименовать", f"rename:{pid}")],
                [("Назад", "packs", None, "back")],
            ]
        ),
    )


@router.callback_query(F.data.startswith("pack:"))
async def pack_view(call, state, stickers, chat_ui=None):
    pid = int(call.data.split(":")[1])
    text, markup = await pack_screen(call.from_user.id, pid, stickers)
    await call.answer()
    await state.clear()
    await call.message.edit_text(text, reply_markup=markup)
    if chat_ui:
        await chat_ui.replace(call.from_user.id, call.message.chat.id, call.message.message_id)


def deletion_buttons(oid, pid, count=0):
    return keyboard(
        [
            [("Удалить " + (str(count) if count else "выбранные"), f"bulkdelete:{oid}", "danger")],
            [("Сбросить выбор", f"resetdelete:{oid}")],
            [("Отмена", f"canceldelete:{oid}:{pid}")],
        ]
    )


@router.callback_query(F.data.startswith("selectdelete:") | F.data.startswith("clearpack:"))
async def begin_delete(call, state, workspace, stickers):
    action, pid = call.data.split(":")
    pid = int(pid)
    _, live = await stickers.get(call.from_user.id, pid)
    clear = action == "clearpack"
    selected = [s.custom_emoji_id for s in live.stickers] if clear else []
    oid = await workspace.db.execute(
        "INSERT INTO pack_deletions(user_id,bot_id,pack_id,selected) VALUES (?,?,?,?)",
        (call.from_user.id, workspace.bot.id, pid, json.dumps(selected)),
    )
    await state.clear()
    await state.set_state(Flow.delete)
    await state.update_data(delete_id=oid, delete_message=call.message.message_id)
    await call.answer()
    await call.message.edit_text(
        ui.notice(
            "Очистка набора" if clear else "Удаление эмодзи",
            f"Будут удалены {len(selected)} эмодзи.\n\nПоследний эмодзи сохраним, чтобы набор не исчез без вашего согласия."
            if clear
            else "Отправьте Premium Emoji, которые хотите удалить.\nМожно отправить несколько сразу или несколькими сообщениями.",
        ),
        reply_markup=keyboard(
            [
                [("Очистить всё", f"bulkdelete:{oid}", "danger")],
                [("Отмена", f"canceldelete:{oid}:{pid}")],
            ]
        )
        if clear
        else deletion_buttons(oid, pid),
    )


async def deletion(workspace, uid, oid):
    rows = await workspace.db.rows(
        "SELECT * FROM pack_deletions WHERE id=? AND user_id=? AND bot_id=?", (oid, uid, workspace.bot.id)
    )
    if not rows:
        raise ValueError("Выбор недоступен.")
    return rows[0]


@router.message(Flow.delete, ~F.text.startswith("/"))
async def select_delete(message, state, workspace, stickers, chat_ui=None):
    data = await state.get_data()
    operation = await deletion(workspace, message.from_user.id, data["delete_id"])
    if operation["status"] != "selecting":
        raise ValueError("Выбор закрыт. Откройте удаление заново.")
    ids = list(dict.fromkeys(json.loads(operation["selected"]) + custom_ids(message)))
    if len(ids) > 400:
        raise ValueError("Выберите до 400 уникальных эмодзи за одну операцию.")
    if not ids:
        text = "Отправьте именно Premium Emoji: обычные символы не содержат custom_emoji_id."
        if chat_ui:
            await chat_ui.warning(message, text)
        else:
            await message.answer(text)
        return
    _, live = await stickers.get(message.from_user.id, operation["pack_id"])
    found = len(set(ids) & {s.custom_emoji_id for s in live.stickers})
    await workspace.db.execute(
        "UPDATE pack_deletions SET selected=? WHERE id=?", (json.dumps(ids), operation["id"])
    )
    await workspace.bot.edit_message_text(
        chat_id=message.chat.id,
        message_id=data["delete_message"],
        text=ui.notice(
            "Удаление эмодзи",
            f"Выбрано: {len(ids)}\nНайдено в наборе: {found}\nНе найдено: {len(ids) - found}",
        ),
        reply_markup=deletion_buttons(operation["id"], operation["pack_id"], found),
    )
    if chat_ui:
        await chat_ui.clear_warning(message.from_user.id, message.chat.id)


@router.callback_query(F.data.startswith("resetdelete:"))
async def reset_delete(call, workspace):
    oid = int(call.data.split(":")[1])
    operation = await deletion(workspace, call.from_user.id, oid)
    if operation["status"] != "selecting":
        raise ValueError("Выбор уже закрыт.")
    await workspace.db.execute("UPDATE pack_deletions SET selected='[]' WHERE id=?", (oid,))
    await call.answer("Выбор сброшен")
    await call.message.edit_text(
        ui.notice("Удаление эмодзи", "Выбрано: 0\nОтправьте Premium Emoji."),
        reply_markup=deletion_buttons(oid, operation["pack_id"]),
    )


@router.callback_query(F.data.startswith("canceldelete:"))
async def cancel_delete(call, state, workspace, stickers, task_queue=None):
    _, oid, _pid = call.data.split(":")
    operation = await deletion(workspace, call.from_user.id, int(oid))
    await workspace.db.execute(
        "UPDATE pack_deletions SET status='cancelled' WHERE id=? AND status IN ('selecting','queued','running')",
        (int(oid),),
    )
    if task_queue:
        tasks = await workspace.db.rows(
            "SELECT id FROM processing_tasks WHERE user_id=? AND bot_id=? AND status IN ('PENDING','PROCESSING') "
            "AND json_extract(payload,'$.update.callback_query.data')=?",
            (call.from_user.id, workspace.bot.id, f"bulkdelete:{oid}"),
        )
        for task in tasks:
            await task_queue.cancel(call.from_user.id, task["id"])
    await pack_view(call.model_copy(update={"data": f"pack:{operation['pack_id']}:0"}), state, stickers)


@router.callback_query(F.data.startswith("bulkdelete:"))
async def bulk_delete(call, workspace, chat_ui=None):
    await call.answer()
    pid, results = await workspace.delete_many(call.from_user.id, int(call.data.split(":")[1]))
    removed = sum(v == "Удалён" for v in results.values())
    failures = [v for v in results.values() if v not in {"Удалён", "Уже отсутствует"}]
    detail = f"Удалено: {removed}\nУже отсутствуют: {sum(v == 'Уже отсутствует' for v in results.values())}\nНе удалено: {len(failures)}"
    if failures:
        detail += "\n\n" + "\n".join(dict.fromkeys(failures))
    rows = [[("К набору", f"pack:{pid}:0")]]
    if any("Последний" in f for f in failures):
        rows.insert(0, [("Удалить сам набор…", f"destroyask:{pid}", "danger")])
    await call.message.edit_text(ui.notice("Результат удаления", detail[:3500]), reply_markup=keyboard(rows))
    from services.task_context import current_task

    if current_task.get():
        current_task.get()["result_delivered"] = call.message.message_id
    if chat_ui:
        await chat_ui.forget(call.message.chat.id, call.message.message_id)
        await chat_ui.clear_warning(call.from_user.id, call.message.chat.id)


@router.callback_query(F.data.startswith("destroyask:"))
async def destroy_ask(call, workspace, stickers):
    pid = int(call.data.split(":")[1])
    await stickers.get(call.from_user.id, pid)
    await call.answer()
    await call.message.edit_text(
        ui.notice(
            "Удалить сам набор?",
            "Набор исчезнет из Telegram. Это действие нельзя отменить. История эмодзи в боте сохранится.",
        ),
        reply_markup=keyboard(
            [[("Да, удалить набор", f"destroypack:{pid}", "danger")], [("Отмена", f"pack:{pid}:0")]]
        ),
    )


@router.callback_query(F.data.startswith("destroypack:"))
async def destroy(call, state, workspace, stickers):
    pid = int(call.data.split(":")[1])
    async with workspace.locks[call.from_user.id]:
        pack, _ = await stickers.get(call.from_user.id, pid)
        if not await workspace.bot.delete_sticker_set(name=pack["name"]):
            raise ValueError("Telegram не подтвердил удаление набора.")
        await workspace.db.execute("DELETE FROM packs WHERE id=?", (pid,))
        await workspace.db.execute("DELETE FROM publications WHERE pack_id=?", (pid,))
    await state.clear()
    await call.answer("Набор удалён")
    await call.message.edit_text(
        ui.notice("Набор удалён", "История эмодзи сохранена."),
        reply_markup=keyboard([[("Мои наборы", "packs")]]),
    )


@router.message(F.sticker)
@router.message(F.entities.func(lambda entities: any(e.type == "custom_emoji" for e in entities)))
async def unselected_sticker(message):
    await message.answer(
        ui.notice(
            "Выберите набор", "Откройте набор и нажмите «Добавить → Стикеры», затем отправьте стикеры."
        ),
        reply_markup=keyboard([[("Мои наборы", "packs")], [("Создать набор", "newpack", "success")]]),
    )
