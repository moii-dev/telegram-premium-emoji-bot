"""HTML screens. All user-provided values are escaped at this boundary."""

from html import escape

from bot.emoji import html


def screen(title, body="", icon="create"):
    return f"{html(icon)}<b>{escape(title)}</b>" + (f"\n\n{body}" if body else "")


def home():
    return screen("Создать Premium Emoji", "Отправь фото, GIF, видео или ссылку на стикерпак.")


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
        f"Эмодзи: <b>{count} / 200</b>\n\n"
        f'<a href="https://t.me/addemoji/{escape(name, quote=True)}">Открыть набор в Telegram</a>',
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
        "Как создать эмодзи",
        (
            "1. Отправь <b>фото</b> или PNG / WEBP / JPEG.\n"
            "2. Получи готовое изображение с центральной обрезкой до квадрата.\n"
            "3. Создай личный набор или выбери существующий. Новые эмодзи добавляются в набор по умолчанию.\n\n"
            "<b>Анимация:</b> отправь GIF, MP4, MOV или WEBM. Результат — VP9 WEBM, до 3 секунд; фрагмент можно изменить.\n\n"
            "<b>Стикерпаки:</b> отправь ссылку t.me/addstickers/… и подтверди права на повторную публикацию. "
            "Прогресс сохраняется, создание можно отменить и продолжить.\n\n"
            "<b>Исходный фон сохраняется.</b> Удаление фона включается отдельно. "
            "Для неквадратных фото доступны поля и обрезка. Авто даёт только рекомендацию.\n\n"
            "PNG и WEBP отправляй как файл для сохранения прозрачности. "
            "Альбом — до 10 фото; результаты можно добавить вместе.\n\n"
            "Масштаб больше 1× обрезает края; увеличение не восстанавливает детали. "
            "Качество удаления фона зависит от фото.\n\n"
            "Для использования набора нужен <b>Telegram Premium</b>. Открой ссылку и добавь набор сам. "
            "Просмотр PNG доступен без Premium. Бот управляет только созданными им наборами; "
            "новый набор создаётся с первым эмодзи.\n\n"
            "/start — меню · /cancel — отмена · /help — помощь"
        ),
        "help",
    )
