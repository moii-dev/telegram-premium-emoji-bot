"""Pack-first UX: real SQLite, media converters and simulated Telegram confirmations."""

import asyncio
import gzip
import hashlib
import io
import json
import os
import shutil
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import SimpleEventIsolation
from aiogram.types import Chat, File, Message, MessageEntity, PhotoSize, Sticker, StickerSet, Update, User
from PIL import Image

from bot.handlers import workspace as ux
from bot.middleware import AdmissionMiddleware, AlbumMiddleware
from bot.queue import MutationFence, QueueFSM, QueueMiddleware, QueueUI
from bot.states import Flow
from bot.states.storage import SQLiteStorage
from config.settings import Settings
from services.batch_processor import BatchProcessor
from services.emoji_service import EmojiService
from services.image_processor import ImageProcessor
from services.pack_workspace import PackWorkspace, custom_ids
from services.sticker_converter import StickerConverter
from services.sticker_pack_importer import StickerPackImporter
from services.sticker_service import StickerService
from services.task_queue import TaskQueueManager
from services.video_emoji import VideoEmoji


def image(color="blue"):
    buffer = io.BytesIO()
    Image.new("RGB", (180, 90), color).save(buffer, "PNG")
    return buffer.getvalue()


def message(n=1, **fields):
    return Message(
        message_id=n,
        date=datetime.now(UTC),
        chat=Chat(id=1, type="private"),
        from_user=User(id=1, is_bot=False, first_name="Test"),
        **fields,
    )


def photo(n=1, **fields):
    return message(
        n,
        photo=[
            PhotoSize(file_id=f"photo{n}", file_unique_id=f"photo{n}", width=180, height=90, file_size=500)
        ],
        **fields,
    )


@pytest_asyncio.fixture
async def app(db, tmp_path):
    bot = Bot("123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijk")
    bot.session.middleware(MutationFence())
    ff = Path(".tools/ffmpeg/ffmpeg-9.0.2-essentials_build/bin").resolve()
    settings = Settings(
        _env_file=None,
        bot_token=bot.token,
        data_dir=tmp_path,
        ffmpeg_path=os.getenv("TEST_FFMPEG") or shutil.which("ffmpeg") or str(ff / "ffmpeg.exe"),
        ffprobe_path=os.getenv("TEST_FFPROBE") or shutil.which("ffprobe") or str(ff / "ffprobe.exe"),
        min_available_ram_mb=0,
        min_free_disk_mb=0,
    )
    remote, uploads, files, calls = {}, {}, {}, []
    fail = {"add": False, "delete": None}
    sequence = 1000

    def sticker(fid):
        return Sticker(
            file_id=fid,
            file_unique_id=fid,
            type="custom_emoji",
            width=100,
            height=100,
            is_animated=False,
            is_video=False,
            custom_emoji_id=str(int(hashlib.sha256(fid.encode()).hexdigest()[:12], 16)),
        )

    async def request(_bot, method, **kwargs):
        nonlocal sequence
        calls.append(method)
        api = method.__api_method__
        if api == "uploadStickerFile":
            raw = Path(method.sticker.path).read_bytes()
            fid = hashlib.sha256(raw).hexdigest()
            uploads[fid] = raw
            return File(file_id=fid, file_unique_id=fid)
        if api == "getStickerSet":
            if method.name not in remote:
                raise TelegramBadRequest(method=method, message="STICKERSET_INVALID")
            return remote[method.name]
        if api == "createNewStickerSet":
            remote[method.name] = StickerSet(
                name=method.name,
                title=method.title,
                sticker_type="custom_emoji",
                stickers=[sticker(s.sticker) for s in method.stickers],
            )
            return True
        if api == "addStickerToSet":
            if fail["add"]:
                raise TelegramBadRequest(method=method, message="STICKER_INVALID")
            live = remote[method.name]
            if not any(s.file_id == method.sticker.sticker for s in live.stickers):
                live.stickers.append(sticker(method.sticker.sticker))
            return True
        if api == "deleteStickerFromSet":
            if fail["delete"] == method.sticker:
                raise TelegramBadRequest(method=method, message="STICKER_INVALID")
            for live in remote.values():
                live.stickers[:] = [s for s in live.stickers if s.file_id != method.sticker]
            return True
        if api == "deleteStickerSet":
            del remote[method.name]
            return True
        if api == "getCustomEmojiStickers":
            return [
                s
                for live in remote.values()
                for s in live.stickers
                if s.custom_emoji_id in method.custom_emoji_ids
            ]
        if api == "sendMessage":
            sequence += 1
            return message(sequence).as_(bot)
        return True

    async def download(file, destination, **kwargs):
        fid = file if isinstance(file, str) else file.file_id
        destination.write(files.get(fid, uploads.get(fid, image())))

    bot.session.make_request = AsyncMock(side_effect=request)
    bot.download = AsyncMock(side_effect=download)
    stickers = StickerService(bot, db, "CreatePremiumEmojiBot")
    workspace = PackWorkspace(stickers)
    emojis = EmojiService(db, ImageProcessor(None), settings, bot)
    video = VideoEmoji(settings)
    batch = BatchProcessor(bot, db, StickerConverter(emojis.processor, video), settings, stickers.username)
    batch.workspace = workspace
    importer = StickerPackImporter(bot, db, batch)
    state = FSMContext(SQLiteStorage(db), StorageKey(bot_id=bot.id, chat_id=1, user_id=1))
    result = SimpleNamespace(
        bot=bot,
        db=db,
        settings=settings,
        stickers=stickers,
        workspace=workspace,
        emojis=emojis,
        video=video,
        batch=batch,
        importer=importer,
        state=state,
        remote=remote,
        files=files,
        calls=calls,
        fail=fail,
        sticker=sticker,
    )
    yield result
    await workspace.close()
    await bot.session.close()


