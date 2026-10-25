import gzip
import io
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiogram.methods import GetStickerSet
from PIL import Image

from services.batch_processor import BatchProcessor
from services.emoji_service import EmojiService
from services.image_processor import ImageProcessor
from services.instant_emoji import InstantEmoji
from services.pack_workspace import PackWorkspace
from services.sticker_converter import StickerConverter, convert_tgs
from services.sticker_pack_importer import StickerPackImporter
from services.video_emoji import VideoEmoji


def settings(tmp_path):
    return SimpleNamespace(
        data_dir=tmp_path,
        max_file_mb=10,
        max_concurrent_jobs=2,
        max_pending_jobs=12,
        rembg_model="fake",
        retention_days=1,
        max_image_pixels=24000000,
        media_timeout=20,
        ffmpeg_path="ffmpeg",
        ffprobe_path="ffprobe",
    )


async def test_instant_preserves_colors_background_center_and_exif(db, tmp_path):
    image = Image.new("RGB", (300, 100), "red")
    image.paste(Image.new("RGB", (100, 100), "blue"), (100, 0))
    raw = io.BytesIO()
    image.save(raw, "JPEG", exif=Image.Exif())
    service = EmojiService(db, ImageProcessor(None), settings(tmp_path))
    eid = await InstantEmoji(service).create(1, raw.getvalue())
    result = await db.emoji(1, eid)
    with Image.open(result["result"]) as emoji:
        assert emoji.size == (100, 100)
        assert emoji.getpixel((50, 50))[2] > 240
        assert emoji.getextrema()[3] == (255, 255)
    assert not json.loads(result["options"])["remove_bg"]


async def test_explicit_pack_owner_bot_and_legacy_defaults_ignored(db):
    await db.save_pack(1, "one", "One", 10)
    await db.save_pack(2, "two", "Two", 10)
    pid = (await db.packs(1, 10))[0]["id"]
    foreign = (await db.packs(2, 10))[0]["id"]
    await db.execute('INSERT INTO default_packs VALUES (1,10,?)', (pid,))
    stickers = SimpleNamespace(db=db, bot=SimpleNamespace(id=10), add=AsyncMock(return_value="one"))
    workspace = PackWorkspace(stickers)
    with pytest.raises(ValueError):
        await workspace.begin(1, 1, 1, 'Test', foreign)
    sid = await workspace.begin(1, 1, 1, 'New')
    assert (await workspace.session(1, sid))['pack_id'] is None
    assert len(await db.packs(1, 10)) == 1
    stickers.add.assert_not_awaited()


def tgs():
    return {
        "v": "5.7",
        "w": 512,
        "h": 512,
        "fr": 60,
        "ip": 0,
        "op": 120,
        "layers": [{"ty": 4, "ind": 1, "ip": 0, "op": 120, "ks": {}, "shapes": []}],
    }


def test_tgs_keeps_vector_timing_and_rejects_invalid():
    source = tgs()
    result = json.loads(gzip.decompress(convert_tgs(gzip.compress(json.dumps(source).encode()))))
    assert (result["w"], result["h"], result["fr"], result["op"]) == (512, 512, 60, 120)
    assert result["layers"][1]["ty"] == 4
    assert result["layers"][1]["parent"] == result["layers"][0]["ind"]
    for raw in (b"GIF89a", gzip.compress(b"x" * (2 * 1024**2 + 1))):
        with pytest.raises(ValueError):
            convert_tgs(raw)
    source["layers"][0]["ty"] = 2
    with pytest.raises(ValueError):
        convert_tgs(gzip.compress(json.dumps(source).encode()))


def test_tgs_accepts_bezier_easing_but_rejects_expressions():
    source = tgs()
    source["layers"][0]["ks"] = {
        "r": {
            "a": 1,
            "k": [
                {"t": 0, "s": [0], "e": [90], "o": {"x": [0.3], "y": [0]}, "i": {"x": [0.7], "y": [1]}},
                {"t": 120, "s": [90]},
            ],
        }
    }
    assert convert_tgs(gzip.compress(json.dumps(source).encode()))
    source["layers"][0]["ks"]["r"]["x"] = "time*90"
    with pytest.raises(ValueError):
        convert_tgs(gzip.compress(json.dumps(source).encode()))


