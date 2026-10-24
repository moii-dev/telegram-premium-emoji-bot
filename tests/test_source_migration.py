import hashlib
import io
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from bot.handlers.extensions import save_video
from config.settings import Settings
from database.repository import Database
from services import source_migration as sm
from services.emoji_service import EmojiService
from services.image_processor import ImageProcessor, Options


def png(color="blue"):
    stream = io.BytesIO()
    Image.new("RGB", (240, 120), color).save(stream, "PNG")
    return stream.getvalue()


class FakeTelegram:
    """Remote storage shared by uploads of originals and of results."""

    def __init__(self):
        self.files = {}
        self.sent = 0
        self.deleted = []
        self.corrupt = False
        self.break_after_delete = False
        self.id = 123
        self.send_document = AsyncMock(side_effect=self._send_document)
        self.delete_message = AsyncMock(side_effect=self._delete_message)
        self.download = AsyncMock(side_effect=self._download)
        self.upload_sticker_file = AsyncMock(side_effect=self._upload_sticker)

    async def _send_document(self, chat_id, document, **kwargs):
        self.sent += 1
        key = f"orig-{self.sent}"
        self.files[key] = document.data
        return SimpleNamespace(
            message_id=self.sent, document=SimpleNamespace(file_id=key, file_unique_id="u-" + key)
        )

    async def _delete_message(self, chat_id, message_id):
        self.deleted.append(message_id)

    async def _download(self, file, destination, **kwargs):
        if self.break_after_delete and self.deleted:
            raise RuntimeError("wrong file_id")
        data = self.files[file]
        destination.write(b"corrupted" if self.corrupt else data)

    async def _upload_sticker(self, user_id, sticker, **kwargs):
        key = f"result-{len(self.files)}"
        self.files[key] = Path(sticker.path).read_bytes()
        return SimpleNamespace(file_id=key, file_unique_id="u-" + key)


@pytest.fixture
def env(db, tmp_path):
    cfg = Settings(_env_file=None, bot_token="123:test", data_dir=tmp_path,
                   min_available_ram_mb=0, min_free_disk_mb=0)
    bot = FakeTelegram()
    service = EmojiService(db, ImageProcessor(None), cfg, bot=bot)
    return SimpleNamespace(db=db, cfg=cfg, bot=bot, service=service, tmp=tmp_path)


def legacy_file(tmp_path, data, suffix=".source", hashed=True):
    folder = tmp_path / "images"
    folder.mkdir(exist_ok=True)
    name = hashlib.sha256(data).hexdigest() if hashed else "source"
    path = folder / (name + suffix)
    path.write_bytes(data)
    return str(path)


async def history(db, uid, source, count=1, result_media=True):
    ids = []
    for index in range(count):
        result = f"/legacy/result-{uid}-{index}.png"
        media = (123, f"result-legacy-{uid}-{index}", f"u-result-legacy-{uid}-{index}") if result_media else None
        ids.append(await db.add_emoji(uid, source, result, {}, media=media))
    return ids


async def snapshot(db, table):
    return await db.rows(f"SELECT * FROM {table} ORDER BY 1,2" if table != "emojis" else "SELECT * FROM emojis ORDER BY id")


async def test_schema_created_and_existing_database_gets_backup(tmp_path):
    path = tmp_path / "old.sqlite3"
    db = Database(path)
    await db.open()
    await db.user(1)
    eid = await db.add_emoji(1, "/old/source", "/old/result", {})
    await db.conn.execute("DROP TABLE emoji_source_media")
    await db.conn.commit()
    await db.close()
    db = Database(path)
    await db.open()
    try:
        assert await db.rows("SELECT * FROM emoji_source_media") == []
        assert (await db.rows("SELECT id FROM emojis"))[0]["id"] == eid
        backups = list(tmp_path.glob("old.sqlite3.pre-source-media-*.bak"))
        assert len(backups) == 1
    finally:
        await db.close()


