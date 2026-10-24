"""Temporary work stays on the same durable volume whose disk space we monitor."""

import tempfile

from services.task_context import current_task


def task_directory(settings):
    root = settings.data_dir / "scratch"
    root.mkdir(parents=True, exist_ok=True)
    context = current_task.get()
    jid = context["row"]["id"] if context else 0
    return tempfile.TemporaryDirectory(prefix=f"job-{jid}-", dir=root)
