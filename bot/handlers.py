"""User-facing router: commands, link messages, the quality picker and cancel buttons."""

from __future__ import annotations

import html
import logging
import re
import secrets
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from aiogram import BaseMiddleware, Router
from aiogram.enums import ChatType, MessageEntityType
from aiogram.exceptions import TelegramForbiddenError
from aiogram.filters import Command, CommandStart
from aiogram.filters.callback_data import CallbackData
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    CallbackQuery,
    Chat,
    ErrorEvent,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    TelegramObject,
    User,
)

from . import cleanup, pipeline, playlist, tag_editor
from .admin import stop_user_work
from .context import Ctx
from .models import DownloadError, MediaRef, Probe, Quality
from .sources import Mode, SourceRule

log = logging.getLogger(__name__)
router = Router(name="user")

START_TEXT = (
    "👋 Send me a link and I'll send the file back, or type a song or video name to search.\n\n"
    "Works with YouTube, Instagram, SoundCloud, Spotify tracks, albums and playlists, and most other video sites. "
    "/help for details."
)
HELP_TEXT = (
    "<b>How it works</b>\n"
    "Send a link, or several in one message.\n\n"
    "• <b>Search</b>: type a song or video name (or /search name), choose 🎵 Songs, ▶️ YouTube or "
    "☁️ SoundCloud, and tap results to get them.\n"
    "• <b>YouTube</b> and other sites: pick a quality, 🎵 Audio, or 🎛 Audio · custom tags "
    "to set title, artist, album, year, cover and format.\n"
    "• <b>Instagram</b>: every photo and video of the post, reel or story.\n"
    "• <b>SoundCloud</b>: the track as audio.\n"
    "• <b>Spotify</b>: tracks, found on YouTube Music and tagged with Spotify's title, artist, album and cover. "
    "For an album or playlist, pick the tracks you want or download all (up to its first 100).\n\n"
    "⚡ marks formats that arrive instantly from cache.\n"
    "/cancel stops your downloads."
)
HINT_TEXT = (
    "Send me a link from YouTube, Instagram, SoundCloud, Spotify or another video site, "
    "or type a song or video name to search. /help"
)

_URL_RE = re.compile(r"(?:https?://|www\.)[^\s<>\"']+", re.IGNORECASE)
_SCHEME_RE = re.compile(r"^[a-z][a-z0-9+.-]*:", re.IGNORECASE)
_TRAILING = ".,;:!?)]}>\"'»”’"


class AccessMiddleware(BaseMiddleware):
    """Private chats only; banned users are ignored and an allowlist, when set, is enforced."""

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        user: User | None = data.get("event_from_user")
        chat: Chat | None = data.get("event_chat")
        if user is None or chat is None or chat.type != ChatType.PRIVATE:
            return None
        ctx: Ctx = data["ctx"]
        if not ctx.settings.is_allowed(user.id):
            if isinstance(event, Message):
                await event.answer("This bot is private.")
            elif isinstance(event, CallbackQuery):
                await pipeline.answer(event, "This bot is private.", alert=True)
            return None
        if await ctx.db.touch_user(user.id, user.username, user.full_name):
            return None
        return await handler(event, data)


async def on_error(event: ErrorEvent, ctx: Ctx) -> bool:
    update = event.update
    user = (update.message and update.message.from_user) or (
        update.callback_query and update.callback_query.from_user
    )
    await ctx.alerts.error(
        f"handler:{type(event.exception).__name__}", "Unhandled error in an update handler", event.exception,
        user=user.id if user else None, update=update.update_id,
    )
    return True


# Commands


@router.message(CommandStart())
async def cmd_start(message: Message) -> None:
    await message.answer(START_TEXT)


@router.message(Command("help"))
async def cmd_help(message: Message) -> None:
    await message.answer(HELP_TEXT)


@router.message(Command("cancel"))
async def cmd_cancel(message: Message, ctx: Ctx, state: FSMContext, event_from_user: User) -> None:
    n = await stop_user_work(ctx, event_from_user.id)
    await state.clear()
    await message.answer(f"✖ Cancelled {n} download{'s' if n != 1 else ''}." if n else "Nothing to cancel.")


@router.callback_query(pipeline.CancelJob.filter())
async def on_cancel_job(
    cb: CallbackQuery, callback_data: pipeline.CancelJob, ctx: Ctx, event_from_user: User
) -> None:
    if ctx.jobs.cancel(callback_data.job_id, user_id=event_from_user.id):
        await pipeline.answer(cb, "Cancelling…")
    else:
        await pipeline.answer(cb, "This download has already finished.")


# Links


