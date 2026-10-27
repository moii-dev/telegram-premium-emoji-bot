import asyncio
import json
import os
import sys
from pathlib import Path

from services.task_files import spawn_process, task_directory


async def run_cpu(raw, settings, operation="image", options=None):
    """Cancellation waits for the child to exit before releasing a scheduler slot."""
    with task_directory(settings) as name:
        directory = Path(name)
        # Do not let a cancelled to_thread write race TemporaryDirectory cleanup.
        (directory / "input").write_bytes(raw)
        config = {
            "operation": operation,
            "model": settings.rembg_model,
            "max_pixels": settings.max_image_pixels,
            "options": options if isinstance(options, dict) else options.dict() if options else {},
        }
        (directory / "config.json").write_text(json.dumps(config))
        env = dict(os.environ, OMP_NUM_THREADS="1", OPENBLAS_NUM_THREADS="1", MKL_NUM_THREADS="1")
        process = await spawn_process(
            sys.executable,
            "-m",
            "services.cpu_worker",
            str(directory.resolve()),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            env=env,
        )
        try:
            await process.wait()
        except BaseException:
            if process.returncode is None:
                process.kill()
            await process.wait()
            raise
        if process.returncode:
            raise ValueError("Не удалось обработать файл в фоновом процессе.")
        return await asyncio.to_thread((directory / "output").read_bytes)
