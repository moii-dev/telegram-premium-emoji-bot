import asyncio
import json
import math
from pathlib import Path

from services.task_files import spawn_process


class VideoEmoji:
    def __init__(self, settings):
        self.settings = settings
        self.slots = asyncio.Semaphore(1)

    async def command(self, *args):
        try:
            process = await spawn_process(
                *map(str, args), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
            )
        except FileNotFoundError as exc:
            raise ValueError("Установите FFmpeg и FFprobe или укажите пути в настройках.") from exc
        try:
            stdout, _stderr = await asyncio.wait_for(process.communicate(), self.settings.media_timeout)
        except BaseException:
            if process.returncode is None:
                process.kill()
            await process.communicate()
            raise
        if process.returncode:
            raise ValueError("FFmpeg не смог обработать файл: повреждённый или неподдерживаемый формат.")
        return stdout

    async def probe(self, path):
        raw = await self.command(
            self.settings.ffprobe_path,
            "-v",
            "error",
            "-protocol_whitelist",
            "file,pipe",
            "-format_whitelist",
            "gif,mov,matroska,webm",
            "-show_streams",
            "-show_format",
            "-of",
            "json",
            path,
        )
        try:
            data = json.loads(raw)
            stream = next(s for s in data["streams"] if s["codec_type"] == "video")
            width, height = int(stream["width"]), int(stream["height"])
            duration = float(stream.get("duration", data["format"].get("duration", 0)))
            if not math.isfinite(duration) or duration <= 0 or width <= 0 or height <= 0:
                raise ValueError()
            if width * height > self.settings.max_image_pixels:
                raise ValueError()
            return data, stream, duration
        except (KeyError, StopIteration, TypeError, ValueError) as exc:
            raise ValueError("Недопустимые размеры или длительность видео.") from exc

    async def convert(self, source, target, start=0.0, duration=3.0):
        if not math.isfinite(start) or start < 0 or not 0 < duration <= 3:
            raise ValueError("Укажите начало ≥ 0 и длительность от 0 до 3 секунд.")
        async with self.slots:
            if Path(source).stat().st_size > self.settings.max_file_mb * 1024**2:
                raise ValueError("Файл слишком большой.")
            _, input_stream, length = await self.probe(source)
            decoder = ["-c:v", "libvpx-vp9"] if input_stream["codec_name"] == "vp9" else []
            if start >= length:
                raise ValueError("Начало фрагмента за пределами видео.")
            # Lower rates are preserved; only inputs above 30 FPS are capped.
            for crf in (32, 40, 48, 56):
                await self.command(
                    self.settings.ffmpeg_path,
                    "-v",
                    "error",
                    "-nostdin",
                    "-y",
                    "-protocol_whitelist",
                    "file,pipe",
                    "-format_whitelist",
                    "gif,mov,matroska,webm",
                    "-max_alloc",
                    "67108864",
                    "-threads",
                    getattr(self.settings, 'ffmpeg_threads', 1),
                    "-filter_threads",
                    "1",
                    *decoder,
                    "-i",
                    source,
                    "-ss",
                    start,
                    "-t",
                    min(duration, length - start),
                    "-map",
                    "0:v:0",
                    "-an",
                    "-sn",
                    "-dn",
                    "-map_metadata",
                    "-1",
                    "-fflags",
                    "+bitexact",
                    "-flags:v",
                    "+bitexact",
                    "-vf",
                    "scale=100:100:force_original_aspect_ratio=decrease,"
                    "pad=100:100:(ow-iw)/2:(oh-ih)/2:color=black@0,setsar=1",
                    "-fpsmax",
                    "30",
                    "-c:v",
                    "libvpx-vp9",
                    "-pix_fmt",
                    "yuva420p",
                    "-b:v",
                    "0",
                    "-crf",
                    crf,
                    "-threads",
                    getattr(self.settings, 'ffmpeg_threads', 1),
                    "-auto-alt-ref",
                    "0",
                    target,
                )
                if Path(target).stat().st_size <= 256 * 1024:
                    break
            data, stream, length = await self.probe(target)
            rate = stream.get("avg_frame_rate", "0/1").split("/")
            fps = float(rate[0]) / float(rate[1]) if float(rate[1]) else 0
            if (
                stream["codec_name"] != "vp9"
                or stream["width"] != 100
                or stream["height"] != 100
                or length > 3.0
                or fps > 30.01
                or Path(target).stat().st_size > 256 * 1024
                or any(s["codec_type"] == "audio" for s in data["streams"])
            ):
                raise ValueError(
                    "Результат превышает ограничения Telegram. Выберите более короткий фрагмент."
                )
        return target
