"""Suppress stock Uvicorn's access echo at the matched frame response boundary.

Both Uvicorn HTTP transports log synchronously during ``http.response.start``.
Independent proxies, custom transports and host diagnostics are outside this
boundary. Do not inspect, redact or retain request or LogRecord fields here.
"""
from __future__ import annotations

import asyncio
import logging
from contextvars import ContextVar
from threading import Lock
from weakref import ReferenceType, ref

from starlette.types import Message, Send

_access = logging.getLogger("uvicorn.access")
_install_lock = Lock()
_sending: ContextVar[ReferenceType[asyncio.Task[object]] | None] = ContextVar("private_frame_send", default=None)


def _current_task() -> asyncio.Task[object] | None:
    try:
        return asyncio.current_task()
    except RuntimeError:
        return None  # No asyncio loop (e.g. a different ASGI host or logging thread).


def _public_access(_record: logging.LogRecord) -> bool:
    owner = _sending.get()
    # New tasks can inherit a ContextVar. Suppress only the actual sending task
    # and never keep it (or its request) alive in a copied context.
    return owner is None or (task := owner()) is None or task is not _current_task()


async def send_private_frame_start(send: Send, message: Message) -> None:
    """Forward one already-matched frame response start, with its status intact."""
    task = _current_task()
    if task is None:
        await send(message)
        return

    # Uvicorn may configure logging *after* importing the app. Filter the
    # emitting logger, not a particular handler. addFilter deduplicates by
    # identity; serialize the check/add across app instances and loop threads.
    with _install_lock:
        _access.addFilter(_public_access)
    token = _sending.set(ref(task))
    try:
        await send(message)
    finally:
        _sending.reset(token)
