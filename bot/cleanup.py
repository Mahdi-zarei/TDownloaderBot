"""Removes a request's messages once everything it asked for has been delivered, so the chat keeps only the files.

A request is the user's message (links or a search) plus bot messages that only make sense next to it. Status
messages are removed by their own flows; after a failure the request and its replies stay, to show what happened.
A finished playlist or album counts as delivered if any of its tracks was: its summary links it and names the rest.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter

log = logging.getLogger(__name__)

MAX_AGE = 48 * 3600  # Telegram lets bots delete messages for 48 hours
MAX_FLOOD_WAIT = 60


@dataclass(eq=False, slots=True)
class _Request:
    message_ids: list[int]
    expected: int | None  # None while open: a search takes picks until it is closed
    delivered: int = 0
    created: float = field(default_factory=time.monotonic)


_requests: dict[tuple[int, int], _Request] = {}


def track(chat_id: int, message_id: int, *, expected: int | None, extra: Iterable[int] = ()) -> None:
    """Starts tracking the user's message `message_id`; `extra` are bot messages removed along with it."""
    _requests[(chat_id, message_id)] = _Request([message_id, *extra], expected)


async def delivered(bot: Bot, chat_id: int, message_id: int | None) -> None:
    """Counts one delivered item of the request; removes it once it has everything it asked for."""
    if message_id is None or (r := _requests.get((chat_id, message_id))) is None:
        return
    r.delivered += 1
    if r.expected is not None and r.delivered >= r.expected:
        await _remove(bot, chat_id, message_id)


async def close(bot: Bot, chat_id: int, message_id: int) -> bool:
    """Ends an open request: removed now if anything was delivered (True), else at its next delivery."""
    if (r := _requests.get((chat_id, message_id))) is None:
        return False
    if r.delivered:
        await _remove(bot, chat_id, message_id)
        return True
    r.expected = 1
    return False


async def retry_flood[T](call: Callable[[], Awaitable[T]]) -> T:
    """Repeats a call once after flood control, which a long playlist can hit right before its messages are removed."""
    try:
        return await call()
    except TelegramRetryAfter as e:
        if e.retry_after > MAX_FLOOD_WAIT:
            raise
        await asyncio.sleep(e.retry_after)
    return await call()


async def _remove(bot: Bot, chat_id: int, message_id: int) -> None:
    if (r := _requests.pop((chat_id, message_id), None)) is None:
        return
    try:
        await retry_flood(lambda: bot.delete_messages(chat_id, r.message_ids))
    except (TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter) as e:
        log.debug("cleanup of %s/%s failed: %s", chat_id, message_id, e)


def expire() -> None:
    cutoff = time.monotonic() - MAX_AGE
    for key, r in list(_requests.items()):
        if r.created < cutoff:
            del _requests[key]
