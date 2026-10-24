import asyncio
import gzip
import io
import json
from pathlib import Path

from services.image_processor import Options


def convert_tgs(raw):
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(raw)) as source:
            unpacked = source.read(2 * 1024**2 + 1)
        if len(unpacked) > 2 * 1024**2:
            raise ValueError()
        animation = json.loads(unpacked)
        w, h = animation["w"], animation["h"]
        fps = animation["fr"]
        if not (
            0 < w <= 4096
            and 0 < h <= 4096
            and fps in (30, 60)
            and 0 < (animation["op"] - animation["ip"]) / fps <= 3
        ):
            raise ValueError()

        # Reject features unsupported by Telegram's vector renderer.
        def validate(value):
            if isinstance(value, dict):
                if value.get("ty") in (1, 2, 5, "rp", "mm", "sr", "gs") or value.get("ddd"):
                    raise ValueError()
                if any(k in value for k in ("masksProperties", "ef", "tm")) or isinstance(
                    value.get("x"), str
                ):
                    raise ValueError()
                for child in value.values():
                    validate(child)
            elif isinstance(value, list):
                for child in value:
                    validate(child)

        validate(animation.get("layers", []))
        validate(animation.get("assets", []))
        # Telegram requires a 512x512 vector canvas; raster/video emoji use 100x100.
        scale = 512 / max(w, h)
        indices = [layer["ind"] for layer in animation["layers"]]
        parent = max(indices, default=0) + 1
        for layer in animation["layers"]:
            if "parent" not in layer:
                layer["parent"] = parent
        animation["layers"].insert(
            0,
            {
                "ty": 3,
                "ind": parent,
                "ip": animation["ip"],
                "op": animation["op"],
                "st": 0,
                "ks": {
                    "a": {"a": 0, "k": [0, 0, 0]},
                    "p": {"a": 0, "k": [(512 - w * scale) / 2, (512 - h * scale) / 2, 0]},
                    "s": {"a": 0, "k": [scale * 100, scale * 100, 100]},
                    "r": {"a": 0, "k": 0},
                    "o": {"a": 0, "k": 100},
                },
            },
        )
        animation.update(w=512, h=512)
        result = gzip.compress(json.dumps(animation, separators=(",", ":")).encode(), mtime=0)
        if len(result) > 64 * 1024:
            raise ValueError()
        return result
    except (OSError, EOFError, RecursionError, KeyError, TypeError, ValueError) as exc:
        raise ValueError(
            "TGS повреждён или содержит несовместимую Lottie-анимацию (лимит 3 с / 64 КиБ)."
        ) from exc


class StickerConverter:
    def __init__(self, processor, video):
        self.processor, self.video = processor, video

    async def convert(self, source, directory, kind):
        target = (
            Path(directory) / {"static": "emoji.png", "animated": "emoji.tgs", "video": "emoji.webm"}[kind]
        )
        if kind == "video":
            return await self.video.convert(source, target)
        raw = await asyncio.to_thread(Path(source).read_bytes)
        from services.task_context import current_task

        if current_task.get():
            from services.cpu_runner import run_cpu

            result = await run_cpu(
                raw,
                self.video.settings,
                operation="tgs" if kind == "animated" else "image",
                options=Options(),
            )
        else:
            result = await asyncio.to_thread(
                convert_tgs if kind == "animated" else lambda data: self.processor.process(data, Options()),
                raw,
            )
        # Small output; finish the write before cancellation can remove its directory.
        target.write_bytes(result)
        return target
