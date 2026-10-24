"""Opt-in real publication check using original, generated test artwork."""

import argparse
import asyncio
import gzip
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import FSInputFile, InputSticker
from PIL import Image, ImageDraw

from config.settings import Settings
from database.repository import Database
from services.batch_processor import BatchProcessor
from services.emoji_pack_manager import EmojiPackManager
from services.emoji_service import EmojiService
from services.gif_converter import GifConverter
from services.image_processor import ImageProcessor
from services.instant_emoji import InstantEmoji
from services.sticker_converter import StickerConverter
from services.sticker_pack_importer import StickerPackImporter
from services.sticker_service import StickerService
from services.video_emoji import VideoEmoji


def vector():
    ease = {"o": {"x": [0.33], "y": [0]}, "i": {"x": [0.67], "y": [1]}}
    return {
        "v": "5.7.4",
        "tgs": 1,
        "w": 512,
        "h": 512,
        "fr": 60,
        "ip": 0,
        "op": 120,
        "layers": [
            {
                "ty": 4,
                "ind": 1,
                "ip": 0,
                "op": 120,
                "st": 0,
                "sr": 1,
                "ks": {
                    "o": {"a": 0, "k": 100},
                    "r": {"a": 0, "k": 0},
                    "p": {"a": 0, "k": [256, 256, 0]},
                    "a": {"a": 0, "k": [0, 0, 0]},
                    "s": {
                        "a": 1,
                        "k": [
                            {"t": 0, "s": [70, 70, 100], "e": [100, 100, 100], **ease},
                            {"t": 60, "s": [100, 100, 100], "e": [70, 70, 100], **ease},
                            {"t": 120, "s": [70, 70, 100]},
                        ],
                    },
                },
                "shapes": [
                    {"ty": "el", "p": {"a": 0, "k": [0, 0]}, "s": {"a": 0, "k": [300, 300]}},
                    {"ty": "fl", "c": {"a": 0, "k": [0.2, 0.5, 1, 1]}, "o": {"a": 0, "k": 100}, "r": 1},
                ],
            }
        ],
    }


