import hashlib
from pathlib import Path

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, FSInputFile, Message

from bot import templates as ui
from bot.keyboards import cancel, keyboard
from bot.states import Flow
from services.emoji_service import atomic_write
from services.task_files import task_directory
from utils.files import LimitedBuffer

router = Router()


@router.callback_query(F.data.startswith("importstatus:"))
async def import_status(call: CallbackQuery, db, bot, batch_processor):
    import json
    import time

    rows = await db.rows(
        "SELECT * FROM import_jobs WHERE id=? AND user_id=? AND bot_id=?",
        (int(call.data.split(":")[1]), call.from_user.id, bot.id),
    )
    if rows:
        # Explicit refreshes share the progress throttle with automatic updates.
        previous = getattr(batch_processor, "_refresh", {})
        now = time.monotonic()
        if now - previous.get(rows[0]["id"], 0) >= 3:
            previous[rows[0]["id"]] = now
            batch_processor._refresh = previous
            await batch_processor.progress(
                rows[0], json.loads(rows[0]["payload"]), final=rows[0]["status"] not in {"queued", "running"}
            )
    await call.answer()


def result_buttons(eid, video=False):
    return keyboard(
        [
            [("Добавить в мой набор", f"choose:{eid}:one", "success", "packs")],
            [
                (
                    "Изменить длительность" if video else "Изменить изображение",
                    f"clip:{eid}" if video else f"edit:{eid}",
                    "primary",
                    "settings",
                )
            ],
            *([[("Посмотреть результат", f"watch:{eid}")]] if video else []),
            [("Создать ещё", "animated" if video else "new"), ("Мои наборы", "packs")],
        ]
    )


@router.callback_query(F.data.in_({"animated", "import", "defaultpacks"}))
async def menu(call: CallbackQuery, state: FSMContext, db, bot):
    await call.answer()
    await state.clear()
    if call.data == "defaultpacks":
        packs = await db.packs(call.from_user.id, bot.id)
        await call.message.edit_text(
            ui.notice("Набор по умолчанию", "Новые эмодзи автоматически добавляются в выбранный набор."),
            reply_markup=keyboard(
                [[(p["title"], f"setpack:{p['id']}")] for p in packs] + [[("Меню", "home")]]
            ),
        )
    else:
        await call.message.edit_text(
            ui.notice(
                "Анимированный эмодзи" if call.data == "animated" else "Конвертировать стикерпак",
                "Отправьте GIF, MP4, MOV или WEBM. Для длинного видео можно выбрать фрагмент."
                if call.data == "animated"
                else "Отправьте ссылку https://t.me/addstickers/имя_набора.",
                "create",
            ),
            reply_markup=cancel(),
        )


@router.callback_query(F.data.startswith("setpack:"))
async def set_pack(call: CallbackQuery, pack_manager):
    await pack_manager.set_default(call.from_user.id, int(call.data.split(":")[1]))
    await call.answer("Набор по умолчанию сохранён")


@router.message(F.text.regexp(r"^(?:https?://)?(?:t\.me|telegram\.me)/addstickers/"))
async def inspect_pack(message: Message, state: FSMContext, importer, db):
    if await state.get_state() in {Flow.title.state, Flow.rename.state, Flow.confirm_pack.state}:
        raise ValueError("Заверши выбор названия и подтверждение или нажми /cancel.")
    pack = await importer.inspect(message.text)
    types = {"animated" if s.is_animated else "video" if s.is_video else "static" for s in pack.stickers}
    split = len(pack.stickers) > 200
    cid = await db.execute(
        "INSERT INTO import_confirmations(user_id,source,split) VALUES (?,?,?)",
        (message.from_user.id, pack.name, int(split)),
    )
    await message.answer(
        ui.notice(
            "Преобразовать стикерпак?",
            f"{pack.title}\nСтикеров: {len(pack.stickers)}\nТипы: {', '.join(sorted(types))}\n"
            + ("Набор будет разделён на части по 200 эмодзи.\n" if split else "")
            + "Подтвердите, что у вас есть разрешение на преобразование и повторную публикацию.",
        ),
        reply_markup=keyboard(
            [
                [("Подтверждаю права" + (" и разделение" if split else ""), f"importyes:{cid}", "success")],
                [("Отмена", "home", "danger")],
            ]
        ),
    )