async def test_plan_groups_shared_original_and_reads_only(env):
    raw = png()
    source = legacy_file(env.tmp, raw)
    ids = await history(env.db, 1, source, 2)
    ids += await history(env.db, 2, source, 1)
    other = legacy_file(env.tmp, png("red"))
    await history(env.db, 1, other)
    await env.db.add_emoji(1, "telegram:native", "/r.png", {})
    await env.db.add_emoji(1, "", "/r2.png", {"pending": 1})
    before = [await snapshot(env.db, t) for t in ("emojis", "emoji_media", "emoji_source_media")]
    groups = {g["source"]: g for g in await sm.plan(env.db, 123)}
    assert set(groups) == {source, other}
    shared = groups[source]
    assert shared["emoji_ids"] == ids and shared["user_ids"] == [1, 2]
    assert shared["name_matches_hash"] and shared["size"] == len(raw) and shared["needs_upload"]
    assert [await snapshot(env.db, t) for t in ("emojis", "emoji_media", "emoji_source_media")] == before
    env.bot.send_document.assert_not_called()


async def test_dry_run_sends_nothing_and_writes_nothing(env):
    source = legacy_file(env.tmp, png())
    await history(env.db, 1, source, 2)
    info = await sm.migrate_source(env.db, env.bot, env.cfg, chat_id=-1, legacy_source=source)
    assert info["dry_run"] is True and info["sha256"] and info["status"] == "upload_required"
    assert info["emoji_ids"] == info["pending_ids"] and info["user_ids"] == [1]
    env.bot.send_document.assert_not_called()
    assert await snapshot(env.db, "emoji_source_media") == []


async def test_migrate_shared_original_links_every_record_and_keeps_results_untouched(env):
    source = legacy_file(env.tmp, png())
    mine = await history(env.db, 1, source, 2)
    theirs = await history(env.db, 2, source, 1)
    unrelated = await history(env.db, 3, legacy_file(env.tmp, png("red")), 1)
    emojis_before = await snapshot(env.db, "emojis")
    media_before = await snapshot(env.db, "emoji_media")
    info = await sm.migrate_source(env.db, env.bot, env.cfg, chat_id=-100, legacy_source=source, dry_run=False)
    assert env.bot.send_document.await_count == 1  # one upload serves all records
    assert info["emoji_ids"] == mine + theirs
    rows = await snapshot(env.db, "emoji_source_media")
    assert [r["emoji_id"] for r in rows] == mine + theirs
    assert {r["file_id"] for r in rows} == {info["file_id"]}
    assert all(r["verified_at"] and r["send_method"] == "document" and r["legacy_source"] == source for r in rows)
    assert unrelated[0] not in {r["emoji_id"] for r in rows}
    # History and the results table are byte-for-byte unchanged.
    assert await snapshot(env.db, "emojis") == emojis_before
    assert await snapshot(env.db, "emoji_media") == media_before
    assert info["file_id"] not in {r["file_id"] for r in await snapshot(env.db, "emoji_media")}
    assert Path(source).is_file()  # nothing deleted
    # Re-running is idempotent and does not upload again for linked rows' data.
    await sm.link_source(env.db, bot_id=123, legacy_source=source, file_id=info["file_id"],
                         file_unique_id="u-" + info["file_id"], send_method="document",
                         sha256=info["sha256"], size=info["size"], verified=True)
    assert len(await snapshot(env.db, "emoji_source_media")) == 3


async def test_record_subset_leaves_other_links_untouched(env):
    source = legacy_file(env.tmp, png())
    first, _second = await history(env.db, 1, source, 2)
    await sm.migrate_source(env.db, env.bot, env.cfg, chat_id=-1, legacy_source=source,
                            dry_run=False, emoji_ids=[first])
    assert [r["emoji_id"] for r in await snapshot(env.db, "emoji_source_media")] == [first]
    group = (await sm.plan(env.db, 123))[0]
    assert group["linked_ids"] == [first] and not group["fully_linked"] and group["needs_upload"]
    assert await sm.deletable_files(env.db, 123) == []  # second record still needs the file
    with pytest.raises(sm.SourceMigrationError):
        await sm.link_source(env.db, bot_id=123, legacy_source=source, file_id="x", file_unique_id="ux",
                             send_method="document", sha256="0", size=1, emoji_ids=[999])


