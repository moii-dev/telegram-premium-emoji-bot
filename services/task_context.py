"""Context propagated to conversion, database and Telegram request boundaries."""

from contextvars import ContextVar

current_task = ContextVar("processing_task", default=None)