@router.callback_query(F.data.startswith("importyes:"))
async def confirm_import(call: CallbackQuery, state: FSMContext, importer, db, batch_processor):
    await call.answer()
    rows = await db.rows(
        "SELECT * FROM import_confirmations WHERE id=? AND user_id=?",
        (int(call.data.split(":")[1]), call.from_user.id),
    )
    if not rows:
        raise ValueError("Подтверждение недоступно. Отправьте ссылку ещё раз.")
    confirmation = rows[0]
    pack = await importer.inspect("https://t.me/addstickers/" + confirmation["source"])
    await state.clear()
    await state.update_data(
        import_source=confirmation["source"], split=bool(confirmation["split"]), count=len(pack.stickers)
    )
    from bot.handlers.pack_creation import ask_title

    await ask_title(call.message, state)


@router.callback_query(F.data.startswith("importcancel:"))
async def cancel_import(call: CallbackQuery, batch_processor):
    await batch_processor.cancel(call.from_user.id, int(call.data.split(":")[1]))
    await call.answer("Операция отменена; уже созданные эмодзи сохранены")


@router.callback_query(F.data.startswith("importresume:"))
async def resume_import(call: CallbackQuery, db, bot, batch_processor):
    jid = int(call.data.split(":")[1])
    await db.execute(
        "UPDATE import_jobs SET status='queued',chat_id=?,message_id=? WHERE id=? AND user_id=? AND bot_id=? AND status IN ('failed','cancelled')",
        (call.message.chat.id, call.message.message_id, jid, call.from_user.id, bot.id),
    )
    if batch_processor.queue:
        jobs = await db.rows(
            "SELECT * FROM import_jobs WHERE id=? AND user_id=? AND bot_id=? AND status='queued'",
            (jid, call.from_user.id, bot.id),
        )
        if jobs:
            try:
                await batch_processor.schedule(jobs[0])
            except ValueError:
                await db.execute(
                    "UPDATE import_jobs SET status='failed' WHERE id=? AND status='queued'", (jid,)
                )
                raise
    batch_processor.wake.set()
    await call.answer("Операция продолжится с сохранённого места")


async def save_video(uid, raw, suffix, emojis, video_emoji, start=0, duration=3, source_path=None,
                     source_file_id=None):
    digest = hashlib.sha256(raw).hexdigest()
    result = emojis.root / (hashlib.sha256(f"{digest}:{start}:{duration}".encode()).hexdigest() + ".webm")
    if not result.exists():
        with task_directory(emojis.settings) as directory:
            source = Path(directory) / ("input" + suffix)
            source.write_bytes(raw)
            target = await video_emoji.convert(source, Path(directory) / "emoji.webm", start, duration)
            atomic_write(result, Path(target).read_bytes())
    result.touch()
    reference = "telegram:" + source_file_id if source_file_id else source_path or ""
    return await emojis.save_result(uid, reference, result, {"source_suffix": suffix})


