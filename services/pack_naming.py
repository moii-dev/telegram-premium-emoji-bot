"""Shared display-title and Telegram short-name policy."""

import hashlib
import re
import secrets

DEFAULT_TITLE = "Мои эмодзи"


def base_title(value, username):
    value = " ".join(value.split())
    value = re.sub(rf"\s*\|?\s*@{re.escape(username)}\b", " ", value, flags=re.IGNORECASE)
    value = " ".join(value.split()).strip(" |")
    if not value:
        raise ValueError("Название не может быть пустым. Введи название или выбери стандартное.")
    return value


def pack_title(value, username, part=None):
    base = base_title(value, username)
    suffix = (f" #{part}" if part is not None else "") + f" | @{username}"
    if len(base) + len(suffix) > 64:
        raise ValueError(f"Название слишком длинное. Сократи его до {64 - len(suffix)} символов.")
    return base + suffix


def technical_name(username, identity=None, *, digest=None, prefix="emoji"):
    suffix = f"_by_{username}"
    if digest is None:
        raw = identity if isinstance(identity, bytes) else str(identity).encode()
        digest = hashlib.sha256(raw).hexdigest()[:24] if identity is not None else secrets.token_hex(12)
    available = 64 - len(suffix)
    name = (prefix + digest)[:available] + suffix
    if available < len(prefix) + 16 or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", name) or "__" in name:
        raise ValueError("Username бота не позволяет создать допустимое техническое имя набора.")
    return name
