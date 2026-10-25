"""Adaptive icons from https://t.me/addemoji/UI_Icons.

IDs, fallback characters and needs_repainting verified with getStickerSet on
2026-10-24. Revalidated at startup; unavailable icons are omitted entirely.
Override CUSTOM_EMOJI_SET_NAME to resolve a different set by semantic emoji.
"""

import logging
from html import escape

from aiogram.exceptions import TelegramAPIError

DEFAULT_CATALOG = {
    "create": ("5444939047132755535", "⭐️"),
    "photo": ("5447471097857473538", "🖼"),  # Visually verified photos, not the pause-shaped icon.
    "video": ("5445344161333015312", "📹"),
    "sticker": ("5444965220663458467", "📄"),
    "sticker_pack": ("5447257461889202335", "🗄"),
    "back": ("5447506720316225765", "⬅️"),
    "remove": ("5447155993286832278", "➖"),
    "trash": ("5445005936953424165", "🗑"),
    "settings": ("5444869180899752137", "⚙️"),
    "packs": ("5447408120752013199", "📁"),  # Visually verified outline folder in UI_Icons.
    "help": ("5247236071795754971", "ℹ️"),
    "processing": ("5445350406215465190", "⏰"),
    "success": ("5444987348334965906", "✅"),
    "error": ("5447381715293074599", "⚠️"),
}
SYMBOLS = {
    "create": ("✨", "⭐", "🌟"),
    "photo": ("🖼", "📷", "📸"),
    "video": ("📹", "🎥", "🎞"),
    "sticker": ("📄", "📝"),
    "sticker_pack": ("🗄", "🗃", "📦"),
    "back": ("⬅", "◀", "↩"),
    "remove": ("➖",),
    "trash": ("🗑",),
    "settings": ("⚙", "🎛"),
    "packs": ("📁", "🗂", "📦"),
    "help": ("ℹ", "❓", "💡"),
    "processing": ("⏳", "⌛", "🔄", "⏰"),
    "success": ("✅", "👍"),
    "error": ("❗", "⚠", "❌"),
}
CATALOG: dict[str, tuple[str, str]] = {}


def icon(name: str) -> str | None:
    return CATALOG.get(name, (None, ""))[0]


def html(name: str) -> str:
    entry = CATALOG.get(name)
    if not entry:
        return ""  # Plain typography when unavailable; no Unicode imitation.
    eid, fallback = entry
    return f'<tg-emoji emoji-id="{eid}">{escape(fallback)}</tg-emoji> '


async def initialize(bot, enabled=True, set_name=""):
    CATALOG.clear()
    if not enabled:
        return
    try:
        if not set_name:
            stickers = await bot.get_custom_emoji_stickers(
                custom_emoji_ids=[entry[0] for entry in DEFAULT_CATALOG.values()], request_timeout=15
            )
            verified = {s.custom_emoji_id: s for s in stickers if s.custom_emoji_id and s.emoji}
            for name, (eid, _) in DEFAULT_CATALOG.items():
                if eid in verified:
                    CATALOG[name] = (eid, verified[eid].emoji)
            logging.getLogger(__name__).info("Verified %s adaptive UI emoji", len(CATALOG))
            return
        sticker_set = await bot.get_sticker_set(name=set_name, request_timeout=15)
        if sticker_set.sticker_type != "custom_emoji":
            logging.getLogger(__name__).warning("UI emoji set must contain custom emoji")
            return
        for name, candidates in SYMBOLS.items():
            for candidate in candidates:
                match = next(
                    (
                        s
                        for s in sticker_set.stickers
                        if s.custom_emoji_id
                        and (s.emoji or "").replace("\ufe0f", "") == candidate.replace("\ufe0f", "")
                    ),
                    None,
                )
                if match:
                    CATALOG[name] = (match.custom_emoji_id, match.emoji)
                    break
        logging.getLogger(__name__).info("Verified %s UI emoji from %s", len(CATALOG), set_name)
    except TelegramAPIError as exc:
        logging.getLogger(__name__).warning("UI emoji unavailable: %s", type(exc).__name__)
