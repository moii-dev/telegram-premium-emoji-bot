"""Temporary work stays on the same durable volume whose disk space we monitor."""

import asyncio
import re
import shutil
import tempfile
from contextlib import contextmanager, suppress
from pathlib import Path

from services.task_context import current_task

_live = set()


async def spawn_process(*args, **kwargs):
    """Own the child even when cancellation arrives during process creation."""
    spawning = asyncio.create_task(asyncio.create_subprocess_exec(*args, **kwargs))
    try:
        return await asyncio.shield(spawning)
    except asyncio.CancelledError:
        with suppress(Exception):
            process = await spawning
            if process.returncode is None:
                process.kill()
            await process.communicate()
        raise


@contextmanager
def task_directory(settings):
    # Separate namespace: never sweep pre-audit files without approval.
    root = settings.data_dir / "scratch-v2"
    root.mkdir(parents=True, exist_ok=True)
    context = current_task.get()
    jid = context["row"]["id"] if context else 0
    with tempfile.TemporaryDirectory(prefix=f"job-{jid}-", dir=root) as name:
        path = Path(name).resolve()
        _live.add(path)
        try:
            yield name
        finally:
            _live.discard(path)


def cleanup_scratch(settings, active_ids=()):
    root = settings.data_dir / "scratch-v2"
    if not root.exists():
        return
    for path in root.iterdir():
        match = re.fullmatch(r"job-(\d+)-.*", path.name)
        if (match and path.is_dir() and not path.is_symlink()
                and path.resolve().parent == root.resolve() and path.resolve() not in _live
                and int(match[1]) not in active_ids):
            shutil.rmtree(path)
