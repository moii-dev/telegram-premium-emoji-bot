import json
import logging
from contextlib import asynccontextmanager
from dataclasses import replace

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramNetworkError, TelegramRetryAfter
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.types import BufferedInputFile, CallbackQuery, ErrorEvent, FSInputFile, Message

from bot import templates as ui
from bot.keyboards import background, cancel, configure, editor, home, keyboard, preview
from bot.states import Flow
from services.image_processor import PRESETS, Options
from utils.files import LimitedBuffer

router = Router()
logger = logging.getLogger(__name__)


@asynccontextmanager
async def operation(message, title):
    from services.task_context import current_task

    context = current_task.get()
    status = None
    if context:
        row = await context["manager"].get(context["row"]["id"])
        if row["message_id"]:
            status = Message(message_id=row["message_id"], date=message.date, chat=message.chat).as_(
                message.bot
            )
            context["owns_status"] = True
    status = status or await message.answer(
        ui.notice(title, "Это может занять некоторое время…", "processing"), parse_mode="HTML"
    )
    try:
        yield status
    except Exception:
        try:
            await status.edit_text(
                ui.notice("Действие не завершено", "Подробности — в следующем сообщении.", "error"),
                parse_mode="HTML",
            )
        except TelegramAPIError:
            logger.warning("Could not update operation status")
        raise


async def show(message, uid, eid, db, editing=False, emojis=None, configuring=False):
    record = await db.emoji(uid, eid)
    from pathlib import Path

    if json.loads(record["options"]).get("pending_video"):
        await message.answer(
            ui.notice("Выберите короткий фрагмент", "Оригинал будет загружен из Telegram при обработке."),
            reply_markup=keyboard([[("Выбрать фрагмент", f"clip:{eid}", "primary")]]),
        )
        return
    if Path(record["result"]).suffix in {".webm", ".mp4", ".mov", ".gif"}:
        from bot.handlers.extensions import result_buttons

        await message.answer_document(
            FSInputFile(record["result"]),
            caption=ui.notice("Анимированный эмодзи", "Добавьте в набор или выберите фрагмент."),
            reply_markup=(
                keyboard([[("Выбрать фрагмент", f"clip:{eid}", "primary")]])
                if json.loads(record["options"]).get("pending_video")
                else result_buttons(eid, True)
            ),
        )
        return
    opts = Options(**json.loads(record["options"]))
    rectangular, suggestion = await emojis.analyze(record) if emojis else (False, "")
    detail = ""
    if opts.mode == "auto":
        detail += "\n" + suggestion
    if rectangular:
        detail += "\nФото неквадратное: выберите поля (всё фото) или центральную обрезку до квадрата."
    markup = (
        editor(eid, opts)
        if editing
        else configure(eid)
        if configuring
        else preview(eid, bool(record["batch"]), rectangular)
    )
    await message.answer_document(
        FSInputFile(record["result"], filename="emoji.png"),
        caption=ui.image(eid, opts, detail, configuring, editing),
        parse_mode="HTML",
        reply_markup=markup,
    )


@router.message(CommandStart())
@router.message(Command("cancel"))
async def start(message: Message, state: FSMContext, chat_ui=None):
    sent = await message.answer(ui.home(), parse_mode="HTML", reply_markup=home())
    await state.clear()
    if chat_ui:
        await chat_ui.replace(message.from_user.id, message.chat.id, sent.message_id)


@router.message(Command("help"))
async def help_command(message: Message, chat_ui=None):
    sent = await message.answer(ui.help_text(), parse_mode="HTML", reply_markup=home())
    if chat_ui:
        await chat_ui.replace(message.from_user.id, message.chat.id, sent.message_id)


