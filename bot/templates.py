"""HTML screens. All user-provided values are escaped at this boundary."""

from html import escape

from bot.emoji import html


def screen(title, body="", icon="create"):
    return f"{html(icon)}<b>{escape(title)}</b>" + (f"\n\n{body}" if body else "")


def home():
    return screen("Premium Emoji", "Создавайте собственные эмодзи\nиз фото, GIF, видео и стикеров.")


def notice(title, detail="", icon="success"):
    return screen(title, escape(detail), icon)


def image(eid, opts, detail="", configuring=False, editing=False):
    title = "Настройки изображения" if editing else "Настройка эмодзи" if configuring else "Эмодзи создан"
    lead = "Фотография успешно загружена." if configuring else f"Эмодзи #{eid} готов для добавления в набор."
    background = "удалён" if opts.remove_bg else "оригинальный (сохранён)"
    body = f"{lead}\n\nФон: <b>{background}</b>\nРазмер: <b>100 × 100</b>\nФормат: <b>Premium Emoji</b>"
    if editing:
        body += (
            f"\n\nМасштаб: <b>{opts.scale:.1f}×</b> · Отступ: <b>{opts.padding} px</b>"
            f"\nОбводка: <b>{opts.thickness} px</b> · "
            f"{'белая' if opts.outline == 'white' else 'чёрная'}"
        )
    if detail:
        body += "\n\n" + escape(detail.strip())
    return screen(title, body, "photo" if configuring else "settings" if editing else "success")


def settings(opts):
    return screen(
        "Настройки",
        (
            f"Фон: <b>{'удаление включено' if opts.remove_bg else 'оригинальный'}</b>\n"
            f"Масштаб: <b>{opts.scale:.1f}×</b>\nОтступ: <b>{opts.padding} px</b>\n"
            f"Обводка: <b>{opts.thickness} px</b>\n\nВыбери пресет или настрой изображение после загрузки."
        ),
        "settings",
    )


def pack(title, count, name):
    return screen(
        title,
        f"Эмодзи: <b>{count}</b>",
        "packs",
    )


def published(name, added=False):
    return screen(
        "Эмодзи добавлен в набор" if added else "Набор опубликован",
        "Telegram подтвердил действие.\n\n"
        f'<a href="https://t.me/addemoji/{escape(name, quote=True)}">Открыть набор</a>',
        "success",
    )


def help_text():
    return screen(
        "Помощь",
        (
            "1. Создайте набор и введите название или откройте «Мои наборы».\n"
            "2. Нажмите «Добавить», выберите источник и отправьте файлы. Можно отправлять альбомы и несколько сообщений подряд.\n"
            "3. Для удаления отправьте Premium Emoji в режиме «Удалить» и подтвердите весь выбор.\n\n"
            "Фон и пропорции фото сохраняются. Удаление фона включается отдельно.\n"
            "GIF и видео преобразуются в WEBM до 3 секунд.\n"
            "Импорт стикерпака сохраняет прогресс, поддерживает отмену и продолжение.\n"
            "Готовые Premium Emoji импортируются из доступных Telegram исходников; отдельные файлы могут быть недоступны.\n\n"
            "Для использования набора нужен Telegram Premium.\n"
            "/start — меню · /cancel — выйти из режима. Задачи отменяются кнопкой «Отменить»."
        ),
        "help",
    )