def extract_urls(message: Message) -> list[str]:
    if message.text is not None:
        text, entities = message.text, message.entities
    else:
        text, entities = message.caption or "", message.caption_entities
    found: list[str] = []
    for e in entities or []:
        if e.type == MessageEntityType.URL:
            found.append(e.extract_from(text))
        elif e.type == MessageEntityType.TEXT_LINK and e.url:
            found.append(e.url)
    if not found:
        found = [m.group().rstrip(_TRAILING) for m in _URL_RE.finditer(text)]
    urls = (u.strip() for u in found)
    # Keep http(s) and scheme-less links ("youtu.be/…"); drop mailto:, tg: and the like.
    return list(dict.fromkeys(u for u in urls if u and (u.lower().startswith(("http://", "https://")) or not _SCHEME_RE.match(u))))


@router.message()
async def on_message(message: Message, ctx: Ctx, event_from_user: User) -> None:
    urls = extract_urls(message)
    if not urls:
        await message.answer(HINT_TEXT)
        return
    limit = ctx.settings.max_links_per_message
    notes: list[int] = []
    if len(urls) > limit:
        notes.append((await message.reply(f"Only the first {limit} links are handled.")).message_id)
        urls = urls[:limit]
    cleanup.track(message.chat.id, message.message_id, expected=len(urls), extra=notes)
    for url in urls:
        label = f"<code>{html.escape(pipeline.truncate(url, 80))}</code>: " if len(urls) > 1 else ""
        ctx.spawn(
            start_url(ctx, user_id=event_from_user.id, chat_id=message.chat.id, reply_to=message.message_id,
                      url=url, label=label),
            name="link",
        )


async def start_url(
    ctx: Ctx, *, user_id: int, chat_id: int, reply_to: int, url: str, audio: bool = False, label: str = ""
) -> None:
    """Handles a link as if the user sent it. `audio` skips the quality picker; `label` prefixes a refusal."""

    async def reply(text: str) -> None:
        await ctx.bot.send_message(chat_id, text, reply_parameters=pipeline.reply_params(reply_to))

    try:
        try:
            rule, ref = ctx.sources.match(url)
        except DownloadError as e:
            await reply(label + pipeline.failure_text(e))
            return
        if rule.mode is Mode.LIST:
            await playlist.open_list(ctx, rule, ref, user_id=user_id, chat_id=chat_id, reply_to=reply_to)
            return
        if rule.mode is Mode.PICK and not audio:
            await _open_picker(ctx, rule, ref, user_id=user_id, chat_id=chat_id, reply_to=reply_to)
            return
        fmt, flow = ("audio", pipeline.audio_flow) if rule.mode is Mode.PICK else pipeline.FLOWS[rule.mode]
        if await pipeline.send_from_cache(ctx, rule, ref, fmt, user_id=user_id, chat_id=chat_id, request_id=reply_to):
            return
        await pipeline.enqueue(
            ctx, rule=rule, ref=ref, fmt=fmt, user_id=user_id, chat_id=chat_id, reply_to=reply_to, flow=flow,
        )
    except TelegramForbiddenError:
        log.info("user %s blocked the bot", user_id)
    except Exception as e:
        await ctx.alerts.error(f"link:{type(e).__name__}", "Link handling crashed", e, user=user_id)
        try:
            await reply(pipeline.GENERIC_FAILURE)
        except Exception:
            pass


# Quality picker


class PickCb(CallbackData, prefix="pk"):
    t: str  # picker token
    a: str  # "v" video quality, "a" audio, "c" audio with custom tags, "x" dismiss
    i: int = 0  # quality index for "v"


@dataclass(slots=True, eq=False)
class Picker:
    rule: SourceRule
    ref: MediaRef
    probe: Probe
    user_id: int
    chat_id: int
    message_id: int
    reply_to: int
    created_at: float = field(default_factory=time.monotonic)


_pickers: dict[str, Picker] = {}


def fmt_duration(seconds: float | None) -> str | None:
    if not seconds:
        return None
    h, rest = divmod(int(round(seconds)), 3600)
    m, s = divmod(rest, 60)
    return f"{h}:{m:02}:{s:02}" if h else f"{m}:{s:02}"