async def test_static_sticker_transparency(db, tmp_path):
    source = tmp_path / "source.webp"
    Image.new("RGBA", (512, 256), (255, 0, 0, 128)).save(source, "WEBP", lossless=True)
    converter = StickerConverter(ImageProcessor(None), None)
    result = await converter.convert(source, tmp_path, "static")
    with Image.open(result) as image:
        assert image.size == (100, 100)
        assert image.getpixel((0, 0))[3] == 0
        assert image.getpixel((50, 50)) == (255, 0, 0, 128)


def mock_bot():
    return SimpleNamespace(
        id=10,
        get_sticker_set=AsyncMock(),
        upload_sticker_file=AsyncMock(),
        create_new_sticker_set=AsyncMock(return_value=True),
        add_sticker_to_set=AsyncMock(return_value=True),
        edit_message_text=AsyncMock(),
        download=AsyncMock(),
    )


async def make_job(db, batch, items):
    jid = await db.execute(
        "INSERT INTO import_jobs(user_id,bot_id,source,chat_id,message_id,status,payload) VALUES (1,10,'cats',1,1,'running',?)",
        (json.dumps({"title": "Cats", "items": items}),),
    )
    return (await db.rows("SELECT * FROM import_jobs WHERE id=?", (jid,)))[0]


def uploaded(kind="static"):
    return {"kind": kind, "emoji": "🙂", "status": "pending", "upload": kind, "upload_unique": kind}


async def test_batch_mixed_resume_and_no_duplicates(db, tmp_path):
    bot = mock_bot()
    live = SimpleNamespace(sticker_type="custom_emoji", stickers=[])
    bot.get_sticker_set.return_value = live

    async def add(**kwargs):
        live.stickers.append(SimpleNamespace(file_unique_id=kwargs["sticker"].sticker))
        return True

    bot.add_sticker_to_set.side_effect = add
    batch = BatchProcessor(bot, db, None, settings(tmp_path), "test_bot")
    job = await make_job(db, batch, [uploaded(k) for k in ("static", "animated", "video")])
    await batch.run(job)
    assert bot.add_sticker_to_set.await_count == 3
    assert (await db.rows("SELECT status FROM import_jobs"))[0]["status"] == "done"
    # Simulate crash after remote success but before local progress commit.
    await db.execute("UPDATE import_jobs SET status='running' WHERE id=?", (job["id"],))
    await batch.run(job)
    assert bot.add_sticker_to_set.await_count == 3
    assert len(await db.packs(1, 10)) == 1


async def test_batch_lost_create_response_recovers_same_name(db, tmp_path, monkeypatch):
    bot = mock_bot()
    absent = TelegramBadRequest(method=GetStickerSet(name="cats"), message="STICKERSET_INVALID")
    bot.get_sticker_set.side_effect = [
        absent,
        SimpleNamespace(sticker_type="custom_emoji", stickers=[SimpleNamespace(file_unique_id="static")]),
    ]
    bot.create_new_sticker_set.side_effect = TelegramNetworkError(
        method=GetStickerSet(name="cats"), message="lost"
    )
    monkeypatch.setattr("services.batch_processor.asyncio.sleep", AsyncMock())
    batch = BatchProcessor(bot, db, None, settings(tmp_path), "test_bot")
    job = await make_job(db, batch, [uploaded()])
    await batch.run(job)
    assert (await db.rows("SELECT status FROM import_jobs"))[0]["status"] == "done"
    bot.create_new_sticker_set.assert_awaited_once()
    bot.add_sticker_to_set.assert_not_awaited()


async def test_batch_cancel_prevents_publish_and_is_owner_scoped(db, tmp_path):
    bot = mock_bot()
    batch = BatchProcessor(bot, db, None, settings(tmp_path), "test_bot")
    job = await make_job(db, batch, [uploaded()])
    await batch.cancel(2, job["id"])
    assert await batch.active(job["id"])
    await batch.cancel(1, job["id"])
    await batch.run(job)
    bot.add_sticker_to_set.assert_not_awaited()
    bot.create_new_sticker_set.assert_not_awaited()


async def test_cancel_while_get_sticker_set_in_flight(db, tmp_path):
    bot = mock_bot()
    batch = BatchProcessor(bot, db, None, settings(tmp_path), "test_bot")
    job = await make_job(db, batch, [uploaded()])

    async def cancelled(**kwargs):
        await batch.cancel(1, job["id"])
        return SimpleNamespace(sticker_type="custom_emoji", stickers=[])

    bot.get_sticker_set.side_effect = cancelled
    await batch.run(job)
    bot.add_sticker_to_set.assert_not_awaited()
    assert (await db.rows("SELECT status FROM import_jobs"))[0]["status"] == "cancelled"