async def main(uid):
    settings = Settings()
    root = settings.data_dir / "integration"
    root.mkdir(parents=True, exist_ok=True)
    report = {"checks": [], "packs": {}}
    db = Database(settings.data_dir / "bot.sqlite3")
    await db.open()
    bot = Bot(settings.bot_token.get_secret_value())
    try:
        me = await bot.get_me()
        video = VideoEmoji(settings)
        processor = ImageProcessor(None, settings.max_image_pixels)
        emojis = EmojiService(db, processor, settings)
        stickers = StickerService(bot, db, me.username)
        photo = Image.new("RGB", (300, 180), "#317bc9")
        ImageDraw.Draw(photo).ellipse((80, 20, 220, 160), fill="#ffcc50")
        photo.save(root / "photo.jpg")
        eid = await InstantEmoji(emojis).create(uid, (root / "photo.jpg").read_bytes())
        name = await stickers.create(uid, "Premium Emoji · проверка фото и видео", [await db.emoji(uid, eid)])
        report["packs"]["instant"] = name
        report["checks"].append("photo:createNewStickerSet=true")
        frames = [Image.new("RGBA", (120, 80), color) for color in ("#2080ff", "#ffbf40")]
        frames[0].save(root / "source.gif", save_all=True, append_images=frames[1:], duration=400, loop=0)
        await video.command(
            settings.ffmpeg_path,
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=160x90:rate=15",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440",
            "-t",
            "4",
            "-c:v",
            "libx264",
            "-c:a",
            "aac",
            root / "source.mp4",
        )
        pid = next(p["id"] for p in await db.packs(uid, bot.id) if p["name"] == name)
        for suffix in ("gif", "mp4"):
            source = root / ("source." + suffix)
            converter = GifConverter(video) if suffix == "gif" else video
            target = root / (suffix + ".webm")
            if not target.exists():
                await converter.convert(source, target)
            video_eid = await db.add_emoji(uid, str(source), str(target), {})
            await stickers.add(uid, pid, [await db.emoji(uid, video_eid)])
            report["checks"].append(suffix + ":addStickerToSet=true")
        manager = EmojiPackManager(stickers)
        previous = await manager.default(uid)
        try:
            await manager.set_default(uid, pid)
            _, before = await stickers.get(uid, pid)
            await manager.add_default(uid, eid)
            await manager.add_default(uid, eid)
            _, live = await stickers.get(uid, pid)
            report["instant_sticker_count"] = len(live.stickers)
            if len(live.stickers) != len(before.stickers):
                raise ValueError("Duplicate emoji after default-pack retry")
            report["checks"].append("default-pack:no-duplicates")
        finally:
            if previous is None:
                await db.execute("DELETE FROM default_packs WHERE user_id=? AND bot_id=?", (uid, bot.id))
            else:
                await manager.set_default(uid, previous)
        photo.resize((512, 512)).save(root / "sticker.webp", "WEBP", lossless=True)
        (root / "sticker.tgs").write_bytes(
            gzip.compress(json.dumps(vector(), separators=(",", ":")).encode(), mtime=0)
        )
        await video.command(
            settings.ffmpeg_path,
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=blue:size=512x512:rate=15",
            "-t",
            "2",
            "-an",
            "-c:v",
            "libvpx-vp9",
            "-b:v",
            "0",
            "-crf",
            "40",
            root / "sticker.webm",
        )
        source_name = f"check{uid}v2_by_{me.username}"
        try:
            await bot.get_sticker_set(name=source_name)
        except TelegramBadRequest as exc:
            if "STICKERSET_INVALID" not in str(exc).upper():
                raise
            ok = await bot.create_new_sticker_set(
                user_id=uid,
                name=source_name,
                title="Original artwork · import check",
                sticker_type="regular",
                stickers=[
                    InputSticker(
                        sticker=FSInputFile(root / ("sticker." + suffix)), format=kind, emoji_list=["🙂"]
                    )
                    for suffix, kind in (("webp", "static"), ("tgs", "animated"), ("webm", "video"))
                ],
            )
            if not ok:
                raise ValueError("Source set not confirmed")
        report["packs"]["source"] = source_name
        batch = BatchProcessor(bot, db, StickerConverter(processor, video), settings, me.username)
        # Progress rendering is tested locally. No chat messages are sent by this check.
        batch.progress = AsyncProgress()
        importer = StickerPackImporter(bot, db, batch)
        jid = await importer.enqueue(uid, source_name, uid, 0, permission=True)
        await db.execute("UPDATE import_jobs SET status='running' WHERE id=?", (jid,))
        job = (await db.rows("SELECT * FROM import_jobs WHERE id=?", (jid,)))[0]
        await batch.run(job)
        finished = (await db.rows("SELECT * FROM import_jobs WHERE id=?", (jid,)))[0]
        payload = json.loads(finished["payload"])
        report["import_items"] = [
            {"kind": i["kind"], "status": i["status"], "error": i.get("error")} for i in payload["items"]
        ]
        if finished["status"] != "done":
            raise ValueError("Import failed; see report")
        imported = batch.pack_name(job, 0)
        live = await bot.get_sticker_set(name=imported)
        assert live.sticker_type == "custom_emoji" and len(live.stickers) == 3
        assert sum(s.is_animated for s in live.stickers) == 1
        assert sum(s.is_video for s in live.stickers) == 1
        report["packs"]["imported"] = imported
        report["checks"].append("mixed WEBP+TGS+WEBM import:getStickerSet=3 custom emoji")
        # This named set contains only artwork generated by this script. Remove
        # surplus samples from earlier diagnostic runs, retaining photo + GIF + MP4.
        _, samples = await stickers.get(uid, pid)
        if len(samples.stickers) > 3:
            keep = {samples.stickers[0].file_id, samples.stickers[-2].file_id, samples.stickers[-1].file_id}
            for sample in samples.stickers:
                if sample.file_id not in keep and not await bot.delete_sticker_from_set(
                    sticker=sample.file_id
                ):
                    raise ValueError("Test-artwork cleanup not confirmed")
            await db.execute("DELETE FROM publications WHERE user_id=? AND pack_id=?", (uid, pid))
        _, samples = await stickers.get(uid, pid)
        report["instant_sticker_count"] = len(samples.stickers)
        assert len(samples.stickers) == 3
        report["success"] = True
    except Exception as exc:  # noqa: BLE001 - avoid logging HTTP URLs containing credentials
        report["success"] = False
        report["error_type"] = type(exc).__name__
        if isinstance(exc, ValueError):
            report["error"] = str(exc)
    finally:
        (root / "telegram-report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(json.dumps(report, ensure_ascii=False))
        await bot.session.close()
        await db.close()
    return 0 if report.get("success") else 1


class AsyncProgress:
    async def __call__(self, *args, **kwargs):
        pass


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--user-id", required=True, type=int)
    raise SystemExit(asyncio.run(main(parser.parse_args().user_id)))
