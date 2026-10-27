"""Repair Telegram menus without starting polling or touching user data.

Usage: python -m scripts.register_commands [--language uk] [--chat-id 123]
"""

import argparse
import asyncio

from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.types import BotCommandScopeChat, BotCommandScopeChatAdministrators, BotCommandScopeChatMember

from bot.commands import register_commands
from config.settings import Settings


async def run(args):
    settings = Settings()
    scopes = [scope(chat_id=chat) for chat in args.chat_id
              for scope in (BotCommandScopeChat, BotCommandScopeChatAdministrators)]
    scopes.extend(BotCommandScopeChatMember(chat_id=chat, user_id=user) for chat, user in args.chat_member)
    async with Bot(settings.bot_token.get_secret_value(), session=AiohttpSession(timeout=15)) as bot:
        me = await bot.get_me()
        if me.username != args.expected_username:
            raise RuntimeError("Bot identity does not match --expected-username; no changes made")
        updated = await register_commands(bot, language_codes=args.language, chat_scopes=scopes)
        print(f"@{me.username}: updated and verified {len(updated)} command menus")
        for scope, language in updated:
            print(f"  {scope}/{language or 'fallback'}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--language", action="append", default=[], help="Additional ISO 639-1 language")
    parser.add_argument("--chat-id", action="append", type=int, default=[])
    parser.add_argument("--chat-member", action="append", nargs=2, type=int, default=[], metavar=("CHAT", "USER"))
    parser.add_argument("--expected-username", default="CreatePremiumEmojiBot")
    asyncio.run(run(parser.parse_args()))