async def begin(app, pid=None):
    sid = await app.workspace.begin(1, 1, 99, "Мои реакции", pid)
    await app.state.set_state(Flow.add)
    await app.state.set_data({"session_id": sid})
    return sid


async def upload(app, msg, album=None):
    await ux.upload(
        msg.as_(app.bot),
        app.state,
        app.workspace,
        app.emojis,
        app.settings,
        app.bot,
        app.video,
        app.batch,
        album_messages=album,
    )


async def contents(app, sid):
    session = await app.workspace.session(1, sid)
    return await app.stickers.get(1, session["pack_id"])


async def test_first_pack_title_then_first_photo_without_default(app):
    await ux.title(message(text="Котики").as_(app.bot), app.state, app.workspace, app.stickers)
    assert await app.db.packs(1, app.bot.id) == []
    assert await app.state.get_state() == Flow.add.state
    sid = (await app.state.get_data())["session_id"]
    await upload(app, photo())
    pack, live = await contents(app, sid)
    assert len(live.stickers) == 1
    assert pack["name"].lower().endswith("_by_createpremiumemojibot")
    assert "Котики" in live.title
    assert not await app.db.rows("SELECT * FROM default_packs")
    with Image.open((await app.db.history(1))[0]["result"]) as result:
        assert result.size == (100, 100)
        assert result.getpixel((0, 0))[3] == 0  # Preserves aspect ratio with transparent padding.
        assert result.getpixel((50, 50))[3] == 255


async def test_invalid_title_creates_nothing(app):
    for value in ("   ", "a" * 70):
        with pytest.raises(ValueError):
            await ux.title(message(text=value).as_(app.bot), app.state, app.workspace, app.stickers)
    assert not await app.db.packs(1, app.bot.id)


async def test_album_multiple_messages_and_redelivery(app):
    sid = await begin(app)
    app.files.update({f"photo{n}": image(color) for n, color in enumerate(["red", "green", "blue"], 1)})
    album = [photo(1, media_group_id="album"), photo(2, media_group_id="album")]
    await upload(app, album[0], album)
    await upload(app, photo(3))
    await upload(app, album[0], album)
    _, live = await contents(app, sid)
    assert len(live.stickers) == 3
    assert len(await app.db.history(1)) == 3
    assert len(await app.db.rows('SELECT * FROM pack_inputs WHERE status="done"')) == 3


@pytest.mark.parametrize("kind", ["static", "animated", "video"])
async def test_regular_sticker_converters_and_multiple_stickers(app, kind):
    sid = await begin(app)
    raw = image()
    if kind == "animated":
        raw = gzip.compress(
            json.dumps(
                {
                    "v": "5.7",
                    "w": 512,
                    "h": 512,
                    "fr": 60,
                    "ip": 0,
                    "op": 120,
                    "layers": [{"ty": 4, "ind": 1, "ip": 0, "op": 120, "ks": {}, "shapes": []}],
                }
            ).encode()
        )
    if kind == "video":
        target = app.settings.data_dir / "sticker.webm"
        await app.video.command(
            app.settings.ffmpeg_path,
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=160x90:rate=15",
            "-t",
            "1",
            "-c:v",
            "libvpx-vp9",
            target,
        )
        raw = target.read_bytes()
    app.files["s"] = raw
    sticker = Sticker(
        file_id="s",
        file_unique_id="s",
        type="regular",
        width=512,
        height=512,
        is_animated=kind == "animated",
        is_video=kind == "video",
        file_size=len(raw),
    )
    await upload(app, message(1, sticker=sticker))
    _, live = await contents(app, sid)
    assert len(live.stickers) == 1
    uploads = [c for c in app.calls if c.__api_method__ == "uploadStickerFile"]
    assert uploads[-1].sticker_format == kind
    record = (await app.db.history(1))[0]
    assert Path(record["result"]).is_file()
    assert record["source"] == "telegram:s"
    if kind == "static":
        app.files["other"] = image("red")
        await upload(app, message(2, sticker=sticker.model_copy(update={"file_id": "other"})))
        assert len((await contents(app, sid))[1].stickers) == 2


