"""Real offline image/GIF/video conversion against the installed runtime libraries."""
import asyncio
import io
import tempfile
from pathlib import Path
from types import SimpleNamespace

import onnxruntime
from PIL import Image

from services.gif_converter import GifConverter
from services.image_processor import PRESETS, ImageProcessor
from services.video_emoji import VideoEmoji


async def media_smoke():
    assert 'CPUExecutionProvider' in onnxruntime.get_available_providers()
    # Test the real Pillow/OpenCV path, including alpha and face-crop cascade loading.
    raw = io.BytesIO()
    Image.new('RGBA', (160, 120), (200, 90, 40, 128)).save(raw, 'PNG')
    processor = ImageProcessor(None)
    for preset in PRESETS.values():
        result = processor.process(raw.getvalue(), preset)
        with Image.open(io.BytesIO(result)) as image:
            assert image.size == (100, 100) and image.mode == 'RGBA'
            assert image.getchannel('A').getextrema()[0] == 0

    with tempfile.TemporaryDirectory(prefix='premium-media-') as directory:
        root = Path(directory)
        settings = SimpleNamespace(ffmpeg_path='ffmpeg', ffprobe_path='ffprobe', media_timeout=60,
                                   max_image_pixels=24_000_000, max_file_mb=10, ffmpeg_threads=1)
        video = VideoEmoji(settings)
        gif = root / 'input.gif'
        Image.new('RGB', (120, 80), 'red').save(
            gif, save_all=True, append_images=[Image.new('RGB', (120, 80), 'blue')],
            duration=500, loop=0,
        )
        await GifConverter(video).convert(gif, root / 'gif.webm')
        for codec in ('mpeg4', 'libx264', 'libx265'):
            source = root / f'{codec}.mp4'
            await video.command(
                'ffmpeg', '-v', 'error', '-nostdin', '-y', '-f', 'lavfi',
                '-i', 'color=c=red:s=160x120:r=10:d=1', '-c:v', codec, '-threads', '1',
                '-pix_fmt', 'yuv420p', str(source),
            )
            await video.convert(source, root / f'{codec}.webm')
        # Re-decode VP9/WebM, exercising the explicit libvpx-vp9 input decoder.
        await video.convert(root / 'gif.webm', root / 'roundtrip.webm')
        bad = root / 'corrupt.mp4'
        bad.write_bytes(b'invalid media')
        try:
            await video.probe(bad)
        except ValueError:
            pass
        else:
            raise AssertionError('Corrupt media accepted')
    print('Media smoke OK: Pillow/OpenCV, GIF, MPEG4/H264/H265 -> VP9, WebM roundtrip')


if __name__ == '__main__':
    asyncio.run(media_smoke())