async def test_restore_after_file_removed_and_reedit(env):
    raw = png()
    source = legacy_file(env.tmp, raw)
    first, second = await history(env.db, 1, source, 2)
    info = await sm.migrate_source(env.db, env.bot, env.cfg, chat_id=-1, legacy_source=source, dry_run=False)
    Path(source).unlink()  # simulates the later approved cleanup
    record = await env.db.emoji(1, first)
    assert await env.service.source_bytes(record) == raw
    assert await env.service.source_file_id(record) == info["file_id"]
    await env.service.analyze(record)
    media_before = await snapshot(env.db, "emoji_media")
    eid = await env.service.reprocess(1, second, Options(layout="crop"))
    new = await env.db.emoji(1, eid)
    assert new["source"] == "telegram:" + info["file_id"]
    # The new result is the only addition to emoji_media; no original id leaked in.
    media_after = await snapshot(env.db, "emoji_media")
    added = [r for r in media_after if r not in media_before]
    assert [r["emoji_id"] for r in added] == [eid] and added[0]["file_id"].startswith("result-")
    assert all(r["file_id"] != info["file_id"] for r in media_after)
    assert await env.service.source_bytes(new) == raw  # native path works for the new record
    # The old record is unchanged and still editable.
    assert (await env.db.emoji(1, first))["source"] == source
    await env.service.reprocess(1, first, Options())


async def test_backward_compatibility_paths(env):
    raw = png()
    source = legacy_file(env.tmp, raw)
    (eid,) = await history(env.db, 1, source)
    record = await env.db.emoji(1, eid)
    # Legacy disk path: no network and no mapping needed.
    assert await env.service.source_bytes(record) == raw
    env.bot.download.assert_not_called()
    assert await env.service.source_file_id(record) is None
    # Native reference.
    env.bot.files["native"] = raw
    native = await env.db.emoji(1, await env.db.add_emoji(1, "telegram:native", "/r.png", {}))
    assert await env.service.source_bytes(native) == raw
    assert await env.service.source_file_id(native) == "native"
    # Missing file without a mapping gives the friendly error, as before.
    Path(source).unlink()
    with pytest.raises(ValueError, match="не хранится"):
        await env.service.source_bytes(record)
    with pytest.raises(ValueError):
        await env.service.source_bytes({"source": "", "id": 0})


async def test_unverified_or_foreign_bot_rows_are_not_used(env):
    raw = png()
    source = legacy_file(env.tmp, raw)
    (eid,) = await history(env.db, 1, source)
    env.bot.files["orig"] = raw
    await sm.link_source(env.db, bot_id=123, legacy_source=source, file_id="orig", file_unique_id="uo",
                         send_method="document", sha256=hashlib.sha256(raw).hexdigest(), size=len(raw))
    Path(source).unlink()
    record = await env.db.emoji(1, eid)
    with pytest.raises(ValueError):
        await env.service.source_bytes(record)  # not verified yet
    await env.db.execute("UPDATE emoji_source_media SET verified_at=1")
    assert await env.service.source_bytes(record) == raw
    await env.db.execute("UPDATE emoji_source_media SET bot_id=999")
    with pytest.raises(ValueError):
        await env.service.source_bytes(record)  # file_id belongs to another bot


async def test_hash_mismatch_never_returns_wrong_bytes(env):
    raw = png()
    source = legacy_file(env.tmp, raw)
    (eid,) = await history(env.db, 1, source)
    await sm.migrate_source(env.db, env.bot, env.cfg, chat_id=-1, legacy_source=source, dry_run=False)
    Path(source).unlink()
    env.bot.corrupt = True
    with pytest.raises(ValueError, match="не совпал"):
        await env.service.source_bytes(await env.db.emoji(1, eid))


async def test_failed_verification_links_nothing_and_cleans_service_message(env):
    source = legacy_file(env.tmp, png())
    await history(env.db, 1, source, 2)
    env.bot.corrupt = True
    with pytest.raises(sm.SourceMigrationError, match="does not match"):
        await sm.migrate_source(env.db, env.bot, env.cfg, chat_id=-1, legacy_source=source, dry_run=False)
    assert await snapshot(env.db, "emoji_source_media") == []
    assert env.bot.deleted == [1] and Path(source).is_file()