@pytest.mark.parametrize("suffix", ["gif", "mp4", "webm"])
async def test_add_animation_and_video(app, suffix):
    from aiogram.types import Animation, Video

    sid = await begin(app)
    target = app.settings.data_dir / ("source." + suffix)
    args = [
        app.settings.ffmpeg_path,
        "-v",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        "testsrc2=size=160x90:rate=15",
        "-t",
        "1",
    ]
    if suffix == "webm":
        args += ["-c:v", "libvpx-vp9"]
    await app.video.command(*args, target)
    app.files["v"] = target.read_bytes()
    fields = {
        "file_id": "v",
        "file_unique_id": "v",
        "file_size": target.stat().st_size,
        "width": 160,
        "height": 90,
        "duration": 1,
        "file_name": target.name,
    }
    msg = message(animation=Animation(**fields)) if suffix == "gif" else message(video=Video(**fields))
    await upload(app, msg)
    assert len((await contents(app, sid))[1].stickers) == 1
    assert Path((await app.db.history(1))[0]["result"]).suffix == ".webm"


async def test_partial_error_and_api_confirmation(app):
    sid = await begin(app)
    await upload(app, photo())
    app.fail["add"] = True
    app.files["photo2"] = image("red")
    await upload(app, photo(2))
    items = await app.db.rows("SELECT status,error FROM pack_inputs ORDER BY input_key")
    assert [i["status"] for i in items] == ["done", "error"]
    assert "Подтверждено 0" in items[1]["error"]
    assert len((await contents(app, sid))[1].stickers) == 1
    assert "Ошибки / отменены: 1" in [c for c in app.calls if c.__api_method__ == "editMessageText"][-1].text


async def test_custom_emoji_import_uses_source_not_direct_file_id(app):
    sid = await begin(app)
    await upload(app, photo())
    _, original = await contents(app, sid)
    eid = original.stickers[0].custom_emoji_id
    second = await begin(app)
    msg = message(
        2, text="🙂", entities=[MessageEntity(type="custom_emoji", offset=0, length=2, custom_emoji_id=eid)]
    )
    await upload(app, msg)
    assert len((await contents(app, second))[1].stickers) == 1
    assert any(c.__api_method__ == "getCustomEmojiStickers" for c in app.calls)
    assert len(await app.db.history(1)) == 2


async def test_custom_emoji_unavailable_is_error(app):
    sid = await begin(app)
    msg = message(
        text="🙂",
        entities=[MessageEntity(type="custom_emoji", offset=0, length=2, custom_emoji_id="missing")],
    )
    await upload(app, msg)
    assert (await app.workspace.session(1, sid))["pack_id"] is None
    assert (await app.db.rows("SELECT status,error FROM pack_inputs"))[0]["status"] == "error"


async def test_import_into_selected_pack_preserves_checkpoints(app):
    sid = await begin(app)
    await upload(app, photo())
    source = StickerSet(
        name="cats",
        title="Cats",
        sticker_type="regular",
        stickers=[
            app.sticker("red").model_copy(update={"type": "regular", "custom_emoji_id": None, "emoji": "🙂"}),
            app.sticker("green").model_copy(
                update={"type": "regular", "custom_emoji_id": None, "emoji": "🙂"}
            ),
        ],
    )
    app.remote["cats"] = source
    app.files.update(red=image("red"), green=image("green"))
    jid = await app.importer.enqueue(
        1, "cats", 1, 1, permission=True, title="Мои реакции", target_session=sid
    )
    await app.db.execute("UPDATE import_jobs SET status='running' WHERE id=?", (jid,))
    job = (await app.db.rows("SELECT * FROM import_jobs WHERE id=?", (jid,)))[0]
    await app.batch.run(job)
    assert len((await contents(app, sid))[1].stickers) == 3
    assert len(await app.db.packs(1, app.bot.id)) == 1
    assert all(
        i["status"] == "done"
        for i in json.loads((await app.db.rows("SELECT payload FROM import_jobs"))[0]["payload"])["items"]
    )
    assert (
        await app.importer.enqueue(1, "cats", 1, 1, permission=True, title="Мои реакции", target_session=sid)
        == jid
    )


async def operation(app, pid, selected):
    return await app.db.execute(
        "INSERT INTO pack_deletions(user_id,bot_id,pack_id,selected) VALUES (?,?,?,?)",
        (1, app.bot.id, pid, json.dumps(selected)),
    )


async def populated(app):
    sid = await begin(app)
    for n, color in enumerate(["red", "green", "blue"], 1):
        app.files[f"photo{n}"] = image(color)
        await upload(app, photo(n))
    return await contents(app, sid)


async def test_mass_delete_deduplicates_and_filters_foreign_entities(app):
    pack, live = await populated(app)
    ids = [s.custom_emoji_id for s in live.stickers]
    oid = await operation(app, pack["id"], [ids[0], ids[1], ids[0], "foreign"])
    pid, results = await app.workspace.delete_many(1, oid)
    assert sum(v == "Удалён" for v in results.values()) == 2
    assert results["foreign"] == "Уже отсутствует"
    assert len((await app.stickers.get(1, pid))[1].stickers) == 1
    count = len([c for c in app.calls if c.__api_method__ == "deleteStickerFromSet"])
    await app.workspace.delete_many(1, oid)
    assert len([c for c in app.calls if c.__api_method__ == "deleteStickerFromSet"]) == count
    assert len(await app.db.history(1)) == 3


