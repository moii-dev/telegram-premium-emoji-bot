"""Unicode command descriptions shared by startup and the repair CLI."""

from aiogram import Bot
from aiogram.types import (
    BotCommand,
    BotCommandScopeAllChatAdministrators,
    BotCommandScopeAllGroupChats,
    BotCommandScopeAllPrivateChats,
    BotCommandScopeDefault,
)

from utils.text_encoding import has_mojibake

COMMAND_DESCRIPTIONS = {
    "start": "Главное меню",
    "cancel": "Отменить действие",
    "help": "Помощь",
}


async def register_commands(bot: Bot, *, language_codes=(), chat_scopes=()):
    """Refresh fallback/Russian menus and repair existing scoped overrides.

    Telegram cannot enumerate registered scopes/languages. Extra known languages
    and chat/member scopes can be supplied by the standalone repair command.
    Unrelated commands and valid translations in overrides are preserved.
    """
    commands = [BotCommand(command=name, description=text) for name, text in COMMAND_DESCRIPTIONS.items()]
    if any(has_mojibake(command.description) for command in commands):
        raise ValueError("Command descriptions contain mojibake")
    scopes = (
        BotCommandScopeDefault(),
        BotCommandScopeAllPrivateChats(),
        BotCommandScopeAllGroupChats(),
        BotCommandScopeAllChatAdministrators(),
        *chat_scopes,
    )
    updated = []
    for scope in scopes:
        for language in dict.fromkeys(("", "ru", "en", *language_codes)):
            if scope.type == "default" and language in ("", "ru"):
                desired = commands
            else:
                existing = await bot.get_my_commands(scope=scope, language_code=language)
                desired = [
                    command.model_copy(update={"description": COMMAND_DESCRIPTIONS[command.command]})
                    if command.command in COMMAND_DESCRIPTIONS and has_mojibake(command.description)
                    else command
                    for command in existing
                ]
                if desired == existing:
                    continue
            await bot.set_my_commands(desired, scope=scope, language_code=language)
            saved = await bot.get_my_commands(scope=scope, language_code=language)
            # Telegram objects returned by aiogram carry a private Bot binding;
            # compare the API fields, not Pydantic's private model attributes.
            if [c.model_dump() for c in saved] != [c.model_dump() for c in desired]:
                raise RuntimeError(f"Command verification failed: {scope.type}/{language or 'fallback'}")
            updated.append((scope.type, language))
    return updated
