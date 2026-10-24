import asyncio
import io
import sys

import pytest
from PIL import Image

from config.settings import Settings
from services.cpu_runner import run_cpu
from services.image_processor import Options
from services.video_emoji import VideoEmoji


async def test_ffmpeg_command_cancellation_reaps_real_child(tmp_path, monkeypatch):
    settings = Settings(_env_file=None, bot_token="123:token", data_dir=tmp_path)
    video = VideoEmoji(settings)
    original = asyncio.create_subprocess_exec
    started = asyncio.Event()
    processes = []

    async def spawn(*args, **kwargs):
        process = await original(*args, **kwargs)
        processes.append(process)
        started.set()
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    task = asyncio.create_task(video.command(sys.executable, "-c", "import time; time.sleep(60)"))
    await asyncio.wait_for(started.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert processes[0].returncode is not None
    with pytest.raises(ValueError, match="FFmpeg"):
        await video.command(sys.executable, "-c", "raise SystemExit(1)")


async def test_cpu_cancellation_reaps_child_and_removes_temporary_files(tmp_path, monkeypatch):
    settings = Settings(_env_file=None, bot_token="123:token", data_dir=tmp_path)
    original = asyncio.create_subprocess_exec
    started = asyncio.Event()
    processes = []

    async def spawn(*args, **kwargs):
        process = await original(*args, **kwargs)
        processes.append(process)
        started.set()
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    stream = io.BytesIO()
    Image.new("RGB", (100, 100), "red").save(stream, "PNG")
    task = asyncio.create_task(run_cpu(stream.getvalue(), settings, options=Options()))
    await asyncio.wait_for(started.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert processes[0].returncode is not None
    assert not list((tmp_path / "scratch-v2").iterdir())