async def test_clear_preserves_last_and_never_deletes_set(app):
    pack, live = await populated(app)
    oid = await operation(app, pack["id"], [s.custom_emoji_id for s in live.stickers])
    _, results = await app.workspace.delete_many(1, oid)
    assert sum(v == "Удалён" for v in results.values()) == 2
    assert any("Последний" in r for r in results.values())
    assert not any(c.__api_method__ == "deleteStickerSet" for c in app.calls)
    assert len(await app.db.packs(1, app.bot.id)) == 1


async def test_delete_partial_error_permissions_and_cancel(app):
    pack, live = await populated(app)
    app.fail["delete"] = live.stickers[0].file_id
    oid = await operation(app, pack["id"], [s.custom_emoji_id for s in live.stickers[:2]])
    with pytest.raises(ValueError):
        await app.workspace.delete_many(2, oid)
    _, result = await app.workspace.delete_many(1, oid)
    assert sum(v == "Удалён" for v in result.values()) == 1
    assert "STICKER_INVALID" in result.values()
    cancelled = await operation(app, pack["id"], [live.stickers[0].custom_emoji_id])
    await app.db.execute("UPDATE pack_deletions SET status='cancelled' WHERE id=?", (cancelled,))
    with pytest.raises(ValueError, match="отменено"):
        await app.workspace.delete_many(1, cancelled)


async def test_entity_selection_accumulates_and_survives_fsm_restore(app):
    pack, live = await populated(app)
    oid = await operation(app, pack["id"], [])
    await app.state.set_state(Flow.delete)
    await app.state.set_data({"delete_id": oid, "delete_message": 99})
    ids = [s.custom_emoji_id for s in live.stickers]
    app.state = FSMContext(SQLiteStorage(app.db), app.state.key)
    for n, selected in enumerate([[ids[0], ids[1]], [ids[1], "foreign"]], 10):
        msg = message(
            n,
            text="🙂" * len(selected),
            entities=[
                MessageEntity(type="custom_emoji", offset=i * 2, length=2, custom_emoji_id=e)
                for i, e in enumerate(selected)
            ],
        )
        await ux.select_delete(msg, app.state, app.workspace, app.stickers)
    stored = (await app.db.rows("SELECT selected FROM pack_deletions WHERE id=?", (oid,)))[0]
    assert json.loads(stored["selected"]) == [ids[0], ids[1], "foreign"]
    assert "Найдено в наборе: 2" in app.calls[-1].text
    assert custom_ids(
        message(
            caption="🙂",
            caption_entities=[MessageEntity(type="custom_emoji", offset=0, length=2, custom_emoji_id=ids[0])],
        )
    ) == [ids[0]]


async def test_queue_snapshot_10_photos_no_default_and_cancel(app):
    sid = await begin(app)
    queue = TaskQueueManager(app.db, app.settings, app.bot.id, QueueUI(app.bot, workspace=app.workspace))
    await queue.initialize()
    dp = Dispatcher(
        storage=SQLiteStorage(app.db),
        events_isolation=SimpleEventIsolation(),
        disable_fsm=True,
        db=app.db,
        workspace=app.workspace,
        emojis=app.emojis,
        settings=app.settings,
        video_emoji=app.video,
        batch_processor=app.batch,
    )
    dp.update.outer_middleware(AdmissionMiddleware(100))
    dp.update.outer_middleware(AlbumMiddleware(0.01))
    dp.update.outer_middleware(QueueFSM(dp.fsm))
    dp.update.outer_middleware(QueueMiddleware(queue, dp, app.bot))
    router = Router()
    router.message.register(ux.upload, Flow.add, F.photo)
    dp.include_router(router)
    try:
        for n in range(10, 20):
            app.files[f"photo{n}"] = image((n * 10, 50, 80))
            update = Update(update_id=n, message=photo(n))
            await dp.feed_update(app.bot, update)
            await dp.feed_update(app.bot, update)
        assert len(await queue.pending()) == 10
        assert len(await app.db.rows("SELECT * FROM pack_inputs")) == 10
        # Menu navigation does not change the submission-time explicit destination.
        await app.state.clear()
        while await queue.pending():
            await queue.tick()
            await asyncio.gather(*(t for _, t in list(queue.running.values())))
        assert len((await contents(app, sid))[1].stickers) == 10
        assert len(await app.db.history(1)) == 10
        assert not await app.db.rows("SELECT * FROM default_packs")
        # Terminal task scrubbing must still allow cancellation/error progress by task ID.
        rows = await app.db.rows("SELECT * FROM processing_tasks")
        assert all(json.loads(r["payload"]) == {"_storage_policy": 2} for r in rows)
    finally:
        await queue.close()
        await dp.fsm.events_isolation.close()


