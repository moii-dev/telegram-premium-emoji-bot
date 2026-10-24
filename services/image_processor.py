import io
import warnings
from dataclasses import asdict, dataclass

import cv2
import numpy as np
from PIL import Image, ImageEnhance, ImageFilter, ImageOps, UnidentifiedImageError


@dataclass(frozen=True)
class Options:
    mode: str = "auto"
    remove_bg: bool = True
    outline: str = "white"
    thickness: int = 0
    padding: int = 5
    scale: float = 1.0

    def __post_init__(self):
        if self.mode not in {"auto", "keep", "outline", "meme", "manual"}:
            raise ValueError("Неизвестный режим.")
        if self.outline not in {"white", "black"} or not 0 <= self.thickness <= 5:
            raise ValueError("Неверная обводка.")
        if not 0 <= self.padding <= 20 or not 0.5 <= self.scale <= 1.5:
            raise ValueError("Неверные масштаб или отступы.")

    def dict(self):
        return asdict(self)


PRESETS = {
    "auto": Options(),
    "keep": Options(mode="keep", remove_bg=False),
    "outline": Options(mode="outline", thickness=2),
    "meme": Options(mode="meme", padding=1),
}


class ImageProcessor:
    VERSION = "4"

    def __init__(self, remover, max_pixels=24_000_000):
        self.remover = remover
        self.max_pixels = max_pixels

    def decode(self, raw):
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error", Image.DecompressionBombWarning)
                with Image.open(io.BytesIO(raw)) as image:
                    if image.format not in {"JPEG", "PNG", "WEBP"}:
                        raise ValueError("Поддерживаются только JPEG, PNG и WEBP.")
                    if image.width * image.height > self.max_pixels:
                        raise ValueError("Слишком много пикселей. Уменьшите изображение.")
                    if getattr(image, "n_frames", 1) != 1:
                        raise ValueError("Отправьте статичное изображение.")
                    image.load()
                    result = ImageOps.exif_transpose(image).convert("RGBA")
                    return result
        except (
            UnidentifiedImageError,
            OSError,
            Image.DecompressionBombError,
            Image.DecompressionBombWarning,
        ) as exc:
            raise ValueError("Файл повреждён или не является допустимым изображением.") from exc

    @staticmethod
    def face_crop(image):
        rgb = np.asarray(image.convert("RGB"))
        detector = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_frontalface_default.xml")
        faces = detector.detectMultiScale(cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY), 1.1, 5, minSize=(24, 24))
        if len(faces) == 0:
            return image
        x, y, w, h = max(faces, key=lambda f: int(f[2]) * int(f[3]))
        side = min(max(w, h) * 1.65, image.width, image.height)
        left = max(0, min(x + w / 2 - side / 2, image.width - side))
        top = max(0, min(y + h / 2 - side / 2, image.height - side))
        return image.crop((round(left), round(top), round(left + side), round(top + side)))

    def process(self, raw, options):
        image = self.decode(raw)
        image.thumbnail((2048, 2048), Image.Resampling.LANCZOS)
        if options.mode == "meme":
            image = self.face_crop(image)
        if options.remove_bg and image.getextrema()[3][0] == 255:
            image = self.remover.remove(image)
            mask = (np.asarray(image.getchannel("A")) > 24).astype("uint8")
            count, _, stats, _ = cv2.connectedComponentsWithStats(mask)
            if count > 1:
                x, y, w, h, _ = max(stats[1:], key=lambda stat: int(stat[4]))
                margin = max(2, round(max(w, h) * 0.02))
                image = image.crop(
                    (
                        max(0, x - margin),
                        max(0, y - margin),
                        min(image.width, x + w + margin),
                        min(image.height, y + h + margin),
                    )
                )
        alpha = image.getchannel("A")
        bbox = alpha.point(lambda a: 255 if a > 8 else 0).getbbox()
        if bbox is None:
            raise ValueError("Объект не найден. Попробуйте режим без удаления фона.")
        image = image.crop(bbox)
        # Oversampling keeps strokes and alpha edges smooth at emoji scale.
        factor = 4
        room = 100 - 2 * (options.padding + options.thickness)
        ratio = room * factor * options.scale / max(image.size)
        image = image.resize(
            (max(1, round(image.width * ratio)), max(1, round(image.height * ratio))),
            Image.Resampling.LANCZOS,
        )
        original_alpha = image.getchannel("A")
        image = ImageEnhance.Color(image).enhance(1.06)
        image = image.filter(ImageFilter.UnsharpMask(radius=1.2, percent=115, threshold=3))
        image.putalpha(original_alpha)
        canvas = Image.new("RGBA", (400, 400))
        canvas.alpha_composite(image, ((400 - image.width) // 2, (400 - image.height) // 2))
        if options.thickness:
            mask = canvas.getchannel("A").filter(ImageFilter.MaxFilter(options.thickness * factor * 2 + 1))
            stroke = Image.new("RGBA", canvas.size, options.outline)
            stroke.putalpha(mask)
            stroke.alpha_composite(canvas)
            canvas = stroke
        canvas = canvas.resize((100, 100), Image.Resampling.LANCZOS)
        result = io.BytesIO()
        canvas.save(result, "PNG", optimize=True)
        data = result.getvalue()
        if len(data) > 512 * 1024:
            raise ValueError("Готовое изображение превышает лимит 512 КиБ.")
        return data