async def _open_picker(
    ctx: Ctx, rule: SourceRule, ref: MediaRef, *, user_id: int, chat_id: int, reply_to: int
) -> None:
    status = await ctx.bot.send_message(chat_id, "🔎 Reading formats…", reply_parameters=pipeline.reply_params(reply_to))
    try:
        probe = await ctx.downloader.probe(rule, ref.url)
    except Exception as e:
        await pipeline.lookup_failed(
            ctx, rule, ref, "probe", e, user_id=user_id, chat_id=chat_id, message_id=status.message_id,
            what="Reading formats",
        )
        return

    token = secrets.token_urlsafe(6)
    picker = Picker(rule, ref, probe, user_id, chat_id, status.message_id, reply_to)
    _pickers[token] = picker
    text, markup = await _picker_view(ctx, token, picker)
    await pipeline.edit_message(ctx.bot, chat_id, status.message_id, text, markup)


async def _picker_view(ctx: Ctx, token: str, p: Picker) -> tuple[str, InlineKeyboardMarkup]:
    info = p.probe.info
    lines = [f"<b>{pipeline.link(info.webpage_url or p.ref.url, pipeline.truncate(info.title, 200))}</b>"]
    meta = [html.escape(m) for m in (info.uploader, fmt_duration(info.duration)) if m]
    if meta:
        lines.append(" · ".join(meta))

    def button(text: str, action: str, i: int = 0) -> InlineKeyboardButton:
        return InlineKeyboardButton(text=text, callback_data=PickCb(t=token, a=action, i=i).pack())

    keys = [p.ref.cache_key(q.key) for q in p.probe.qualities] + [p.ref.cache_key("audio")]
    cached = await ctx.db.cached_keys(keys)

    def bolt(fmt: str) -> str:
        return "⚡ " if p.ref.cache_key(fmt) in cached else ""

    videos = [button(bolt(q.key) + q.label, "v", i) for i, q in enumerate(p.probe.qualities)]
    rows = [videos[i : i + 2] for i in range(0, len(videos), 2)]
    if p.probe.has_audio:
        rows.append([button(bolt("audio") + "🎵 Audio", "a"), button("🎛 Audio · custom tags", "c")])
    rows.append([button("✖ Cancel", "x")])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


def _picker_expired(ctx: Ctx, p: Picker) -> bool:
    return time.monotonic() - p.created_at > ctx.settings.picker_ttl


async def _expire_picker(ctx: Ctx, token: str) -> None:
    if (p := _pickers.pop(token, None)) is not None:
        await pipeline.edit_message(ctx.bot, p.chat_id, p.message_id, pipeline.EXPIRED_TEXT)


async def expire_pickers(ctx: Ctx) -> None:
    for token, p in list(_pickers.items()):
        if _picker_expired(ctx, p):
            await _expire_picker(ctx, token)


@router.callback_query(PickCb.filter())
async def on_pick(cb: CallbackQuery, callback_data: PickCb, ctx: Ctx, state: FSMContext) -> None:
    token, action = callback_data.t, callback_data.a
    p = _pickers.get(token)
    if p is None or _picker_expired(ctx, p):
        await pipeline.answer(cb, pipeline.EXPIRED_POPUP)
        await _expire_picker(ctx, token)
        return
    if action == "x":
        _pickers.pop(token, None)
        await pipeline.answer(cb)
        await pipeline.delete_message(ctx.bot, p.chat_id, p.message_id)
        return

    quality: Quality | None = None
    if action == "v" and 0 <= callback_data.i < len(p.probe.qualities):
        quality = p.probe.qualities[callback_data.i]
        fmt = quality.key
    elif action in ("a", "c") and p.probe.has_audio:
        fmt = "audio"
    else:
        await pipeline.answer(cb)
        return

    _pickers.pop(token, None)  # taken before any await, so a double tap can't start two jobs
    if action != "c" and await pipeline.send_from_cache(
        ctx, p.rule, p.ref, fmt, user_id=p.user_id, chat_id=p.chat_id, request_id=p.reply_to
    ):
        await pipeline.answer(cb)
        await pipeline.delete_message(ctx.bot, p.chat_id, p.message_id)
        return
    if not ctx.jobs.can_submit(p.user_id):
        _pickers[token] = p
        await pipeline.answer(cb, pipeline.queue_full_text(ctx, p.user_id), alert=True)
        return
    await pipeline.answer(cb)

    if action == "c":
        await tag_editor.open_editor(
            ctx, state, rule=p.rule, ref=p.ref, probe=p.probe, user_id=p.user_id, chat_id=p.chat_id,
            message_id=p.message_id, reply_to=p.reply_to,
        )
        return
    await pipeline.enqueue(
        ctx, rule=p.rule, ref=p.ref, fmt=fmt, user_id=p.user_id, chat_id=p.chat_id, reply_to=p.reply_to,
        flow=pipeline.video_flow if quality else pipeline.audio_flow, status_message_id=p.message_id,
        data={"quality": quality} if quality else None,
    )