async def test_cancelled_session_rejects_queued_upload_and_foreign_pack(app):
    sid = await begin(app)
    await app.db.execute("UPDATE pack_sessions SET cancelled=1 WHERE id=?", (sid,))
    with pytest.raises(ValueError, match="отменено"):
        await upload(app, photo())
    await app.db.save_pack(2, "other", "Other", app.bot.id)
    pid = (await app.db.packs(2, app.bot.id))[0]["id"]
    with pytest.raises(ValueError):
        await begin(app, pid)
    assert not await app.db.history(1)


async def test_new_session_recovers_first_creation_before_session_checkpoint(app):
    sid = await begin(app)
    await upload(app, photo())
    first, _ = await contents(app, sid)
    await app.db.execute("UPDATE pack_sessions SET pack_id=NULL WHERE id=?", (sid,))
    app.files["photo2"] = image("green")
    await upload(app, photo(2))
    restored, live = await contents(app, sid)
    assert restored["id"] == first["id"]
    assert len(live.stickers) == 2
    assert len(await app.db.packs(1, app.bot.id)) == 1


async def test_duplicate_content_is_reported_as_existing(app):
    sid = await begin(app)
    await upload(app, photo(1))
    await upload(app, photo(2))
    assert len((await contents(app, sid))[1].stickers) == 1
    assert [r["status"] for r in await app.db.rows("SELECT status FROM pack_inputs ORDER BY input_key")] == [
        "done",
        "existing",
    ]
    text = [c.text for c in app.calls if c.__api_method__ == "editMessageText"][-1]
    assert "Добавлено: 1" in text and "Уже в наборе: 1" in text


async def test_cancel_button_cancels_pending_queue_items_after_payload_scrub(app):
    from aiogram.types import CallbackQuery

    sid = await begin(app)
    queue = TaskQueueManager(app.db, app.settings, app.bot.id, QueueUI(app.bot, workspace=app.workspace))
    await queue.initialize()
    row, _ = await queue.enqueue(1, 1, "PHOTO", {}, "pending")
    await app.workspace.admit(1, sid, [photo()], row["id"])
    call = CallbackQuery(
        id="stop",
        from_user=message().from_user,
        chat_instance="test",
        message=message(99),
        data=f"stopadd:{sid}",
    ).as_(app.bot)
    await ux.stop_add(call, app.state, app.workspace, queue)
    assert (await queue.get(row["id"]))["status"] == "CANCELLED"
    assert (await app.db.rows("SELECT status FROM pack_inputs"))[0]["status"] == "error"
    assert await app.state.get_state() is None
    assert not await app.db.packs(1, app.bot.id)


async def test_import_first_pack_and_recovery_uses_same_session_name(app):
    sid = await begin(app)
    source = app.sticker("red").model_copy(update={"type": "regular", "custom_emoji_id": None, "emoji": "🙂"})
    app.remote["cats"] = StickerSet(name="cats", title="Cats", sticker_type="regular", stickers=[source])
    app.files["red"] = image("red")
    jid = await app.importer.enqueue(
        1, "cats", 1, 99, permission=True, title="Мои реакции", target_session=sid
    )
    await app.db.execute("UPDATE import_jobs SET status='running' WHERE id=?", (jid,))
    job = (await app.db.rows("SELECT * FROM import_jobs WHERE id=?", (jid,)))[0]
    await app.batch.run(job)
    first, live = await contents(app, sid)
    assert len(live.stickers) == 1
    # Simulate losing only the session-link checkpoint, then receiving the next file.
    await app.db.execute("UPDATE pack_sessions SET pack_id=NULL WHERE id=?", (sid,))
    await upload(app, photo())
    pack, live = await contents(app, sid)
    assert pack["id"] == first["id"] and len(live.stickers) == 2
    assert len(await app.db.packs(1, app.bot.id)) == 1


async def test_real_routers_title_source_stale_buttons_and_commands(app):
    from aiogram.filters import Command
    from aiogram.types import CallbackQuery

    from bot.handlers.main import start

    dp = Dispatcher(
        storage=SQLiteStorage(app.db),
        events_isolation=SimpleEventIsolation(),
        workspace=app.workspace,
        stickers=app.stickers,
    )
    dp.include_router(ux.router)
    commands = Router()
    commands.message.register(start, Command("start", "cancel"))
    dp.include_router(commands)
    number = 100

    async def click(data):
        nonlocal number
        number += 1
        await dp.feed_update(
            app.bot,
            Update(
                update_id=number,
                callback_query=CallbackQuery(
                    id=str(number),
                    from_user=message().from_user,
                    chat_instance="t",
                    message=message(99),
                    data=data,
                ),
            ),
        )

    try:
        await click("newpack")
        assert await app.state.get_state() == Flow.new_title.state
        await dp.feed_update(app.bot, Update(update_id=200, message=photo(200)))
        assert not await app.db.history(1)
        assert "Сначала введите название" in app.calls[-1].text
        await dp.feed_update(app.bot, Update(update_id=201, message=message(201, text="/cancel")))
        assert await app.state.get_state() is None
        await click("newpack")
        await dp.feed_update(app.bot, Update(update_id=202, message=message(202, text="Котики")))
        assert await app.state.get_state() == Flow.add.state
        sid = (await app.state.get_data())["session_id"]
        await click(f"source:{sid}:photo")
        assert "альбом" in app.calls[-1].text
        await click(f"togglebg:{sid}")
        assert (await app.state.get_data())["remove_bg"] is True
        await dp.feed_update(app.bot, Update(update_id=203, message=message(203, text="/start")))
        assert await app.state.get_state() is None
        await app.db.execute("UPDATE pack_sessions SET cancelled=1 WHERE id=?", (sid,))
        with pytest.raises(ValueError, match="отменено"):
            await click(f"source:{sid}:photo")
    finally:
        await dp.fsm.events_isolation.close()


