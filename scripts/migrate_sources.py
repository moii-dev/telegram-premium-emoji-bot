"""Legacy original -> Telegram file_id migration (separate CLI, never starts polling).

Run inside the running container so no second bot is created:

    docker exec premiumbot-bot-1 python -m scripts.migrate_sources [options]

Without ``--execute`` nothing is sent or written. A real run needs ``--execute``,
``--chat-id`` and at least one ``--source``. This tool only calls sendDocument, getFile
(download) and deleteMessage; it never calls getUpdates or starts a dispatcher, so it
cannot conflict with the bot's single polling loop.
"""

import argparse
import asyncio
import contextlib
import json
import sys
from pathlib import Path

from services import source_migration as sm

LOCK_NAME = ".source-migration.lock"


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--database", type=Path, help="SQLite file (default: DATA_DIR/bot.sqlite3)")
    parser.add_argument("--execute", action="store_true", help="really upload to Telegram")
    parser.add_argument("--chat-id", type=int, help="separate service chat (required with --execute)")
    parser.add_argument("--source", action="append", default=[], help="legacy file to migrate (repeatable)")
    parser.add_argument("--emoji-id", action="append", type=int, help="limit to these history records")
    parser.add_argument("--delete-service-message", action="store_true",
                        help="delete the service message and re-verify the file_id")
    parser.add_argument("--rollback", action="store_true",
                        help="remove migration rows for --source (history and files stay)")
    return parser


def validate(parser, args):
    if args.execute and args.rollback:
        parser.error("--execute and --rollback are mutually exclusive")
    if args.execute and (args.chat_id is None or not args.source):
        parser.error("--execute requires --chat-id and at least one --source")
    if args.rollback and not args.source:
        parser.error("--rollback requires at least one --source")
    if args.delete_service_message and not args.execute:
        parser.error("--delete-service-message only makes sense with --execute")
    return args


def mask(value, keep=6):
    return value[:keep] + "..." if isinstance(value, str) and len(value) > keep else value


def scrub(text, token):
    return str(text).replace(token, "***") if token else str(text)


def present(info):
    """Printable result: identifiers masked, no file content, no token."""
    shown = dict(info)
    if "file_id" in shown:
        shown["file_id"] = mask(shown["file_id"])
    shown["source"] = Path(shown["source"]).name
    return shown


def _try_lock(handle):
    try:
        import fcntl

        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except ImportError:  # Windows development machines
        import msvcrt

        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)


@contextlib.contextmanager
def single_run_lock(directory):
    """Allow only one migration process at a time."""
    handle = open(Path(directory) / LOCK_NAME, "a+")  # noqa: SIM115 - held for the whole run
    try:
        try:
            _try_lock(handle)
        except OSError:
            raise SystemExit("Another migration is already running.") from None
        yield
    finally:
        handle.close()

async def run(args, db, bot, settings):
    results = []
    if args.rollback:
        for source in args.source:
            results.append({"source": source, "status": "rolled_back",
                            "removed": await sm.rollback(db, legacy_source=source, emoji_ids=args.emoji_id)})
        return results
    if not args.source:
        return [{"source": g["source"], "emoji_ids": g["emoji_ids"], "user_ids": g["user_ids"],
                 "status": "already_migrated" if g["fully_linked"] else (
                     "upload_required" if g["file_exists"] else "file_missing"),
                 "dry_run": True} for g in await sm.plan(db, bot.id)]
    for source in args.source:
        results.append(await sm.migrate_source(
            db, bot, settings, chat_id=args.chat_id, legacy_source=source, emoji_ids=args.emoji_id,
            dry_run=not args.execute, delete_service_message=args.delete_service_message,
        ))
    return results


async def main(argv=None):
    parser = build_parser()
    args = validate(parser, parser.parse_args(argv))
    from aiogram import Bot

    from config.settings import Settings
    from database.repository import Database

    settings = Settings()
    token = settings.bot_token.get_secret_value().strip()
    bot = Bot(token)  # separate Bot API session: no Dispatcher, no polling
    db = None
    try:
        with single_run_lock(settings.data_dir):
            db = Database(args.database or settings.data_dir / "bot.sqlite3")
            await db.open()
            for info in await run(args, db, bot, settings):
                print(json.dumps(present(info), indent=1, default=list, ensure_ascii=False))
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001 - report without traceback, which could expose the token URL
        print(f"{type(exc).__name__}: {scrub(exc, token)}", file=sys.stderr)
        return 1
    finally:
        await bot.session.close()
        if db is not None:
            await db.close()
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))