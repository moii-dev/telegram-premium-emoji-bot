import json
import logging
from dataclasses import replace

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramNetworkError, TelegramRetryAfter
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.types import BufferedInputFile, CallbackQuery, ErrorEvent, FSInputFile, Message

from bot.keyboards import cancel, editor, home, keyboard, preview
from bot.states import Flow
from services.image_processor import PRESETS, Options
from utils.files import LimitedBuffer

router = Router()
logger = logging.getLogger(__name__)

HELP = (
    "Отправьте фото или статичный PNG/WEBP/JPEG как файл (так сохраняется прозрачность). "
    "По умолчанию сохраняются фон, цвета и композиция. Удаление фона запускается только по вашему выбору. "
    "Автоматический режим лишь рекомендует вариант. Для неквадратных фото доступны поля и обрезка. "
    "Можно отправить альбом до 10 фотографий: у каждого результата есть кнопка добавления всего альбома.\n\n"
    "Выберите обработку, затем добавьте результат в существующий или новый набор. "
    "Создание пустого набора невозможно: сначала нужен хотя бы один эмодзи. "
    "Бот управляет только наборами, которые он создал для вас.\n\n"
    "Для добавления и использования наборов нужен Telegram Premium. Бот не может выдать Premium "
    "или установить набор за вас: откройте ссылку и добавьте его в Telegram. "
    "Просмотр PNG работает без Premium.\n\n"
    "Масштаб больше 1× может обрезать края — это удобно для крупного плана. "
    "Увеличение не восстанавливает потерянные детали. Качество удаления фона зависит от фото.\n\n"
    "/start — меню · /cancel — отмена · /help — помощь"
)


async def show(message, uid, eid, db, editing=False, emojis=None):
    record = await db.emoji(uid, eid)
    opts = Options(**json.loads(record["options"]))
    rectangular, suggestion = await emojis.analyze(record) if emojis else (False, "")
    detail = ""
    if opts.mode == "auto":
        detail += "\n" + suggestion
    if rectangular:
        detail += "\nФото неквадратное: выберите поля (всё фото) или центральную обрезку до квадрата."
    mode = {"keep": "Оставить оригинал", "remove": "Удалить фон", "auto": "Авто — рекомендация"}.get(
        opts.mode, opts.mode
    )
    markup = editor(eid, opts) if editing else preview(eid, bool(record["batch"]), rectangular)
    await message.answer_document(
        FSInputFile(record["result"], filename="emoji.png"),
        caption=f"Эмодзи #{eid} · 100×100 · PNG с альфа-каналом\n"
        f"Режим: {mode}. Фон: {'удаление включено' if opts.remove_bg else 'сохранён'}. "
        f"Готов для добавления в набор.{detail}",
        reply_markup=markup,
    )


@router.message(CommandStart())
@router.message(Command("cancel"))
async def start(message: Message, state: FSMContext):
    await state.clear()
    await message.answer(
        "✨ Фото → ваш кастомный эмодзи\nОтправьте фотографию или выберите действие.", reply_markup=home()
    )


@router.message(Command("help"))
async def help_command(message: Message):
    await message.answer(HELP, reply_markup=home())