async def test_image_document_with_generic_mime(app):
    from aiogram.types import Document

    sid = await begin(app)
    msg = message(
        document=Document(
            file_id="file",
            file_unique_id="file",
            file_name="photo.png",
            mime_type="application/octet-stream",
            file_size=500,
        )
    )
    await upload(app, msg)
    assert len((await contents(app, sid))[1].stickers) == 1


async def test_delete_queue_freezes_selection_and_cancel_prevents_mutation(app):
    from aiogram.types import CallbackQuery

    pack, live = await populated(app)
    oid = await operation(app, pack["id"], [live.stickers[0].custom_emoji_id])
    queue = TaskQueueManager(app.db, app.settings, app.bot.id, QueueUI(app.bot, workspace=app.workspace))
    await queue.initialize()
    dp = Dispatcher(
        storage=SQLiteStorage(app.db),
        events_isolation=SimpleEventIsolation(),
        disable_fsm=True,
        workspace=app.workspace,
        stickers=app.stickers,
        task_queue=queue,
    )
    dp.update.outer_middleware(QueueFSM(dp.fsm))
    dp.update.outer_middleware(QueueMiddleware(queue, dp, app.bot))
    router = Router()
    router.callback_query.register(ux.bulk_delete, F.data.startswith("bulkdelete:"))
    dp.include_router(router)
    call = CallbackQuery(
        id="delete",
        from_user=message().from_user,
        chat_instance="t",
        message=message(99),
        data=f"bulkdelete:{oid}",
    ).as_(app.bot)
    try:
        await dp.feed_update(app.bot, Update(update_id=100, callback_query=call))
        op = (await app.db.rows("SELECT * FROM pack_deletions WHERE id=?", (oid,)))[0]
        assert op["status"] == "queued"
        row = (await queue.pending())[0]
        assert row["task_type"] == "PACK_EDIT"
        cancel = call.model_copy(
            update={"data": f"canceldelete:{oid}:{pack['id']}", "message": call.message.as_(app.bot)}
        )
        await ux.cancel_delete(cancel, app.state, app.workspace, app.stickers, queue)
        assert (await queue.get(row["id"]))["status"] == "CANCELLED"
        assert len((await app.stickers.get(1, pack["id"]))[1].stickers) == 3
        assert not any(c.__api_method__ == "deleteStickerFromSet" for c in app.calls)
    finally:
        await queue.close()
        await dp.fsm.events_isolation.close()


async def test_new_pack_retires_title_prompt_and_validation_warning(app):
    from aiogram.types import CallbackQuery

    from bot.chat_ui import ChatUI

    ui = ChatUI(app.db, app.bot)
    call = CallbackQuery(
        id="new",
        from_user=message().from_user,
        chat_instance="t",
        message=message(99).as_(app.bot),
        data="newpack",
    ).as_(app.bot)
    await ux.new_pack(call, app.state, ui)
    await ux.title_required(photo(1).as_(app.bot), ui)
    await ux.title_required(photo(2).as_(app.bot), ui)
    await ux.title(message(3, text="Cats").as_(app.bot), app.state, app.workspace, app.stickers, ui)
    deleted = [c.message_id for c in app.calls if c.__api_method__ == "deleteMessage"]
    assert 99 in deleted
    assert len(deleted) == 2  # One prompt and one reused validation message.
    assert not set(deleted) & {1, 2, 3}
    assert not await app.db.rows("SELECT * FROM chat_screens WHERE role='warning'")


async def test_rename_replaces_prompt_with_updated_pack_card(app):
    from aiogram.types import CallbackQuery

    from bot.chat_ui import ChatUI
    from bot.handlers.main import rename, rename_title

    pack, _ = await populated(app)
    ui = ChatUI(app.db, app.bot)
    call = CallbackQuery(
        id="rename",
        from_user=message().from_user,
        chat_instance="t",
        message=message(99).as_(app.bot),
        data=f"rename:{pack['id']}",
    ).as_(app.bot)

    # Simulate the Telegram title mutation used by the real service.
    async def change_title(uid, pid, title):
        app.remote[pack["name"]] = app.remote[pack["name"]].model_copy(update={"title": title})

    app.stickers.rename = AsyncMock(side_effect=change_title)
    await rename(call, app.state, app.db, app.bot, ui)
    await rename_title(message(2, text="New title").as_(app.bot), app.state, app.stickers, ui)
    sent = [c for c in app.calls if c.__api_method__ == "sendMessage"][-1]
    assert "New title" in sent.text
    assert any(
        b.callback_data == f"beginadd:{pack['id']}" for row in sent.reply_markup.inline_keyboard for b in row
    )
    assert 99 in [c.message_id for c in app.calls if c.__api_method__ == "deleteMessage"]


