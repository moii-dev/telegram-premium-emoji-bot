from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup


def keyboard(rows):
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=text, callback_data=data) for text, data in row] for row in rows
        ]
    )


def home():
    return keyboard(
        [
            [("✨ Создать эмодзи", "new")],
            [("🗂 Мои наборы", "packs"), ("➕ Создать набор", "newpack")],
            [("🕘 История", "history:0"), ("⚙️ Настройки", "settings")],
            [("❔ Помощь", "help")],
        ]
    )


def cancel():
    return keyboard([[("Отмена / Главное меню", "home")]])


def preview(eid, batch=False, rectangular=False):
    rows = [
        [("➕ Добавить в набор", f"choose:{eid}:one")],
        [("🎛 Изменить обработку", f"edit:{eid}")],
        [("Оставить оригинал", f"apply:{eid}:keep"), ("Автоматический режим", f"apply:{eid}:auto")],
        [("✏️ Добавить обводку", f"apply:{eid}:stroke"), ("✂️ Удалить фон", f"apply:{eid}:remove")],
        [("🔄 Создать заново", f"apply:{eid}:keep"), ("Другое фото", "new")],
    ]
    if batch:
        rows.insert(1, [("📚 Весь альбом → в набор", f"choose:{eid}:batch")])
    if rectangular:
        rows.append([("Добавить поля", f"apply:{eid}:pad"), ("Обрезать до квадрата", f"apply:{eid}:crop")])
    rows.append([("Главное меню", "home")])
    return keyboard(rows)


def editor(eid, options):
    return keyboard(
        [
            [("Авто — рекомендация", f"apply:{eid}:auto"), ("Оставить оригинал", f"apply:{eid}:keep")],
            [("Удалить фон", f"apply:{eid}:remove")],
            [("Поля", f"apply:{eid}:pad"), ("Обрезка до квадрата", f"apply:{eid}:crop")],
            [("С обводкой", f"apply:{eid}:outline"), ("Мем / лицо", f"apply:{eid}:meme")],
            [(f"Удаление фона: {'вкл' if options.remove_bg else 'выкл'}", f"apply:{eid}:toggle")],
            [
                ("Масштаб −", f"apply:{eid}:smaller"),
                (f"{options.scale:.1f}× · Масштаб +", f"apply:{eid}:bigger"),
            ],
            [
                ("Отступ −", f"apply:{eid}:lesspad"),
                (f"{options.padding}px · Отступ +", f"apply:{eid}:morepad"),
            ],
            [
                (f"Обводка {options.thickness}px → +1", f"apply:{eid}:thicker"),
                (f"Цвет: {options.outline}", f"apply:{eid}:color"),
            ],
            [("Сохранить как настройки", f"default:{eid}"), ("Готово", f"show:{eid}")],
            [("Отмена", "home")],
        ]
    )