async def test_service_message_deletion_is_reverified(env):
    source = legacy_file(env.tmp, png())
    await history(env.db, 1, source)
    env.bot.break_after_delete = True
    with pytest.raises(RuntimeError):
        await sm.migrate_source(env.db, env.bot, env.cfg, chat_id=-1, legacy_source=source,
                                dry_run=False, delete_service_message=True)
    assert await snapshot(env.db, "emoji_source_media") == []
    env.bot.break_after_delete = False
    await sm.migrate_source(env.db, env.bot, env.cfg, chat_id=-1, legacy_source=source,
                            dry_run=False, delete_service_message=True)
    assert len(await snapshot(env.db, "emoji_source_media")) == 1


async def test_content_must_match_hash_name(env):
    path = legacy_file(env.tmp, png())
    Path(path).write_bytes(b"tampered")
    await history(env.db, 1, path)
    with pytest.raises(sm.SourceMigrationError, match="hash name"):
        await sm.migrate_source(env.db, env.bot, env.cfg, chat_id=-1, legacy_source=path, dry_run=False)
    env.bot.send_document.assert_not_called()


async def test_result_identifiers_cannot_be_registered_as_originals(env):
    source = legacy_file(env.tmp, png())
    await history(env.db, 1, source)
    media_before = await snapshot(env.db, "emoji_media")
    with pytest.raises(sm.SourceMigrationError, match="finished result"):
        await sm.link_source(env.db, bot_id=123, legacy_source=source, file_id="result-legacy-1-0",
                             file_unique_id="x", send_method="document", sha256="0", size=1)
    with pytest.raises(sm.SourceMigrationError, match="finished result"):
        await sm.link_source(env.db, bot_id=123, legacy_source=source, file_id="y",
                             file_unique_id="u-result-legacy-1-0", send_method="document", sha256="0", size=1)
    assert await snapshot(env.db, "emoji_source_media") == []
    assert await snapshot(env.db, "emoji_media") == media_before


async def test_conflicting_second_original_is_rejected(env):
    source = legacy_file(env.tmp, png())
    await history(env.db, 1, source)
    await sm.link_source(env.db, bot_id=123, legacy_source=source, file_id="a", file_unique_id="ua",
                         send_method="document", sha256="1", size=1)
    with pytest.raises(sm.SourceMigrationError, match="another original"):
        await sm.link_source(env.db, bot_id=123, legacy_source=source, file_id="b", file_unique_id="ub",
                             send_method="document", sha256="1", size=1)


async def test_rollback_removes_only_source_links(env):
    raw = png()
    source = legacy_file(env.tmp, raw)
    a, b = await history(env.db, 1, source, 2)
    emojis_before = await snapshot(env.db, "emojis")
    media_before = await snapshot(env.db, "emoji_media")
    await sm.migrate_source(env.db, env.bot, env.cfg, chat_id=-1, legacy_source=source, dry_run=False)
    assert await sm.rollback(env.db, emoji_ids=[a]) == 1
    assert [r["emoji_id"] for r in await snapshot(env.db, "emoji_source_media")] == [b]
    assert await sm.rollback(env.db, legacy_source=source) == 1
    assert await snapshot(env.db, "emoji_source_media") == []
    assert await snapshot(env.db, "emojis") == emojis_before
    assert await snapshot(env.db, "emoji_media") == media_before
    assert Path(source).read_bytes() == raw
    assert await env.service.source_bytes(await env.db.emoji(1, a)) == raw  # disk fallback works
    with pytest.raises(sm.SourceMigrationError):
        await sm.rollback(env.db)
    # Rolled back and removed file means the honest legacy error, not stale data.
    Path(source).unlink()
    with pytest.raises(ValueError):
        await env.service.source_bytes(await env.db.emoji(1, a))


