import io
from dataclasses import replace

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
    assert remover.calls == (mode == "remove")


def test_transparency_and_proportions():
    image = Image.new("RGBA", (300, 300))
    ImageDraw.Draw(image).rectangle((100, 50, 139, 249), fill="red")
    remover = FakeRemover()
    result = ImageProcessor(remover).process(png(image), Options(remove_bg=True))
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


@pytest.mark.parametrize("format", ["PNG", "JPEG", "WEBP"])
def test_default_keeps_background_and_colors(format):
    image = Image.new("RGB", (100, 100), (33, 99, 143))
    ImageDraw.Draw(image).rectangle((0, 0, 9, 19), fill=(255, 20, 30))
    data = io.BytesIO()
    image.save(data, format)
    remover = FakeRemover()
    processor = ImageProcessor(remover)
    expected = processor.decode(data.getvalue())
    result = Image.open(io.BytesIO(processor.process(data.getvalue(), Options())))
    assert result.tobytes() == expected.tobytes()
    assert result.getchannel("A").getextrema() == (255, 255)
    assert remover.calls == 0


def test_default_preserves_transparent_composition():
    image = Image.new("RGBA", (100, 100))
    ImageDraw.Draw(image).rectangle((5, 10, 20, 25), fill="red")
    result = Image.open(io.BytesIO(ImageProcessor(None).process(png(image), Options())))
    assert result.getchannel("A").getbbox() == image.getchannel("A").getbbox()


def test_auto_only_recommends_and_never_removes():
    raw = png(Image.new("RGB", (200, 100), "orange"))
    remover = FakeRemover()
    processor = ImageProcessor(remover)
    rectangular, recommendation = processor.analyze(raw)
    assert rectangular and "решение за вами" in recommendation
    assert processor.process(raw, PRESETS["auto"]) == processor.process(raw, PRESETS["keep"])
    assert remover.calls == 0


def test_padding_vs_center_crop_preserves_aspect_ratio():
    image = Image.new("RGB", (200, 100), "blue")
    ImageDraw.Draw(image).rectangle((0, 0, 49, 99), fill="red")
    processor = ImageProcessor(None)
    padded = Image.open(io.BytesIO(processor.process(png(image), Options())))
    cropped = Image.open(io.BytesIO(processor.process(png(image), replace(Options(), layout="crop"))))
    assert padded.getchannel("A").getbbox() == (0, 25, 100, 75)
    assert padded.getpixel((0, 50)) == (255, 0, 0, 255)
    assert cropped.getchannel("A").getbbox() == (0, 0, 100, 100)
    assert cropped.getpixel((0, 50)) == (0, 0, 255, 255)
