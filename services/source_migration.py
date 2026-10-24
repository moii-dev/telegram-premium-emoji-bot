"""Migration of legacy on-disk originals to Telegram file_id references.

Identifiers of ORIGINAL uploads live in ``emoji_source_media``. ``emoji_media`` keeps only
identifiers of finished results and is never read or written here, except for a guard that
refuses to register a result identifier as an original.

Nothing in this module deletes files or history rows. Uploading to Telegram happens only in
:func:`migrate_source` with ``dry_run=False``.
"""

import asyncio
import hashlib
import io
import re
import time
from pathlib import Path

HASH_NAME = re.compile(r"^[0-9a-f]{64}$")


class SourceMigrationError(ValueError):
    pass


def legacy_suffix(source):
    suffix = Path(source).suffix.lower()
    return "" if suffix == ".source" else suffix


def _file_info(path):
    digest = hashlib.sha256()
    size = 0
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


async def plan(db, bot_id):
    """Read-only inventory grouped by legacy source file; one group may serve many records."""
    rows = await db.rows(
        "SELECT e.id,e.user_id,e.source,s.file_id,s.verified_at FROM emojis e "
        "LEFT JOIN emoji_source_media s ON s.emoji_id=e.id AND s.bot_id=? "
        "WHERE e.source!='' AND e.source NOT LIKE 'telegram:%' ORDER BY e.id",
        (bot_id,),
    )
    groups = {}
    for row in rows:
        group = groups.setdefault(row["source"], {"source": row["source"], "emoji_ids": [],
                                                   "user_ids": set(), "linked_ids": []})
        group["emoji_ids"].append(row["id"])
        group["user_ids"].add(row["user_id"])
        if row["file_id"] and row["verified_at"]:
            group["linked_ids"].append(row["id"])
    result = []
    for group in groups.values():
        path = Path(group["source"])
        exists = await asyncio.to_thread(path.is_file)
        group["file_exists"] = exists
        group["user_ids"] = sorted(group["user_ids"])
        if exists:
            group["sha256"], group["size"] = await asyncio.to_thread(_file_info, path)
            group["name_matches_hash"] = (
                HASH_NAME.match(path.stem) is not None and path.stem == group["sha256"]
            )
        group["fully_linked"] = len(group["linked_ids"]) == len(group["emoji_ids"])
        group["needs_upload"] = exists and not group["fully_linked"]
        result.append(group)
    return result


async def link_source(db, *, bot_id, legacy_source, file_id, file_unique_id, send_method,
                      sha256, size, suffix="", emoji_ids=None, verified=False):
    """Attach one uploaded original to every history record that used the legacy file."""
    now = time.time()
    async with db.transaction() as conn:
        cursor = await conn.execute("SELECT id FROM emojis WHERE source=? ORDER BY id", (legacy_source,))
        ids = [row[0] for row in await cursor.fetchall()]
        if not ids:
            raise SourceMigrationError("No history record references this file.")
        if emoji_ids is not None:
            unknown = set(emoji_ids) - set(ids)
            if unknown:
                raise SourceMigrationError(f"Records do not use this source: {sorted(unknown)}")
            ids = [i for i in ids if i in set(emoji_ids)]
        cursor = await conn.execute("SELECT 1 FROM emoji_media WHERE file_id=? OR file_unique_id=?",
                                    (file_id, file_unique_id))
        if await cursor.fetchone():
            raise SourceMigrationError("Identifier belongs to a finished result, not an original.")
        for eid in ids:
            cursor = await conn.execute("SELECT file_id,sha256 FROM emoji_source_media WHERE emoji_id=?", (eid,))
            existing = await cursor.fetchone()
            if existing and (existing["file_id"] != file_id or existing["sha256"] != sha256):
                raise SourceMigrationError(f"Record {eid} is already linked to another original.")
            if existing:
                if verified:
                    await conn.execute(
                        "UPDATE emoji_source_media SET verified_at=? WHERE emoji_id=? AND verified_at IS NULL",
                        (now, eid),
                    )
                continue
            await conn.execute(
                "INSERT INTO emoji_source_media(emoji_id,bot_id,file_id,file_unique_id,send_method,"
                "sha256,size,suffix,legacy_source,verified_at,migrated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (eid, bot_id, file_id, file_unique_id, send_method, sha256, size, suffix,
                 legacy_source, now if verified else None, now),
            )
    return ids