async def test_import_confirmation_retires_instructions_and_preserves_progress(app):
    from aiogram.types import CallbackQuery

    from bot.chat_ui import ChatUI

    sid = await begin(app)
    ui = ChatUI(app.db, app.bot)
    await ui.replace(1, 1, 99)
    source = app.sticker("red").model_copy(update={"type": "regular", "custom_emoji_id": None, "emoji": "🙂"})
    app.remote["cats"] = StickerSet(name="cats", title="Cats", sticker_type="regular", stickers=[source])
    await ux.import_link(
        message(text="https://t.me/addstickers/cats").as_(app.bot), app.state, app.workspace, app.importer, ui
    )
    screen = (await app.db.rows("SELECT message_id FROM chat_screens WHERE role='screen'"))[0]["message_id"]
    assert screen != 99
    assert (await app.workspace.session(1, sid))["message_id"] == screen
    assert 99 in [c.message_id for c in app.calls if c.__api_method__ == "deleteMessage"]
    cid = (await app.db.rows("SELECT id FROM import_confirmations"))[0]["id"]
    call = CallbackQuery(
        id="import",
        from_user=message().from_user,
        chat_instance="t",
        message=message(screen).as_(app.bot),
        data=f"importinto:{sid}:{cid}",
    ).as_(app.bot)
    await ux.import_confirm(call, app.workspace, app.importer, app.batch, ui)
    await ui.replace(1, 1, 3000)
    assert screen not in [c.message_id for c in app.calls if c.__api_method__ == "deleteMessage"]


async def test_completed_pack_edit_removes_only_queue_duplicate(app):
    from aiogram.types import CallbackQuery

    from bot.chat_ui import ChatUI

    pack, live = await populated(app)
    oid = await operation(app, pack["id"], [live.stickers[0].custom_emoji_id])
    ui = ChatUI(app.db, app.bot)
    await ui.replace(1, 1, 99)
    queue = TaskQueueManager(app.db, app.settings, app.bot.id, QueueUI(app.bot, workspace=app.workspace))
    await queue.initialize()
    dp = Dispatcher(
        storage=SQLiteStorage(app.db),
        events_isolation=SimpleEventIsolation(),
        disable_fsm=True,
        workspace=app.workspace,
        chat_ui=ui,
    )
    dp.update.outer_middleware(QueueFSM(dp.fsm))
    dp.update.outer_middleware(QueueMiddleware(queue, dp, app.bot))
    router = Router()
    router.callback_query.register(ux.bulk_delete, F.data.startswith("bulkdelete:"))
    dp.include_router(router)
    call = CallbackQuery(
        id="delete",
        from_user=message().from_user,
        chat_instance="t",
        message=message(99),
        data=f"bulkdelete:{oid}",
    )
    try:
        await dp.feed_update(app.bot, Update(update_id=200, callback_query=call))
        row = (await queue.pending())[0]
        await queue.tick()
        await asyncio.gather(*(t for _, t in list(queue.running.values())))
        assert (await queue.get(row["id"]))["status"] == "COMPLETED"
        deleted = [c.message_id for c in app.calls if c.__api_method__ == "deleteMessage"]
        assert deleted == [row["message_id"]]
        await ui.replace(1, 1, 3000)
        assert 99 not in [c.message_id for c in app.calls if c.__api_method__ == "deleteMessage"]
    finally:
        await queue.close()
        await dp.fsm.events_isolation.close()


async def test_progress_moves_below_upload_and_keeps_user_files(app):
    from bot.chat_ui import ChatUI

    sid = await begin(app)
    ui = ChatUI(app.db, app.bot)
    await ui.replace(1, 1, 99)
    app.bot.send_message = AsyncMock(return_value=message(101).as_(app.bot))
    await app.workspace.admit(1, sid, [photo(100)])
    await app.workspace.progress(1, sid)
    assert (await app.workspace.session(1, sid))["message_id"] == 101
    assert app.bot.send_message.await_count == 1
    assert [c.message_id for c in app.calls if c.__api_method__ == "deleteMessage"] == [99]
    await app.db.execute("UPDATE pack_inputs SET status='error',error='bad file' WHERE session_id=?", (sid,))
    await app.workspace.progress(1, sid)
    await ui.replace(1, 1, 3000)
    assert 101 not in [c.message_id for c in app.calls if c.__api_method__ == "deleteMessage"]
    assert 100 not in [c.message_id for c in app.calls if c.__api_method__ == "deleteMessage"]