@router.callback_query(F.data.in_({"home", "new", "newpack", "settings", "help", "packs"}))
async def menu(call: CallbackQuery, state: FSMContext, db, bot, stickers, chat_ui=None):
    await call.answer()
    await state.clear()
    action = call.data
    if action == "home":
        await call.message.edit_text(ui.home(), parse_mode="HTML", reply_markup=home())
    elif action in {"new", "newpack"}:
        await state.set_state(Flow.photo)
        await call.message.edit_text(
            ui.notice(
                "Загрузи фотографию",
                "Отправь фото, файл PNG / WEBP / JPEG или альбом до 10 фото. Исходный фон сохраняется.",
                "photo",
            ),
            parse_mode="HTML",
            reply_markup=cancel(),
        )
    elif action == "help":
        await call.message.edit_text(ui.help_text(), parse_mode="HTML", reply_markup=home())
    elif action == "settings":
        opts = Options(**await db.options(call.from_user.id))
        await call.message.edit_text(
            ui.settings(opts),
            parse_mode="HTML",
            reply_markup=keyboard(
                [
                    [("Авто — рекомендация", "preset:auto"), ("Оставить оригинал", "preset:keep")],
                    [("Обводка", "preset:outline"), ("Мем", "preset:meme")],
                    [("Меню", "home")],
                ]
            ),
        )
    else:
        await stickers.reconcile(call.from_user.id)
        packs = await db.packs(call.from_user.id, bot.id)
        await call.message.edit_text(
            ui.notice(
                "Мои наборы",
                "Выбери набор."
                if packs
                else "У вас пока нет наборов эмодзи.\n\nСоздайте первый набор, чтобы\nдобавлять собственные Premium Emoji.",
                "packs",
            ),
            parse_mode="HTML",
            reply_markup=keyboard(
                [[(p["title"], f"pack:{p['id']}:0")] for p in packs]
                + [
                    [("Создать набор", "newpack", "success")],
                    [("Главное меню", "home")],
                ]
            ),
        )
    if chat_ui:
        await chat_ui.replace(call.from_user.id, call.message.chat.id, call.message.message_id)


@router.callback_query(F.data.startswith("preset:"))
async def preset(call: CallbackQuery, db):
    await db.set_options(call.from_user.id, PRESETS[call.data.split(":")[1]].dict())
    await call.answer("Настройки сохранены")


@router.message(F.photo | F.document)
async def upload(message: Message, state: FSMContext, db, emojis, settings, bot):
    current = await state.get_state()
    if current in {Flow.title.state, Flow.rename.state, Flow.confirm_pack.state}:
        await message.answer(
            ui.notice("Ожидается название", "Введи название или нажми /cancel.", "packs"), parse_mode="HTML"
        )
        return
    file = message.photo[-1] if message.photo else message.document
    if file.file_size is None or file.file_size > settings.max_file_mb * 1024**2:
        raise ValueError(f"Максимальный размер файла — {settings.max_file_mb} МиБ.")
    if message.document and message.document.mime_type not in {"image/png", "image/jpeg", "image/webp"}:
        raise ValueError("Отправьте статичный PNG, WEBP или JPEG.")
    async with operation(message, "Загрузка фотографии") as status:
        raw = LimitedBuffer(settings.max_file_mb * 1024**2)
        await bot.download(file, destination=raw)
        opts = Options(**await db.options(message.from_user.id))
        eid = await emojis.create(
            message.from_user.id, raw.getvalue(), opts, message.media_group_id, source_file_id=file.file_id
        )
        await status.edit_text(
            ui.notice("Фотография загружена", "Настрой изображение ниже.", "photo"), parse_mode="HTML"
        )
    await show(message, message.from_user.id, eid, db, emojis=emojis, configuring=True)


@router.callback_query(F.data.startswith("history:"))
async def history(call: CallbackQuery, db):
    await call.answer()
    offset = max(0, int(call.data.split(":")[1]))
    rows = await db.history(call.from_user.id, offset)
    buttons = [[(f"Эмодзи #{r['id']}", f"show:{r['id']}")] for r in rows]
    if offset:
        buttons.append([("Назад", f"history:{max(0, offset - 10)}", None, "back")])
    if len(rows) == 10:
        buttons.append([("Далее →", f"history:{offset + 10}")])
    await call.message.answer(
        ui.notice("История", "Выбери изображение." if rows else "Пока здесь пусто.", "photo"),
        parse_mode="HTML",
        reply_markup=keyboard(buttons + [[("Меню", "home")]]),
    )


