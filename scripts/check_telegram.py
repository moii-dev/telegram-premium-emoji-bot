"""Read-only connectivity check. Never prints the token or publishes artwork."""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from aiogram import Bot

from config.settings import Settings


async def main():
    settings = Settings()
    async with Bot(settings.bot_token.get_secret_value()) as bot:
        try:
            me = await asyncio.wait_for(bot.get_me(), 25)
            print(f"getMe: OK, @{me.username}")
        except Exception as exc:  # noqa: BLE001 - avoid leaking HTTP URLs containing credentials
            print(f"getMe: FAILED ({type(exc).__name__})")
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