async def test_album_gets_one_progress_below_all_items(app):
    sid = await begin(app)
    app.bot.send_message = AsyncMock(return_value=message(111).as_(app.bot))
    await app.workspace.admit(1, sid, [photo(n, media_group_id="album") for n in range(100, 110)])
    await app.workspace.progress(1, sid)
    assert app.bot.send_message.await_count == 1
    assert (await app.workspace.session(1, sid))["message_id"] > 109
    assert "Получено: 10" in app.bot.send_message.call_args.kwargs["text"]


async def test_new_upload_relocates_pending_status_but_keeps_previous_final(app):
    sid = await begin(app)
    app.bot.send_message = AsyncMock(
        side_effect=[message(101).as_(app.bot), message(104).as_(app.bot), message(107).as_(app.bot)]
    )
    await app.workspace.admit(1, sid, [photo(100)])
    await app.workspace.progress(1, sid)
    await app.workspace.admit(1, sid, [photo(103)])
    await app.workspace.progress(1, sid)
    assert sid in app.workspace.progress_timers  # Coalesce rapid uploads.
    await app.workspace.progress(1, sid, force=True)
    assert (await app.workspace.session(1, sid))["message_id"] == 104
    assert 101 in [c.message_id for c in app.calls if c.__api_method__ == "deleteMessage"]
    await app.db.execute("UPDATE pack_inputs SET status='error',error='bad file' WHERE session_id=?", (sid,))
    await app.workspace.progress(1, sid)
    await app.workspace.admit(1, sid, [photo(106)])
    await app.workspace.progress(1, sid, force=True)
    assert (await app.workspace.session(1, sid))["message_id"] == 107
    assert 104 not in [c.message_id for c in app.calls if c.__api_method__ == "deleteMessage"]
    assert not ({100, 103, 106} & {c.message_id for c in app.calls if c.__api_method__ == "deleteMessage"})


async def test_progress_send_failure_keeps_instruction_and_destination(app):
    from aiogram.exceptions import TelegramNetworkError
    from aiogram.methods import SendMessage

    sid = await begin(app)
    await app.workspace.admit(1, sid, [photo(100)])
    app.bot.send_message = AsyncMock(
        side_effect=TelegramNetworkError(method=SendMessage(chat_id=1, text="x"), message="offline")
    )
    await app.workspace.progress(1, sid)
    assert (await app.workspace.session(1, sid))["message_id"] == 99
    assert not any(c.__api_method__ == "deleteMessage" for c in app.calls)


async def test_deferred_progress_moves_down_even_while_queue_is_paused(app):
    sid = await begin(app)
    app.bot.send_message = AsyncMock(side_effect=[message(101).as_(app.bot), message(104).as_(app.bot)])
    await app.workspace.admit(1, sid, [photo(100)])
    await app.workspace.progress(1, sid)
    await app.workspace.admit(1, sid, [photo(103)])
    # Exercise the real deferred callback without making the suite wait three seconds.
    app.workspace.last_progress[sid] -= 2.99
    await app.workspace.progress(1, sid)
    deadline = asyncio.get_running_loop().time() + 2
    while app.bot.send_message.await_count < 2 and asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(0.01)
    assert app.bot.send_message.await_count == 2
    # Wait for the UI-only task to finish its SQLite pointer update.
    await asyncio.gather(*list(app.workspace.progress_tasks))
    assert (await app.workspace.session(1, sid))["message_id"] == 104
    assert 101 in [c.message_id for c in app.calls if c.__api_method__ == "deleteMessage"]


async def test_clip_result_removes_only_its_prompt_not_new_menu(app, monkeypatch):
    from bot.chat_ui import ChatUI
    from bot.handlers import extensions

    ui = ChatUI(app.db, app.bot)
    original = await app.db.add_emoji(
        1, "telegram:original", "", {"pending_video": True, "source_suffix": ".mp4"}
    )
    target = app.settings.data_dir / "result.webm"
    target.write_bytes(b"converted")
    result = await app.db.add_emoji(1, "telegram:original", str(target), {})
    await app.state.set_state(Flow.clip)
    await app.state.set_data({"clip_eid": original, "clip_prompt": 99})
    await ui.replace(1, 1, 99)
    # A queued clip may finish after the user has opened another menu.
    await ui.replace(1, 1, 88)
    app.calls.clear()
    app.emojis.source_bytes = AsyncMock(return_value=b"original")
    monkeypatch.setattr(extensions, "save_video", AsyncMock(return_value=result))
    await extensions.clip_text(
        message(100, text="0 1").as_(app.bot), app.state, app.db, app.emojis, app.video, ui
    )
    assert any(c.__api_method__ == "sendDocument" for c in app.calls)
    assert [c.message_id for c in app.calls if c.__api_method__ == "deleteMessage"] == [99]
    assert (await app.db.rows("SELECT message_id FROM chat_screens WHERE role='screen'"))[0][
        "message_id"
    ] == 88