async def rollback(db, *, legacy_source=None, emoji_ids=None):
    """Remove only emoji_source_media rows; history, results and files stay untouched."""
    if legacy_source is None and emoji_ids is None:
        raise SourceMigrationError("Specify what to roll back.")
    clauses, args = [], []
    if legacy_source is not None:
        clauses.append("legacy_source=?")
        args.append(legacy_source)
    if emoji_ids is not None:
        ids = list(emoji_ids)
        placeholders = ",".join("?" * len(ids))
        clauses.append(f"emoji_id IN ({placeholders})")
        args.extend(ids)
    async with db.transaction() as conn:
        cursor = await conn.execute("DELETE FROM emoji_source_media WHERE " + " AND ".join(clauses), args)
        return cursor.rowcount


async def deletable_files(db, bot_id):
    """Legacy originals whose every referencing record has a verified remote copy.

    A file qualifies only if no record still uses it unlinked, no finished result points at
    it and no active queue task needs it. The caller decides about deletion; this never deletes.
    """
    protected = set()
    tables = await db.rows("SELECT name FROM sqlite_master WHERE name='processing_tasks'")
    if tables:
        for row in await db.rows(
            "SELECT input_file,output_file FROM processing_tasks WHERE status IN ('PENDING','PROCESSING')"
        ):
            protected.update(p for p in (row["input_file"], row["output_file"]) if p)
    results = {row["result"] for row in await db.rows("SELECT result FROM emojis")}
    deletable = []
    for group in await plan(db, bot_id):
        source = group["source"]
        if group["file_exists"] and group["fully_linked"] and source not in protected and source not in results:
            deletable.append({"file": source, "size": group["size"], "emoji_ids": group["emoji_ids"]})
    return deletable


async def preflight(db, settings, *, chat_id, legacy_source, emoji_ids=None):
    """Validate everything that can be checked without touching Telegram.

    Returns the history records that would be linked. Raises before any upload if the file
    is not an original of exactly the selected records or the chat could belong to another user.
    """
    if not isinstance(legacy_source, str) or not legacy_source or legacy_source.startswith("telegram:"):
        raise SourceMigrationError("Source must be a legacy file path.")
    path = Path(legacy_source)
    root = Path(settings.data_dir).resolve()
    try:
        inside = path.resolve().is_relative_to(root)
    except OSError:
        inside = False
    if not inside:
        raise SourceMigrationError("Source must be inside the bot data directory.")
    if not await asyncio.to_thread(path.is_file):
        raise SourceMigrationError("Legacy file is missing.")
    records = await db.rows("SELECT id,user_id FROM emojis WHERE source=? ORDER BY id", (legacy_source,))
    if not records:
        raise SourceMigrationError("No history record uses this file as its original.")
    if await db.rows("SELECT 1 FROM emojis WHERE result=? LIMIT 1", (legacy_source,)):
        raise SourceMigrationError("File is a finished result, not an original.")
    if emoji_ids is not None:
        chosen = set(emoji_ids)
        if not chosen:
            raise SourceMigrationError("No records selected.")
        unknown = chosen - {r["id"] for r in records}
        if unknown:
            raise SourceMigrationError(f"Selected records do not use this file: {sorted(unknown)}")
        records = [r for r in records if r["id"] in chosen]
    owners = {r["user_id"] for r in records}
    if await db.rows("SELECT 1 FROM users WHERE id=?", (chat_id,)) and owners != {chat_id}:
        raise SourceMigrationError("The chat belongs to a bot user; use a separate service chat.")
    return records