@router.message(F.photo | F.document | F.video | F.animation)
async def upload(
    message: Message,
    state: FSMContext,
    db,
    emojis,
    settings,
    bot,
    instant,
    video_emoji,
    pack_manager,
    photo_albums=None,
    album_messages=None,
):
    if await state.get_state() in {Flow.title.state, Flow.rename.state, Flow.confirm_pack.state}:
        raise ValueError("Введи название или нажми /cancel.")
    if album_messages and photo_albums:
        await photo_albums.create(album_messages)
        return
    file = message.photo[-1] if message.photo else message.animation or message.video or message.document
    if file.file_size is None or file.file_size > settings.max_file_mb * 1024**2:
        raise ValueError(f"Максимальный размер файла — {settings.max_file_mb} МиБ.")
    suffix = Path(getattr(file, "file_name", "") or "").suffix.lower()
    mime = getattr(file, "mime_type", "") or ""
    animated = bool(
        message.video
        or message.animation
        or suffix in {".gif", ".mp4", ".mov", ".webm"}
        or mime.startswith("video/")
        or mime == "image/gif"
    )
    if not animated and not message.photo and mime not in {"image/png", "image/jpeg", "image/webp"}:
        raise ValueError("Поддерживаются фото, PNG, WEBP, JPEG, GIF, MP4, MOV и WEBM.")
    from services.task_context import current_task

    context = current_task.get()
    status = None
    if context:
        saved = await context["manager"].get(context["row"]["id"])
        if saved["message_id"]:
            status = Message(message_id=saved["message_id"], date=message.date, chat=message.chat).as_(bot)
            context["owns_status"] = True
    status = status or await message.answer(
        ui.notice(
            "Создание анимированного эмодзи" if animated else "Создание эмодзи",
            "Файл получен. Подготавливаем для Telegram.",
            "processing",
        )
    )
    with LimitedBuffer(settings.max_file_mb * 1024**2) as buffer:
        await bot.download(file, destination=buffer, timeout=settings.media_timeout)
        raw = buffer.getvalue()
    uid = message.from_user.id
    if animated:
        suffix = suffix if suffix in {".gif", ".mp4", ".mov", ".webm"} else ".mp4"
        try:
            eid = await save_video(uid, raw, suffix, emojis, video_emoji, source_file_id=file.file_id)
        except (ValueError, TimeoutError):
            eid = await db.add_emoji(
                uid, "telegram:" + file.file_id, "",
                {"pending_video": True, "source_suffix": suffix},
            )
            await status.edit_text(
                ui.notice(
                    "Выберите короткий фрагмент",
                    "Не удалось подготовить анимацию. Выберите начало и длительность до 3 секунд; повреждённый файл нужно загрузить заново.",
                ),
                reply_markup=keyboard([[("Выбрать фрагмент", f"clip:{eid}", "primary")], [("Меню", "home")]]),
            )
            return
    else:
        eid = await instant.create(uid, raw, message.media_group_id, source_file_id=file.file_id)
    record = await db.emoji(uid, eid)
    try:
        name = await pack_manager.add_default(uid, eid)
    except ValueError:
        await status.edit_text(
            ui.notice(
                "Эмодзи готов!",
                "Не удалось добавить в набор по умолчанию. Выберите другой набор или создайте новый.",
            ),
            reply_markup=result_buttons(eid, animated),
        )
        await message.answer_document(FSInputFile(record["result"]))
        return
    detail = (
        "Telegram подтвердил добавление.\nhttps://t.me/addemoji/" + name
        if name
        else "Готово к публикации. Выберите существующий или создайте личный набор."
    )
    await status.edit_text(
        ui.notice("Анимированный эмодзи готов!" if animated else "Эмодзи готов!", detail),
        reply_markup=result_buttons(eid, animated),
    )
    await message.answer_document(
        FSInputFile(record["result"]), caption="100 × 100 · VP9 WEBM" if animated else "100 × 100 · PNG"
    )


@router.callback_query(F.data.startswith("albumretry:"))
async def retry_album(call: CallbackQuery, photo_albums):
    await call.answer("Повторяю неудачные фото…")
    await photo_albums.resume(call.from_user.id, int(call.data.split(":")[1]))


@router.callback_query(F.data.startswith("watch:"))
async def watch(call: CallbackQuery, db):
    record = await db.emoji(call.from_user.id, int(call.data.split(":")[1]))
    await call.answer()
    await call.message.answer_sticker(FSInputFile(record["result"]))


@router.callback_query(F.data.startswith("clip:"))
async def clip(call: CallbackQuery, state: FSMContext, db):
    eid = int(call.data.split(":")[1])
    await db.emoji(call.from_user.id, eid)
    await call.answer()
    await state.set_state(Flow.clip)
    await state.update_data(clip_eid=eid)
    await call.message.answer(
        ui.notice(
            "Выбрать фрагмент",
            "Введите начало и длительность в секундах, например: 5 2.5. Максимум 3 секунды.",
        ),
        reply_markup=cancel(),
    )


@router.message(Flow.clip, F.text)
async def clip_text(message: Message, state: FSMContext, db, emojis, video_emoji):
    try:
        start, duration = map(float, message.text.replace(",", ".").split())
    except ValueError as exc:
        raise ValueError("Введите два числа: начало и длительность, например 5 2.5.") from exc
    record = await db.emoji(message.from_user.id, (await state.get_data())["clip_eid"])
    suffix = await emojis.source_suffix(record)
    raw = await emojis.source_bytes(record)
    file_id = await emojis.source_file_id(record)
    eid = await save_video(
        message.from_user.id,
        raw,
        suffix,
        emojis,
        video_emoji,
        start,
        duration,
        source_path=record["source"] if not file_id else None,
        source_file_id=file_id,
    )
    await state.clear()
    result = await db.emoji(message.from_user.id, eid)
    await message.answer_document(
        FSInputFile(result["result"]),
        caption=ui.notice("Анимированный эмодзи готов!", "Выбранный фрагмент готов к добавлению."),
        reply_markup=result_buttons(eid, True),
    )
