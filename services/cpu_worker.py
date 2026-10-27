"""Isolated, cancellable CPU work. Invoked with python -m services.cpu_worker."""

import json
import sys
from pathlib import Path


def main():
    import cv2

    from services.background_remover import BackgroundRemover
    from services.image_processor import ImageProcessor, Options
    from services.sticker_converter import convert_tgs

    cv2.setNumThreads(1)
    directory = Path(sys.argv[1])
    config = json.loads((directory / "config.json").read_text())
    raw = (directory / "input").read_bytes()
    if config["operation"] == "mosaic":
        from services.mosaic_image import render_archive

        result = render_archive(raw, config["options"], config["max_pixels"])
    elif config["operation"] == "tgs":
        result = convert_tgs(raw)
    else:
        processor = ImageProcessor(BackgroundRemover(config["model"]), config["max_pixels"])
        result = (
            json.dumps(processor.analyze(raw)).encode()
            if config["operation"] == "analyze"
            else processor.process(raw, Options(**config["options"]))
        )
    (directory / "output").write_bytes(result)


if __name__ == "__main__":
    main()