async def migrate_source(db, bot, settings, *, chat_id, legacy_source, emoji_ids=None,
                         dry_run=True, delete_service_message=False):
    """Upload one legacy original to a service chat and link it to its history records.

    The upload is verified by downloading it back and comparing SHA-256. With
    ``dry_run=True`` (default) nothing is sent and nothing is written. Any failure leaves
    no migration rows; a message already sent is removed on a best-effort basis.
    """
    from aiogram.types import BufferedInputFile

    records = await preflight(db, settings, chat_id=chat_id, legacy_source=legacy_source,
                              emoji_ids=emoji_ids)
    ids = [r["id"] for r in records]
    path = Path(legacy_source)
    digest, size = await asyncio.to_thread(_file_info, path)
    if size > settings.max_file_mb * 1024**2:
        raise SourceMigrationError("File exceeds the configured limit.")
    if HASH_NAME.match(path.stem) and path.stem != digest:
        raise SourceMigrationError("File content does not match its hash name.")
    suffix = legacy_suffix(legacy_source)
    linked = {
        r["emoji_id"]: r for r in await db.rows(
            "SELECT emoji_id,file_id,file_unique_id,send_method,sha256,verified_at FROM emoji_source_media "
            "WHERE legacy_source=? AND bot_id=?", (legacy_source, bot.id))
    }
    done = [i for i in ids if i in linked and linked[i]["verified_at"] and linked[i]["sha256"] == digest]
    reusable = next((r for r in linked.values() if r["verified_at"] and r["sha256"] == digest), None)
    pending = [i for i in ids if i not in done]
    status = "already_migrated" if not pending else "reuse_existing_upload" if reusable else "upload_required"
    info = {"source": legacy_source, "sha256": digest, "size": size, "suffix": suffix,
            "emoji_ids": ids, "user_ids": sorted({r["user_id"] for r in records}),
            "pending_ids": pending, "status": status, "dry_run": dry_run}
    if dry_run or status == "already_migrated":
        return info

    async def roundtrip(file_id):
        buffer = io.BytesIO()
        await bot.download(file_id, destination=buffer)
        return hashlib.sha256(buffer.getvalue()).hexdigest() == digest

    if reusable:
        # Another record of the same original is already migrated: share that upload, never re-send.
        if not await roundtrip(reusable["file_id"]):
            raise SourceMigrationError("Existing uploaded copy no longer matches the original.")
        await link_source(
            db, bot_id=bot.id, legacy_source=legacy_source, file_id=reusable["file_id"],
            file_unique_id=reusable["file_unique_id"], send_method=reusable["send_method"], sha256=digest,
            size=size, suffix=suffix, emoji_ids=ids, verified=True,
        )
        return info | {"status": "reused", "file_id": reusable["file_id"]}
    data = await asyncio.to_thread(path.read_bytes)
    # A document keeps the original bytes; photo/video uploads would be recompressed.
    message = await bot.send_document(
        chat_id=chat_id, document=BufferedInputFile(data, filename=digest[:16] + (suffix or ".bin")),
        disable_notification=True, disable_content_type_detection=True,
    )
    del data
    remote = message.document or getattr(message, "video", None) or getattr(message, "animation", None)
    deleted = False
    try:
        if not await roundtrip(remote.file_id):
            raise SourceMigrationError("Uploaded copy does not match the original.")
        if delete_service_message:
            await bot.delete_message(chat_id=chat_id, message_id=message.message_id)
            deleted = True
            if not await roundtrip(remote.file_id):
                raise SourceMigrationError("file_id stopped working after deleting the service message.")
        await link_source(
            db, bot_id=bot.id, legacy_source=legacy_source, file_id=remote.file_id,
            file_unique_id=remote.file_unique_id, send_method="document", sha256=digest, size=size,
            suffix=suffix, emoji_ids=ids, verified=True,
        )
    except BaseException:
        if not deleted:
            try:
                await bot.delete_message(chat_id=chat_id, message_id=message.message_id)
            except Exception:  # noqa: BLE001,S110 - cleanup is best effort; the original error is raised
                pass
        raise
    return info | {"status": "uploaded", "file_id": remote.file_id}