@router.callback_query(F.data.startswith("show:"))
@router.callback_query(F.data.startswith("edit:"))
async def open_image(call: CallbackQuery, db, emojis):
    await call.answer()
    await show(
        call.message,
        call.from_user.id,
        int(call.data.split(":")[1]),
        db,
        editing=call.data.startswith("edit:"),
        emojis=emojis,
    )


@router.callback_query(F.data.startswith("configure:"))
@router.callback_query(F.data.startswith("render:"))
async def configure_image(call: CallbackQuery, db, emojis):
    await call.answer("Эмодзи готов" if call.data.startswith("render:") else None)
    await show(
        call.message,
        call.from_user.id,
        int(call.data.split(":")[1]),
        db,
        emojis=emojis,
        configuring=call.data.startswith("configure:"),
    )


@router.callback_query(F.data.startswith("background:"))
async def background_menu(call: CallbackQuery, db):
    eid = int(call.data.split(":")[1])
    await db.emoji(call.from_user.id, eid)
    await call.answer()
    await call.message.answer(
        ui.notice("Фон фотографии", "Исходный фон сохраняется, пока ты не выберешь удаление.", "photo"),
        parse_mode="HTML",
        reply_markup=background(eid),
    )


@router.callback_query(F.data.startswith("default:"))
async def save_default(call: CallbackQuery, db):
    record = await db.emoji(call.from_user.id, int(call.data.split(":")[1]))
    await db.set_options(call.from_user.id, json.loads(record["options"]))
    await call.answer("Настройки сохранены для новых фото")


@router.callback_query(F.data.startswith("apply:"))
async def apply(call: CallbackQuery, db, emojis):
    await call.answer("Обрабатываю…")
    _, eid, action = call.data.split(":")
    record = await db.emoji(call.from_user.id, int(eid))
    opts = Options(**json.loads(record["options"]))
    if action in PRESETS:
        opts = PRESETS[action]
    else:
        changes = {
            "bgkeep": {"remove_bg": False},
            "bgremove": {"remove_bg": True},
            "stroke": {"thickness": 2},
            "pad": {"layout": "pad"},
            "crop": {"layout": "crop"},
            "toggle": {"remove_bg": not opts.remove_bg},
            "smaller": {"scale": max(0.5, round(opts.scale - 0.1, 1))},
            "bigger": {"scale": min(1.5, round(opts.scale + 0.1, 1))},
            "lesspad": {"padding": max(0, opts.padding - 1)},
            "morepad": {"padding": min(20, opts.padding + 1)},
            "thicker": {"thickness": (opts.thickness + 1) % 6},
            "color": {"outline": "black" if opts.outline == "white" else "white"},
        }
        opts = replace(opts, mode="manual", **changes[action])
    async with operation(call.message, "Обработка изображения") as status:
        result = await emojis.reprocess(call.from_user.id, int(eid), opts)
        await status.edit_text(ui.notice("Изображение обновлено"), parse_mode="HTML")
    background_action = action in {"bgkeep", "bgremove"}
    await show(
        call.message,
        call.from_user.id,
        result,
        db,
        editing=not background_action,
        configuring=background_action,
        emojis=emojis,
    )


async def selected(db, uid, eid, kind):
    record = await db.emoji(uid, eid)
    if kind == "batch" and record["batch"]:
        return await db.batch(uid, record["batch"])
    return [record]


@router.callback_query(F.data.startswith("choose:"))
async def choose(call: CallbackQuery, db, bot):
    await call.answer()
    _, eid, kind = call.data.split(":")
    records = await selected(db, call.from_user.id, int(eid), kind)
    packs = await db.packs(call.from_user.id, bot.id)
    rows = [[(p["title"], f"add:{p['id']}:{eid}:{kind}")] for p in packs]
    rows.append([("Новый набор", f"create:{eid}:{kind}", "primary")])
    await call.message.answer(
        ui.notice("Выбери набор", f"Выбрано изображений: {len(records)}.", "packs"),
        parse_mode="HTML",
        reply_markup=keyboard(rows + [[("Отмена", "home", "danger")]]),
    )