async def test_deletable_files_requires_every_record_verified(env):
    shared = legacy_file(env.tmp, png())
    single = legacy_file(env.tmp, png("red"))
    untouched = legacy_file(env.tmp, png("green"))
    await history(env.db, 1, shared, 2)
    await history(env.db, 2, single, 1)
    await history(env.db, 3, untouched, 1)
    assert await sm.deletable_files(env.db, 123) == []
    await sm.migrate_source(env.db, env.bot, env.cfg, chat_id=-1, legacy_source=single, dry_run=False)
    await sm.migrate_source(env.db, env.bot, env.cfg, chat_id=-1, legacy_source=shared, dry_run=False,
                            emoji_ids=[1])
    assert [d["file"] for d in await sm.deletable_files(env.db, 123)] == [single]
    await sm.migrate_source(env.db, env.bot, env.cfg, chat_id=-1, legacy_source=shared, dry_run=False)
    assert {d["file"] for d in await sm.deletable_files(env.db, 123)} == {single, shared}
    assert all(Path(p).is_file() for p in (shared, single, untouched))  # listing never deletes


async def test_video_clip_uses_migrated_suffix_and_file_id(env):
    raw = b"fake video bytes"
    source = legacy_file(env.tmp, raw, suffix=".mp4")
    (eid,) = await history(env.db, 1, source, result_media=False)
    info = await sm.migrate_source(env.db, env.bot, env.cfg, chat_id=-1, legacy_source=source, dry_run=False)
    Path(source).unlink()
    record = await env.db.emoji(1, eid)
    assert await env.service.source_suffix(record) == ".mp4"
    assert await env.service.source_file_id(record) == info["file_id"]
    seen = {}

    async def convert(src, target, start, duration):
        seen["suffix"], seen["raw"] = Path(src).suffix, Path(src).read_bytes()
        Path(target).write_bytes(b"webm")
        return target

    video = SimpleNamespace(convert=convert)
    new = await save_video(1, await env.service.source_bytes(record), await env.service.source_suffix(record),
                           env.service, video, 1, 2, source_path=None,
                           source_file_id=await env.service.source_file_id(record))
    assert seen == {"suffix": ".mp4", "raw": raw}
    assert (await env.db.emoji(1, new))["source"] == "telegram:" + info["file_id"]


async def test_source_suffix_prefers_options_and_handles_native_and_legacy_names(env):
    raw = b"x"
    mp4 = legacy_file(env.tmp, raw, suffix=".mp4")
    gif = await env.db.add_emoji(1, "telegram:abc", "/r.webm", {"source_suffix": ".gif"})
    native = await env.db.add_emoji(1, "telegram:abc", "/r.webm", {})
    legacy = await env.db.add_emoji(1, mp4, "/r.webm", {})
    assert await env.service.source_suffix(await env.db.emoji(1, gif)) == ".gif"
    assert await env.service.source_suffix(await env.db.emoji(1, native)) == ""
    assert await env.service.source_suffix(await env.db.emoji(1, legacy)) == ".mp4"


async def test_emoji_media_still_only_results_after_normal_creation(env):
    raw = png()
    eid = await env.service.create(1, raw, Options(), source_file_id="native-original")
    media = await snapshot(env.db, "emoji_media")
    assert [r["emoji_id"] for r in media] == [eid] and media[0]["file_id"].startswith("result-")
    assert await snapshot(env.db, "emoji_source_media") == []
    cols = [r["name"] for r in await env.db.rows("SELECT name FROM pragma_table_info('emoji_media')")]
    assert cols == ["emoji_id", "bot_id", "file_id", "file_unique_id"]
    assert json.loads((await env.db.emoji(1, eid))["options"]) is not None


async def test_completing_a_partial_migration_reuses_the_existing_upload(env):
    source = legacy_file(env.tmp, png())
    first, _second = await history(env.db, 1, source, 2)
    one = await sm.migrate_source(env.db, env.bot, env.cfg, chat_id=-1, legacy_source=source,
                                  dry_run=False, emoji_ids=[first])
    two = await sm.migrate_source(env.db, env.bot, env.cfg, chat_id=-1, legacy_source=source, dry_run=False)
    assert env.bot.send_document.await_count == 1
    assert two["status"] == "reused" and two["file_id"] == one["file_id"]
    assert {r["file_id"] for r in await snapshot(env.db, "emoji_source_media")} == {one["file_id"]}
    assert (await sm.plan(env.db, 123))[0]["fully_linked"]


