"""Optional real ONNX smoke test on scikit-image's bundled NASA astronaut image."""

import io
import os
from pathlib import Path

from PIL import Image
from skimage.data import astronaut

from services.background_remover import BackgroundRemover
from services.image_processor import PRESETS, ImageProcessor


def main():
    root = Path("data/smoke")
    root.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("U2NET_HOME", str(Path("data/models").resolve()))
    os.environ.setdefault("OMP_NUM_THREADS", "2")
    raw = io.BytesIO()
    Image.fromarray(astronaut()).save(raw, "PNG")
    processor = ImageProcessor(BackgroundRemover("u2net"))
    for mode in ("keep", "auto", "remove", "outline", "meme"):
        path = root / f"{mode}.png"
        path.write_bytes(processor.process(raw.getvalue(), PRESETS[mode]))
        with Image.open(path) as result:
            assert result.size == (100, 100)
            if PRESETS[mode].remove_bg or PRESETS[mode].padding:
                assert result.getchannel("A").getextrema()[0] < 255
            assert result.getchannel("A").getextrema()[1] > 0
        print(f"OK: {path}", flush=True)


if __name__ == "__main__":
    main()
