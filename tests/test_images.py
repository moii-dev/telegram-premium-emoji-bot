import io

import pytest
from PIL import Image, ImageDraw

from services.image_processor import PRESETS, ImageProcessor, Options
from utils.files import LimitedBuffer


def png(image):
    out = io.BytesIO()
    image.save(out, "PNG")
    return out.getvalue()


class FakeRemover:
    def __init__(self):
        self.calls = 0

    def remove(self, image):
        self.calls += 1
        out = Image.new("RGBA", image.size)
        ImageDraw.Draw(out).rectangle((20, 10, 80, 90), fill="red")
        return out


@pytest.mark.parametrize("mode", PRESETS)
def test_modes_produce_telegram_emoji(mode):
    remover = FakeRemover()
    raw = png(Image.new("RGB", (200, 100), "orange"))
    result = ImageProcessor(remover).process(raw, PRESETS[mode])
    with Image.open(io.BytesIO(result)) as image:
        assert image.size == (100, 100)
        assert image.mode == "RGBA"
        assert image.getpixel((0, 0))[3] == 0
        assert image.getchannel("A").getbbox() is not None
    assert len(result) < 512 * 1024
    assert remover.calls == (mode != "keep")


def test_transparency_and_proportions():
    image = Image.new("RGBA", (300, 300))
    ImageDraw.Draw(image).rectangle((100, 50, 139, 249), fill="red")
    remover = FakeRemover()
    result = ImageProcessor(remover).process(png(image), Options())
    output = Image.open(io.BytesIO(result))
    bounds = output.getchannel("A").point(lambda a: 255 if a > 128 else 0).getbbox()
    x, y, r, b = bounds
    assert abs((r - x) / (b - y) - 0.2) < 0.025
    assert abs((x + r) / 2 - 50) <= 1
    assert abs((y + b) / 2 - 50) <= 1
    assert remover.calls == 0


def test_white_outline_adds_pixels_without_losing_alpha():
    raw = png(Image.new("RGB", (100, 100), "red"))
    result = ImageProcessor(FakeRemover()).process(raw, PRESETS["outline"])
    image = Image.open(io.BytesIO(result))
    assert any(r > 220 and g > 220 and b > 220 and a > 100 for r, g, b, a in image.get_flattened_data())
    assert image.getpixel((0, 0))[3] == 0


@pytest.mark.parametrize("raw", [b"not an image", b"", b"\x89PNG\r\n\x1a\n"])
def test_bad_files_rejected(raw):
    with pytest.raises(ValueError):
        ImageProcessor(FakeRemover()).process(raw, Options())


def test_pixel_limit_and_empty_image():
    with pytest.raises(ValueError, match="пикселей"):
        ImageProcessor(FakeRemover(), max_pixels=100).decode(png(Image.new("RGB", (20, 20))))
    with pytest.raises(ValueError, match="Объект"):
        ImageProcessor(FakeRemover()).process(png(Image.new("RGBA", (20, 20))), Options())


def test_animation_rejected():
    out = io.BytesIO()
    Image.new("RGB", (20, 20), "red").save(
        out, "PNG", save_all=True, append_images=[Image.new("RGB", (20, 20), "blue")]
    )
    with pytest.raises(ValueError, match="статичное"):
        ImageProcessor(FakeRemover()).decode(out.getvalue())


def test_download_budget():
    buffer = LimitedBuffer(5)
    buffer.write(b"1234")
    with pytest.raises(ValueError):
        buffer.write(b"67")


def test_invalid_options():
    with pytest.raises(ValueError):
        Options(scale=3)
