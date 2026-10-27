"""Bounded mosaic rasterization; runs in the cancellable CPU subprocess."""

import io
import re
import zipfile

from PIL import Image, ImageDraw, ImageOps

from services.image_processor import ImageProcessor


def grid(value):
    match = re.fullmatch(r"\s*(\d{1,2})\s*(?:[xх×*]\s*(\d{1,2}))?\s*", value)
    if not match:
        raise ValueError("Введите N или столбцы×строки, например 6 или 8×5.")
    cols, rows = int(match[1]), int(match[2] or match[1])
    # 100 entities is a conservative cross-client composition budget.
    if not (2 <= cols <= 10 and 2 <= rows <= 10 and cols * rows <= 100):
        raise ValueError("От 2 до 10 столбцов и строк, максимум 100 ячеек.")
    return cols, rows


def render_archive(raw, options, max_pixels):
    cols, rows = grid(f"{options['cols']}x{options['rows']}")
    image = ImageProcessor(None, max_pixels).decode(raw)
    size = cols * 100, rows * 100
    if options.get("mode", "pad") == "crop":
        canvas = ImageOps.fit(image, size, method=Image.Resampling.LANCZOS)
    else:
        fitted = ImageOps.contain(image, size, method=Image.Resampling.LANCZOS)
        canvas = Image.new("RGBA", size)
        canvas.paste(fitted, ((size[0] - fitted.width) // 2, (size[1] - fitted.height) // 2))
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_STORED) as output:
        for row in range(rows):
            for col in range(cols):
                tile = canvas.crop((col * 100, row * 100, (col + 1) * 100, (row + 1) * 100))
                data = io.BytesIO()
                tile.save(data, "WEBP", lossless=True, method=4)
                output.writestr(f"{row * cols + col}.webp", data.getvalue())
        # Checkerboard exposes transparency without changing the actual tiles.
        preview = Image.new("RGB", size, "#dddddd")
        draw = ImageDraw.Draw(preview)
        for y in range(0, size[1], 20):
            for x in range(0, size[0], 20):
                if (x // 20 + y // 20) % 2:
                    draw.rectangle((x, y, x + 19, y + 19), fill="#eeeeee")
        preview.paste(canvas, mask=canvas.getchannel("A"))
        draw = ImageDraw.Draw(preview)
        for x in range(100, size[0], 100):
            draw.line((x, 0, x, size[1]), fill="#ff395c", width=2)
        for y in range(100, size[1], 100):
            draw.line((0, y, size[0], y), fill="#ff395c", width=2)
        data = io.BytesIO()
        preview.save(data, "PNG")
        output.writestr("preview.png", data.getvalue())
    return archive.getvalue()