async def test_rerun_of_migrated_file_makes_no_telegram_calls(env):
    source = legacy_file(env.tmp, png())
    await history(env.db, 1, source, 2)
    first = await sm.migrate_source(env.db, env.bot, env.cfg, chat_id=-1, legacy_source=source, dry_run=False)
    assert first["status"] == "uploaded"
    env.bot.send_document.reset_mock()
    env.bot.download.reset_mock()
    again = await sm.migrate_source(env.db, env.bot, env.cfg, chat_id=-1, legacy_source=source, dry_run=False)
    assert again["status"] == "already_migrated" and again["pending_ids"] == []
    env.bot.send_document.assert_not_called()
    env.bot.download.assert_not_called()
    assert len(await snapshot(env.db, "emoji_source_media")) == 2


async def test_ownership_is_checked_before_any_upload(env, tmp_path_factory):
    source = legacy_file(env.tmp, png())
    other = legacy_file(env.tmp, png("red"))
    mine, _ = await history(env.db, 1, source, 2)
    (theirs,) = await history(env.db, 2, other, 1)
    outside = tmp_path_factory.mktemp("outside") / "a.source"
    outside.write_bytes(b"data")
    cases = [
        {"legacy_source": source, "emoji_ids": [theirs], "match": "do not use this file"},
        {"legacy_source": source, "emoji_ids": [mine, 9999], "match": "do not use this file"},
        {"legacy_source": source, "emoji_ids": [], "match": "No records selected"},
        {"legacy_source": str(outside), "match": "inside the bot data directory"},
        {"legacy_source": str(env.tmp / "images" / "missing.source"), "match": "missing"},
        {"legacy_source": legacy_file(env.tmp, png("green")), "match": "No history record"},
        {"legacy_source": "telegram:abc", "match": "legacy file path"},
        {"legacy_source": "", "match": "legacy file path"},
    ]
    for case in cases:
        match = case.pop("match")
        with pytest.raises(sm.SourceMigrationError, match=match):
            await sm.migrate_source(env.db, env.bot, env.cfg, chat_id=-1, dry_run=False, **case)
    env.bot.send_document.assert_not_called()
    assert await snapshot(env.db, "emoji_source_media") == []


async def test_result_file_is_not_accepted_as_original(env):
    result = legacy_file(env.tmp, png("red"))
    await env.db.add_emoji(1, "/some/source", result, {})
    await env.db.add_emoji(1, result, "/another/result", {})
    with pytest.raises(sm.SourceMigrationError, match="finished result"):
        await sm.migrate_source(env.db, env.bot, env.cfg, chat_id=-1, legacy_source=result, dry_run=False)
    env.bot.send_document.assert_not_called()


async def test_service_chat_must_not_be_another_users_chat(env):
    source = legacy_file(env.tmp, png())
    await history(env.db, 1, source, 1)
    await env.db.user(2)
    with pytest.raises(sm.SourceMigrationError, match="separate service chat"):
        await sm.migrate_source(env.db, env.bot, env.cfg, chat_id=2, legacy_source=source, dry_run=False)
    env.bot.send_document.assert_not_called()
    # The owner's own chat and an unknown service chat are allowed.
    info = await sm.migrate_source(env.db, env.bot, env.cfg, chat_id=1, legacy_source=source, dry_run=False)
    assert info["status"] == "uploaded"


async def test_failure_while_linking_leaves_no_rows_and_removes_service_message(env, monkeypatch):
    source = legacy_file(env.tmp, png())
    await history(env.db, 1, source, 2)

    async def broken(*args, **kwargs):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(sm, "link_source", broken)
    with pytest.raises(RuntimeError):
        await sm.migrate_source(env.db, env.bot, env.cfg, chat_id=-1, legacy_source=source, dry_run=False)
    assert await snapshot(env.db, "emoji_source_media") == []
    assert env.bot.deleted == [1]


async def test_send_failure_creates_nothing(env):
    source = legacy_file(env.tmp, png())
    await history(env.db, 1, source, 1)
    env.bot.send_document.side_effect = RuntimeError("network")
    with pytest.raises(RuntimeError):
        await sm.migrate_source(env.db, env.bot, env.cfg, chat_id=-1, legacy_source=source, dry_run=False)
    assert await snapshot(env.db, "emoji_source_media") == []