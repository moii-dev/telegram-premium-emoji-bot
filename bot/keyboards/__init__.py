from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

COLORED_BUTTONS = True


def button(text, data, style=None, icon=None):
    # aiogram 3.x preserves extra_data in serialization on older releases too.
    from bot.emoji import icon as emoji_icon

    if icon is None:
        action = (data or "").split(":")[0]
        icon = {
            "newpack": "create",
            "beginadd": "create",
            "sources": "create",
            "packs": "packs",
            "pack": "packs",
            "help": "help",
            "selectdelete": "remove",
            "delete": "trash",
            "bulkdelete": "trash",
            "clearpack": "trash",
            "destroyask": "trash",
            "destroypack": "trash",
            "stopadd": "error",
            "canceldelete": "error",
            "resetdelete": "settings",
            "togglebg": "photo",
            "importinto": "packs",
        }.get(action)
        if action == "source":
            icon = {"photo": "photo", "video": "video", "sticker": "sticker", "pack": "sticker_pack"}.get(
                data.rsplit(":", 1)[-1]
            )
    fields = {}
    if style and COLORED_BUTTONS:
        fields["style"] = style
    if icon and emoji_icon(icon):
        fields["icon_custom_emoji_id"] = emoji_icon(icon)
    return InlineKeyboardButton(text=text, callback_data=data, **fields)


def keyboard(rows):
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [item if isinstance(item, InlineKeyboardButton) else button(*item) for item in row]
            for row in rows
        ]
    )


def home():
    return keyboard(
        [
            [button("Создать набор", "newpack", "success", "create")],
            [button("Мои наборы", "packs", "primary", "packs")],
            [button("Помощь", "help", icon="help")],
        ]
    )


def cancel():
    return keyboard([[button("Отмена", "home", "danger")]])


def configure(eid):
    return keyboard(
        [
            [button("Создать эмодзи", f"render:{eid}", "success", "create")],
            [button("Изменить фон", f"background:{eid}", "primary")],
            [button("Настройки изображения", f"edit:{eid}", icon="settings")],
            [button("Отмена", "home", "danger")],
        ]
    )


def background(eid):
    return keyboard(
        [
            [button("Сохранить исходный фон", f"apply:{eid}:bgkeep", "success")],
            [button("Удалить фон", f"apply:{eid}:bgremove", "primary")],
            [button("Назад", f"configure:{eid}", icon="back")],
        ]
    )


def preview(eid, batch=False, rectangular=False):
    rows = [
        [("Добавить в набор", f"choose:{eid}:one", "success", "packs")],
        [("Изменить обработку", f"edit:{eid}", "primary", "settings")],
        [("Другое фото", "new", "primary")],
    ]
    if batch:
        rows.insert(1, [("Весь альбом → в набор", f"choose:{eid}:batch")])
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
            [("Сохранить настройки", f"default:{eid}", "success"), ("Готово", f"configure:{eid}", "success")],
            [("Отмена", "home", "danger")],
        ]
    )