async def test_upload_id_reused_after_lost_add_response(db, tmp_path):
    from services.sticker_service import StickerService

    bot = mock_bot()
    bot.get_sticker_set.return_value = SimpleNamespace(sticker_type="custom_emoji", stickers=[])
    bot.upload_sticker_file.return_value = SimpleNamespace(file_id="uploaded", file_unique_id="unique")
    await db.save_pack(1, "target", "Target", bot.id)
    pid = (await db.packs(1, bot.id))[0]["id"]
    path = tmp_path / "image.png"
    Image.new("RGBA", (100, 100), "red").save(path)
    eid = await db.add_emoji(1, "source", str(path), {})
    record = await db.emoji(1, eid)
    service = StickerService(bot, db, "test_bot")
    bot.add_sticker_to_set.side_effect = TelegramNetworkError(
        method=GetStickerSet(name="target"), message="lost"
    )
    with pytest.raises(ValueError):
        await service.add(1, pid, [record])
    bot.add_sticker_to_set.side_effect = None
    bot.add_sticker_to_set.return_value = True
    await service.add(1, pid, [record])
    await service.add(1, pid, [record])
    bot.upload_sticker_file.assert_awaited_once()
    assert all(c.kwargs["sticker"].sticker == "uploaded" for c in bot.add_sticker_to_set.call_args_list)
    assert bot.add_sticker_to_set.await_count == 2


async def test_import_permission_split_and_repeat(db, tmp_path):
    bot = mock_bot()
    sticker = SimpleNamespace(file_id="f", file_unique_id="u", is_animated=False, is_video=False, emoji="🙂")
    bot.get_sticker_set.return_value = SimpleNamespace(
        title="Cats", sticker_type="regular", stickers=[sticker] * 201
    )
    batch = BatchProcessor(bot, db, None, settings(tmp_path), "test_bot")
    importer = StickerPackImporter(bot, db, batch)
    with pytest.raises(ValueError, match="разрешение"):
        await importer.enqueue(1, "cats", 1, 1)
    with pytest.raises(ValueError, match="разделение"):
        await importer.enqueue(1, "cats", 1, 1, permission=True)
    jid = await importer.enqueue(1, "cats", 1, 1, permission=True, split=True)
    assert await importer.enqueue(1, "cats", 1, 1, permission=True, split=True) == jid
    assert batch.pack_name({"user_id": 1, "source": "cats"}, 0) != batch.pack_name(
        {"user_id": 1, "source": "cats"}, 1
    )
    batch.username = "a" * 32
    assert len(batch.pack_name({"user_id": 1, "source": "cats"}, 0)) <= 64
    with pytest.raises(ValueError):
        importer.name("https://evil.test/addstickers/cats")


@pytest.fixture
def ffmpeg_settings(tmp_path):
    import os
    import shutil

    cfg = settings(tmp_path)
    build = Path(".tools/ffmpeg/ffmpeg-9.0.2-essentials_build/bin")
    cfg.ffmpeg_path = os.getenv("TEST_FFMPEG") or shutil.which("ffmpeg") or str(build / "ffmpeg.exe")
    cfg.ffprobe_path = os.getenv("TEST_FFPROBE") or shutil.which("ffprobe") or str(build / "ffprobe.exe")
    if not Path(cfg.ffmpeg_path).exists() or not Path(cfg.ffprobe_path).exists():
        pytest.skip("FFmpeg/FFprobe required for real encoding tests")
    return cfg


@pytest.mark.parametrize("suffix", ["gif", "mp4", "webm"])
async def test_real_media_conversion(tmp_path, ffmpeg_settings, suffix):
    video = VideoEmoji(ffmpeg_settings)
    source = tmp_path / ("source." + suffix)
    args = [
        ffmpeg_settings.ffmpeg_path,
        "-v",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        "testsrc2=size=160x90:rate=15",
        "-t",
        "4",
    ]
    if suffix == "webm":
        args += ["-c:v", "libvpx-vp9"]
    await video.command(*args, source)
    target = await video.convert(source, tmp_path / "result.webm")
    data, stream, duration = await video.probe(target)
    assert stream["codec_name"] == "vp9"
    assert (stream["width"], stream["height"]) == (100, 100)
    assert 2.9 < duration <= 3.05
    assert target.stat().st_size <= 256 * 1024
    assert not any(s["codec_type"] == "audio" for s in data["streams"])
    with pytest.raises(ValueError):
        await video.convert(source, tmp_path / "bad.webm", start=99)


