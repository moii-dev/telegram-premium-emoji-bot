"""Photo → grid → queued preview → confirmed queued publication."""

import json

from aiogram import F, Router
from aiogram.filters import StateFilter

from bot.keyboards import cancel, keyboard
from bot.states import Flow
from services.mosaic_image import grid

router = Router()


def grids():
    return keyboard([
        [(f"{n}×{n}", f"mosaicsize:{n}") for n in (4, 5, 6)],
        [(f"{n}×{n}", f"mosaicsize:{n}") for n in (8, 10)],
        [("Свой размер", "mosaiccustom")],
        [("Отмена", "home", "danger")],
    ])


@router.callback_query(F.data.startswith("mosaicstart:"))
async def start(call, state, workspace):
    sid = int(call.data.split(":")[1])
    title = (await workspace.session(call.from_user.id, sid))["title"] if sid else "Мозаика из фото"
    await call.answer()
    await state.clear()
    await state.set_state(Flow.mosaic_photo)
    await state.update_data(mosaic_title=title)
    await call.message.answer("Отправьте одну фотографию или PNG / JPEG / WEBP файлом. "
                              "Фото целиком сохраняется с прозрачными полями. Для лучшего качества отправляйте файл.",
                              reply_markup=cancel())


@router.message(Flow.mosaic_photo, ~F.text.startswith("/"))
async def photo(message, state, settings, album_messages=None):
    if message.media_group_id or album_messages:
        raise ValueError("Для одной мозаики отправьте одно изображение без альбома.")
    media = message.photo[-1] if message.photo else message.document
    if not media or (message.document and message.document.mime_type not in {"image/png", "image/jpeg", "image/webp"}):
        raise ValueError("Отправьте фотографию или статичное изображение PNG / JPEG / WEBP.")
    if (media.file_size or 0) > settings.max_file_mb * 1024**2:
        raise ValueError(f"Файл должен быть не больше {settings.max_file_mb} МБ.")
    await state.update_data(mosaic_file=media.file_id, mosaic_mode="pad")
    await state.set_state(Flow.mosaic_grid)
    await message.answer("Выберите сетку. Можно ввести столбцы×строки, например 8×5. "
                         "До 100 ячеек; на узком экране удобнее 4–6 столбцов.", reply_markup=grids())


@router.callback_query(F.data.startswith("mosaicgrid:"))
async def change_grid(call, state, mosaic):
    render = await mosaic.get(call.from_user.id, call.data.split(":")[1])
    payload = json.loads(render["payload"])
    if "file_id" not in payload:
        raise ValueError("Срок хранения исходника истёк. Отправьте фото снова.")
    await call.answer()
    await state.clear()
    await state.set_state(Flow.mosaic_grid)
    await state.update_data(mosaic_file=payload["file_id"], mosaic_title=payload["title"], mosaic_mode=payload["mode"])
    await call.message.answer("Выберите новую сетку или введите столбцы×строки.", reply_markup=grids())
    await call.message.answer("Поля сохраняют всё фото; обрезка заполняет сетку целиком.",
        reply_markup=keyboard([[("Прозрачные поля", "mosaicmode:pad"), ("Обрезать края", "mosaicmode:crop")]]))


@router.callback_query(Flow.mosaic_grid, F.data.startswith("mosaicmode:"))
async def mode(call, state):
    value = call.data.split(":")[1]
    if value not in {"pad", "crop"}:
        raise ValueError("Неизвестный режим.")
    await state.update_data(mosaic_mode=value)
    await call.answer("Режим выбран. Теперь выберите сетку.")


async def preview(uid, chat_id, value, state, mosaic):
    cols, rows = grid(value)
    data = await state.get_data()
    rid = await mosaic.create(uid, {"file_id": data["mosaic_file"], "title": data["mosaic_title"],
                                   "mode": data.get("mosaic_mode", "pad"), "cols": cols, "rows": rows})
    await mosaic.enqueue(uid, chat_id, rid)


@router.callback_query(Flow.mosaic_grid, F.data.startswith("mosaicsize:"))
async def size(call, state, mosaic):
    await call.answer()
    await preview(call.from_user.id, call.message.chat.id, call.data.split(":")[1], state, mosaic)


@router.callback_query(Flow.mosaic_grid, F.data == "mosaiccustom")
async def custom(call):
    await call.answer()
    await call.message.answer("Введите число (например 7) или столбцы×строки (например 8×5). "
                              "Каждая сторона: от 2 до 10.", reply_markup=cancel())


@router.message(Flow.mosaic_grid, F.text & ~F.text.startswith("/"))
async def custom_grid(message, state, mosaic):
    await preview(message.from_user.id, message.chat.id, message.text, state, mosaic)


@router.message(StateFilter(Flow.mosaic_grid), ~F.text.startswith("/"))
async def need_grid(message):
    await message.answer("Выберите размер кнопкой или введите, например, 6×6.", reply_markup=grids())


@router.callback_query(F.data.startswith("mosaicpublish:"))
async def publish(call, mosaic):
    await call.answer()
    await mosaic.enqueue(call.from_user.id, call.message.chat.id, call.data.split(":")[1], publish=True)


@router.callback_query(F.data.startswith("mosaicresume:"))
async def resume(call, mosaic):
    await call.answer()
    await mosaic.enqueue(call.from_user.id, call.message.chat.id, call.data.split(":")[1], publish=True, resume=True)