@router.callback_query(F.data.startswith("create:"))
async def new_pack(call: CallbackQuery, state: FSMContext, db):
    await call.answer()
    _, eid, kind = call.data.split(":")
    records = await selected(db, call.from_user.id, int(eid), kind)
    await state.clear()
    await state.update_data(ids=[r["id"] for r in records])
    from bot.handlers.pack_creation import ask_title

    await ask_title(call.message, state)


@router.callback_query(F.data.startswith("add:"))
async def add(call: CallbackQuery, db, stickers):
    await call.answer("Добавляю…")
    _, pid, eid, kind = call.data.split(":")
    records = await selected(db, call.from_user.id, int(eid), kind)
    async with operation(call.message, "Добавление в набор") as status:
        name = await stickers.add(call.from_user.id, int(pid), records)
        await status.edit_text(ui.published(name, added=True), parse_mode="HTML", reply_markup=home())


@router.callback_query(F.data.startswith("pack:"))
async def pack_view(call: CallbackQuery, stickers):
    await call.answer()
    _, pid, page = call.data.split(":")
    pid, page = int(pid), max(0, int(page))
    pack, live = await stickers.get(call.from_user.id, pid)
    start = page * 10
    rows = [
        [(f"Посмотреть #{i + 1}", f"item:{pid}:{i}")]
        for i in range(start, min(start + 10, len(live.stickers)))
    ]
    if page:
        rows.append([("Назад", f"pack:{pid}:{page - 1}", None, "back")])
    if start + 10 < len(live.stickers):
        rows.append([("Далее →", f"pack:{pid}:{page + 1}")])
    rows.extend(
        [
            [("Переименовать", f"rename:{pid}")],
            [("Мои наборы", "packs")],
        ]
    )
    await call.message.answer(
        ui.pack(live.title, len(live.stickers), pack["name"]),
        parse_mode="HTML",
        reply_markup=keyboard(rows),
    )


@router.callback_query(F.data.startswith("item:"))
async def item(call: CallbackQuery, stickers):
    await call.answer()
    _, pid, index = call.data.split(":")
    _, live = await stickers.get(call.from_user.id, int(pid))
    index = int(index)
    if not 0 <= index < len(live.stickers):
        raise ValueError("Список изменился. Откройте набор заново.")
    sticker = live.stickers[index]
    # Telegram file_id cannot be resent as another media type. Reupload the bytes as a document.
    data = LimitedBuffer(512 * 1024)
    await stickers.bot.download(sticker.file_id, destination=data)
    await call.message.answer_document(
        BufferedInputFile(
            data.getvalue(),
            filename="emoji.tgs"
            if sticker.is_animated
            else "emoji.webm"
            if sticker.is_video
            else "emoji.webp",
        ),
        caption=ui.notice(
            "Удалить эмодзи?", "Он будет удалён из набора. Сохранённый PNG останется в истории.", "error"
        ),
        parse_mode="HTML",
        reply_markup=keyboard(
            [
                [("Удалить эмодзи", f"delete:{pid}:{index}:{sticker.file_unique_id}", "danger")],
                [("Назад", f"pack:{pid}:0", None, "back")],
            ]
        ),
    )


@router.callback_query(F.data.startswith("delete:"))
async def delete(call: CallbackQuery, stickers):
    await call.answer()
    _, pid, index, unique = call.data.split(":")
    async with operation(call.message, "Удаление эмодзи") as status:
        await stickers.delete(call.from_user.id, int(pid), int(index), unique)
        await status.edit_text(
            ui.notice("Эмодзи удалён"),
            parse_mode="HTML",
            reply_markup=keyboard([[("Открыть набор", f"pack:{pid}:0")]]),
        )