async def test_corrupt_media_and_invalid_fragment_rejected(tmp_path, ffmpeg_settings):
    video = VideoEmoji(ffmpeg_settings)
    source = tmp_path / "corrupt.mp4"
    source.write_bytes(b"not a video")
    with pytest.raises(ValueError):
        await video.convert(source, tmp_path / "result.webm")
    with pytest.raises(ValueError):
        await video.convert(source, tmp_path / "result.webm", start=float("nan"))


async def test_extensions_dispatch_photo_gif_and_trim(db, tmp_path, ffmpeg_settings):
    from datetime import UTC, datetime

    from aiogram import Bot, Dispatcher
    from aiogram.types import Animation, CallbackQuery, Chat, Message, PhotoSize, Update, User

    from bot.handlers.extensions import router
    from bot.states.storage import SQLiteStorage

    bot = Bot("123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijk")
    chat = Chat(id=1, type="private")
    user = User(id=1, is_bot=False, first_name="Test")
    now = datetime.now(UTC)
    bot.session.make_request = AsyncMock(
        return_value=Message(message_id=999, date=now, chat=chat, text="ok").as_(bot)
    )
    cfg = ffmpeg_settings
    bot.upload_sticker_file = AsyncMock(return_value=SimpleNamespace(file_id="output", file_unique_id="unique"))
    emojis = EmojiService(db, ImageProcessor(None), cfg, bot=bot)
    manager = SimpleNamespace(add_default=AsyncMock(return_value=None))
    dp = Dispatcher(
        storage=SQLiteStorage(db),
        db=db,
        emojis=emojis,
        settings=cfg,
        instant=InstantEmoji(emojis),
        video_emoji=VideoEmoji(cfg),
        pack_manager=manager,
    )
    dp.include_router(router)
    stream = io.BytesIO()
    Image.new("RGB", (120, 80), "blue").save(stream, "PNG")
    contents = stream.getvalue()

    async def download(file, destination, **kwargs):
        destination.write(contents)

    bot.download = AsyncMock(side_effect=download)
    try:
        await dp.feed_update(
            bot,
            Update(
                update_id=1,
                message=Message(
                    message_id=1,
                    date=now,
                    chat=chat,
                    from_user=user,
                    photo=[
                        PhotoSize(
                            file_id="photo",
                            file_unique_id="photo",
                            width=120,
                            height=80,
                            file_size=len(contents),
                        )
                    ],
                ),
            ),
        )
        first = (await db.history(1))[0]
        assert json.loads(first["options"])["layout"] == "crop"
        stream = io.BytesIO()
        frames = [Image.new("RGBA", (120, 80), c) for c in ("red", "blue")]
        frames[0].save(stream, "GIF", save_all=True, append_images=frames[1:], duration=500, loop=0)
        contents = stream.getvalue()
        await dp.feed_update(
            bot,
            Update(
                update_id=2,
                message=Message(
                    message_id=2,
                    date=now,
                    chat=chat,
                    from_user=user,
                    animation=Animation(
                        file_id="gif",
                        file_unique_id="gif",
                        width=120,
                        height=80,
                        duration=1,
                        mime_type="image/gif",
                        file_name="source.gif",
                        file_size=len(contents),
                    ),
                ),
            ),
        )
        animated = (await db.history(1))[0]
        assert animated["result"].endswith(".webm")
        await dp.feed_update(
            bot,
            Update(
                update_id=3,
                callback_query=CallbackQuery(
                    id="clip",
                    from_user=user,
                    chat_instance="test",
                    data=f"clip:{animated['id']}",
                    message=Message(message_id=3, date=now, chat=chat),
                ),
            ),
        )
        await dp.feed_update(
            bot,
            Update(
                update_id=4, message=Message(message_id=4, date=now, chat=chat, from_user=user, text="0 0.5")
            ),
        )
        assert len(await db.history(1)) == 3
        result = (await db.history(1))[0]
        _, _, duration = await VideoEmoji(cfg).probe(result["result"])
        assert duration <= 0.55
    finally:
        await dp.storage.close()
        await bot.session.close()