@router.callback_query(F.data.in_({"home", "new", "newpack", "settings", "help", "packs"}))
async def menu(call: CallbackQuery, state: FSMContext, db, bot, stickers):
    await call.answer()
    await state.clear()
    action = call.data
    if action == "home":
        await call.message.answer("Главное меню", reply_markup=home())
    elif action in {"new", "newpack"}:
        await state.set_state(Flow.photo)
        await call.message.answer(
            "Отправьте фото или альбом. После обработки выберите «Добавить в набор». "
            "Новый набор создаётся с первым эмодзи.",
            reply_markup=cancel(),
        )
    elif action == "help":
        await call.message.answer(HELP, reply_markup=home())
    elif action == "settings":
        opts = Options(**await db.options(call.from_user.id))
        await call.message.answer(
            f"Настройки новых фотографий: {opts.mode}, масштаб {opts.scale}×, "
            f"отступ {opts.padding}px, обводка {opts.thickness}px.\n"
            "Точные настройки доступны под готовым изображением.",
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
        await call.message.answer(
            "Ваши наборы:" if packs else "Наборов пока нет. Отправьте фото.",
            reply_markup=keyboard(
                [[(p["title"], f"pack:{p['id']}:0")] for p in packs] + [[("Меню", "home")]]
            ),
        )


@router.callback_query(F.data.startswith("preset:"))
async def preset(call: CallbackQuery, db):
    await db.set_options(call.from_user.id, PRESETS[call.data.split(":")[1]].dict())
    await call.answer("Настройки сохранены")


@router.message(F.photo | F.document)
async def upload(message: Message, state: FSMContext, db, emojis, settings, bot):
    current = await state.get_state()
    if current in {Flow.title.state, Flow.rename.state}:
        await message.answer("Сейчас ожидается название. /cancel — отмена.")
        return
    file = message.photo[-1] if message.photo else message.document
    if file.file_size is None or file.file_size > settings.max_file_mb * 1024**2:
        raise ValueError(f"Максимальный размер файла — {settings.max_file_mb} МиБ.")
    if message.document and message.document.mime_type not in {"image/png", "image/jpeg", "image/webp"}:
        raise ValueError("Отправьте статичный PNG, WEBP или JPEG.")
    status = await message.answer("⏳ Изображение в очереди. Обрабатываю…")
    raw = LimitedBuffer(settings.max_file_mb * 1024**2)
    await bot.download(file, destination=raw)
    opts = Options(**await db.options(message.from_user.id))
    eid = await emojis.create(message.from_user.id, raw.getvalue(), opts, message.media_group_id)
    await status.edit_text("✅ Готово")
    await show(message, message.from_user.id, eid, db, emojis=emojis)


@router.callback_query(F.data.startswith("history:"))
async def history(call: CallbackQuery, db):
    await call.answer()
    offset = max(0, int(call.data.split(":")[1]))
    rows = await db.history(call.from_user.id, offset)
    buttons = [[(f"Эмодзи #{r['id']}", f"show:{r['id']}")] for r in rows]
    if offset:
        buttons.append([("← Назад", f"history:{max(0, offset - 10)}")])
    if len(rows) == 10:
        buttons.append([("Далее →", f"history:{offset + 10}")])
    await call.message.answer(
        "История:" if rows else "История пуста.", reply_markup=keyboard(buttons + [[("Меню", "home")]])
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
    result = await emojis.reprocess(call.from_user.id, int(eid), opts)
    await show(call.message, call.from_user.id, result, db, editing=True, emojis=emojis)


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
    rows.append([("➕ Новый набор", f"create:{eid}:{kind}")])
    await call.message.answer(
        f"Выбрано изображений: {len(records)}. Куда добавить?",
        reply_markup=keyboard(rows + [[("Отмена", "home")]]),
    )


@router.callback_query(F.data.startswith("create:"))
async def new_pack(call: CallbackQuery, state: FSMContext, db):
    await call.answer()
    _, eid, kind = call.data.split(":")
    records = await selected(db, call.from_user.id, int(eid), kind)
    await state.clear()
    await state.set_state(Flow.title)
    await state.update_data(ids=[r["id"] for r in records])
    await call.message.answer("Введите название набора (1–64 символа).", reply_markup=cancel())


@router.message(Flow.title, F.text)
async def title(message: Message, state: FSMContext, db, stickers):
    title = message.text.strip()
    data = await state.get_data()
    records = [await db.emoji(message.from_user.id, eid) for eid in data["ids"]]
    name = await stickers.create(message.from_user.id, title, records)
    await state.clear()
    await message.answer(
        f"✅ Telegram подтвердил создание набора.\nhttps://t.me/addemoji/{name}", reply_markup=home()
    )


@router.callback_query(F.data.startswith("add:"))
async def add(call: CallbackQuery, db, stickers):
    await call.answer("Добавляю…")
    _, pid, eid, kind = call.data.split(":")
    records = await selected(db, call.from_user.id, int(eid), kind)
    name = await stickers.add(call.from_user.id, int(pid), records)
    await call.message.answer(
        f"✅ Добавление подтверждено Telegram.\nhttps://t.me/addemoji/{name}", reply_markup=home()
    )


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
        rows.append([("← Назад", f"pack:{pid}:{page - 1}")])
    if start + 10 < len(live.stickers):
        rows.append([("Далее →", f"pack:{pid}:{page + 1}")])
    rows.extend([[("Переименовать", f"rename:{pid}")], [("Мои наборы", "packs")]])
    await call.message.answer(
        f"{live.title} · {len(live.stickers)}/200\nhttps://t.me/addemoji/{pack['name']}",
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
        BufferedInputFile(data.getvalue(), filename="emoji.webp"),
        caption="Удалить этот эмодзи из набора?",
        reply_markup=keyboard(
            [
                [("Да, удалить", f"delete:{pid}:{index}:{sticker.file_unique_id}")],
                [("Назад", f"pack:{pid}:0")],
            ]
        ),
    )


@router.callback_query(F.data.startswith("delete:"))
async def delete(call: CallbackQuery, stickers):
    await call.answer()
    _, pid, index, unique = call.data.split(":")
    await stickers.delete(call.from_user.id, int(pid), int(index), unique)
    await call.message.answer(
        "✅ Удаление подтверждено.", reply_markup=keyboard([[("Открыть набор", f"pack:{pid}:0")]])
    )


@router.callback_query(F.data.startswith("rename:"))
async def rename(call: CallbackQuery, state: FSMContext, db, bot):
    await db.pack(call.from_user.id, int(call.data.split(":")[1]), bot.id)
    await call.answer()
    await state.clear()
    await state.set_state(Flow.rename)
    await state.update_data(pid=int(call.data.split(":")[1]))
    await call.message.answer("Введите новое название (1–64 символа).", reply_markup=cancel())


@router.message(Flow.rename, F.text)
async def rename_title(message: Message, state: FSMContext, stickers):
    data = await state.get_data()
    await stickers.rename(message.from_user.id, data["pid"], message.text.strip())
    await state.clear()
    await message.answer("✅ Название обновлено.", reply_markup=home())


@router.message()
async def fallback(message: Message):
    await message.answer("Отправьте фотографию или выберите действие.", reply_markup=home())


@router.callback_query()
async def old_button(call: CallbackQuery):
    await call.answer("Кнопка устарела. Откройте /start", show_alert=True)


@router.error()
async def on_error(event: ErrorEvent):
    exc = event.exception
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
    message = event.update.message or (
        event.update.callback_query.message if event.update.callback_query else None
    )
    if message:
        try:
            await message.answer(text, reply_markup=home())
        except TelegramAPIError:
            logger.warning("Could not deliver error notification")
    return True