@router.callback_query(F.data.startswith("rename:"))
async def rename(call: CallbackQuery, state: FSMContext, db, bot, chat_ui=None):
    await db.pack(call.from_user.id, int(call.data.split(":")[1]), bot.id)
    await call.answer()
    await state.clear()
    await state.set_state(Flow.rename)
    await state.update_data(pid=int(call.data.split(":")[1]))
    await call.message.edit_text(
        ui.notice(
            "Название набора",
            "Введи новое название. Username бота будет добавлен автоматически; максимум 64 символа вместе с ним.",
            "packs",
        ),
        parse_mode="HTML",
        reply_markup=cancel(),
    )
    if chat_ui:
        await chat_ui.replace(call.from_user.id, call.message.chat.id, call.message.message_id)


@router.message(Flow.rename, F.text)
async def rename_title(message: Message, state: FSMContext, stickers, chat_ui=None):
    from bot.handlers.workspace import pack_screen

    data = await state.get_data()
    await stickers.rename(message.from_user.id, data["pid"], message.text.strip())
    text, markup = await pack_screen(message.from_user.id, data["pid"], stickers)
    sent = await message.answer(text, parse_mode="HTML", reply_markup=markup)
    await state.clear()
    if chat_ui:
        await chat_ui.replace(message.from_user.id, message.chat.id, sent.message_id)


@router.message()
async def fallback(message: Message, chat_ui=None):
    sent = await message.answer(ui.home(), parse_mode="HTML", reply_markup=home())
    if chat_ui:
        await chat_ui.replace(message.from_user.id, message.chat.id, sent.message_id)


@router.callback_query()
async def old_button(call: CallbackQuery):
    await call.answer("Кнопка устарела. Откройте /start", show_alert=True)


@router.error()
async def on_error(event: ErrorEvent, state=None, chat_ui=None):
    exc = event.exception
    from services.task_context import current_task

    if current_task.get():
        current_task.get()["failed"] = exc
        return True
    if isinstance(exc, ValueError):
        text = str(exc)
    elif isinstance(exc, FileNotFoundError):
        text = "Изображение больше не хранится. Отправьте фото снова."
    elif isinstance(exc, TelegramRetryAfter):
        text = f"Telegram ограничил запросы. Повторите через {exc.retry_after} с."
    elif isinstance(exc, TelegramNetworkError):
        text = (
            "Нет связи с Telegram. Если выполнялось создание или изменение набора, "
            "проверьте «Мои наборы» перед повтором: ответ мог потеряться."
        )
    elif isinstance(exc, TelegramBadRequest):
        text = "Telegram отклонил запрос. Проверьте доступность набора и откройте его заново."
    elif isinstance(exc, TelegramAPIError):
        text = "Telegram не подтвердил операцию. Попробуйте позже и проверьте набор перед повтором."
    else:
        text = "Не удалось обработать запрос. Попробуйте другое фото или режим без удаления фона."
    # Exception strings from HTTP clients can contain the token. Log class, not raw URLs.
    logger.error("Request failed: %s", type(exc).__name__)
    if event.update.callback_query:
        try:
            await event.update.callback_query.answer("Не удалось выполнить действие")
        except TelegramAPIError:
            pass  # The callback may already have been acknowledged or expired.
    message = event.update.message or (
        event.update.callback_query.message if event.update.callback_query else None
    )
    if message:
        try:
            if (
                chat_ui
                and state
                and event.update.message
                and isinstance(exc, ValueError)
                and await state.get_state()
                in {
                    Flow.new_title.state,
                    Flow.title.state,
                    Flow.rename.state,
                    Flow.clip.state,
                    Flow.delete.state,
                }
            ):
                await chat_ui.warning(message, ui.notice("Не удалось выполнить действие", text, "error"))
                return True
            await message.answer(
                ui.notice("Не удалось выполнить действие", text, "error"),
                parse_mode="HTML",
                reply_markup=home(),
            )
        except TelegramAPIError:
            logger.warning("Could not deliver error notification")
    return True
