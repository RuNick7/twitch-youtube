"""Черновики TikTok, предпросмотр в Telegram и очередь отправки в Buffer."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from html import escape
from pathlib import Path
from tempfile import TemporaryDirectory

from aiogram.exceptions import TelegramAPIError
from aiogram.filters.callback_data import CallbackData
from aiogram.types import FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup, ReplyParameters
from sqlalchemy import and_, or_, select, text, update

from .buffer import BufferClient, BufferError, PostRejected, Target, is_queue_limit
from .clips import Clip, choose, clip_url, parse_clip, parse_clip_slug
from .config import BufferAccount
from .context import App
from .db import TikTokDraft, as_utc, find_streamer, utcnow
from .shorts import clip_context, clip_skip_reason
from .tiktok_media import LANDSCAPE, PORTRAIT, render_tiktok
from .tools import ToolError, download_clip
from .twitch import client_id, clip_details
from .ui import local_time

log = logging.getLogger(__name__)

CAPTION_LIMIT = 2200
LAYOUTS = {LANDSCAPE: "16:9", PORTRAIT: "9:16"}
SOURCE_NAMES = {"5opka": "5opka", "zakvielchannel": "Заквиель", "t2x2": "T2x2"}
ACTIVE = ("confirmed", "creating", "queued")
IN_FLIGHT = ("preparing", "review", "confirmed", "creating")
LABELS = {
    "preparing": "готовится предпросмотр",
    "review": "готовится автоматическая отправка",
    "confirmed": "готовится отправка в Buffer",
    "creating": "проверяется результат отправки в Buffer",
    "queued": "в очереди Buffer",
    "published": "опубликован",
    "rejected": "отклонён",
    "failed": "завершился ошибкой",
    "deferred": "отложен до свободного слота Buffer",
}
BEFORE_SLOT = timedelta(minutes=5)
AFTER_SLOT = timedelta(minutes=1)
PREPARE_BEFORE_SLOT = timedelta(minutes=20)
SCHEDULE_REFRESH = timedelta(hours=6)


class TikTokAction(CallbackData, prefix="tt"):
    action: str
    draft_id: int
    revision: int


def caption_prefix(login: str) -> str:
    return f"Twitch: {login} #{login}"


def caption_text(login: str, value: str) -> str:
    prefix = caption_prefix(login)
    value = value.strip()
    if value == prefix or (value.startswith(prefix) and value[len(prefix)].isspace()):
        value = value[len(prefix):].strip()
    return f"{prefix}\n{value}" if value else prefix


def _known_clip(draft: TikTokDraft) -> Clip:
    return Clip(
        draft.clip_id, draft.slug, "", 0, draft.duration,
        vod_id=draft.source_vod_id, vod_offset=draft.vod_offset,
    )


def _auto_retryable(draft: TikTokDraft) -> bool:
    return draft.post_id is None and (
        draft.status == "deferred" or (draft.status == "failed" and is_queue_limit(draft.error))
    )


def _next_post_check(
    now: datetime, status: str, due_at: datetime | None, updated_at: datetime | None = None,
) -> datetime:
    if status == "scheduled":
        if due_at is None:
            return now + timedelta(hours=1)
        before_slot = due_at - BEFORE_SLOT
        if now < before_slot:
            return before_slot
        after_slot = due_at + AFTER_SLOT
        if now < after_slot:
            return after_slot
    since = (updated_at or due_at) if status == "sending" else due_at
    if since is None or since > now:
        return now + timedelta(minutes=5)
    elapsed = now - since
    if elapsed < timedelta(minutes=5):
        return now + timedelta(minutes=1)
    if elapsed < timedelta(hours=1):
        return now + timedelta(minutes=10)
    if elapsed < timedelta(days=1):
        return now + timedelta(hours=1)
    return now + timedelta(hours=6)


class TikTok:
    def __init__(self, app: App):
        self.app = app
        self.accounts = app.settings.tiktok_accounts
        self.wake = asyncio.Event()

    def _account(self, login: str) -> BufferAccount:
        account = self.accounts.get(login)
        if account is None:
            raise BufferError(f"заполните настройки Buffer для {login} в .env")
        if any(
            other.channel_id == account.channel_id or other.api_key == account.api_key
            for name, other in self.accounts.items() if name != login
        ):
            raise BufferError(f"ключ или канал Buffer для {login} также назначен другому стримеру")
        return account

    def _buffer(self, account: BufferAccount) -> BufferClient:
        return BufferClient(self.app.http, account.api_key.get_secret_value())

    def _account_for_draft(self, draft: TikTokDraft) -> BufferAccount:
        legacy = self.app.settings.legacy_buffer_account
        if draft.source_login is None and legacy.configured and (
            legacy.organization_id, legacy.channel_id
        ) == (draft.buffer_org_id, draft.buffer_channel_id):
            return legacy
        return self._account(draft.login)

    async def manual(self, link: str) -> tuple[TikTokDraft, bool]:
        slug = parse_clip_slug(link)
        if not slug:
            raise ValueError("пришлите ссылку на клип Twitch")
        node = await clip_details(self.app.http, slug, await client_id())
        login = str((node.get("broadcaster") or {}).get("login") or "").lower()
        if login not in SOURCE_NAMES:
            raise ValueError("нужен клип 5opka, Заквиеля или T2x2")
        self._account(login)
        clip = parse_clip(node)
        if not clip:
            raise ValueError("Twitch не вернул метаданные клипа")
        if reason := await self._skip_reason(login, clip):
            raise ValueError(reason)
        draft, created = await self._add(login, clip)
        parked = draft.source_login is None and draft.status in ("preparing", "review")
        retryable = draft.status in ("failed", "deferred") and draft.post_id is None
        if not created and draft.clip_id == clip.id and (parked or retryable):
            created = await self._change(
                draft, source_login=login, status="preparing", revision=draft.revision + 1, asset_id=None, media_checks=0,
                auto_slot_at=None, create_started_at=None, error=None, notice=None, next_at=utcnow(),
            )
        return draft, created

    async def discover(self, login: str, load_clips: Callable[[], Awaitable[list[Clip]]]) -> datetime:
        """Готовит один свежий клип перед ближайшим свободным слотом и возвращает срок следующей проверки."""
        now = utcnow()
        retry = now + timedelta(minutes=5)
        account = self._account(login)
        async with self.app.sessions() as session:
            streamer = await find_streamer(session, login)
            if streamer and streamer.removed_at:
                return now + SCHEDULE_REFRESH
            known = (await session.scalars(select(TikTokDraft).where(self._source_rows(login)))).all()
        if any(draft.source_login == login and draft.status in IN_FLIGHT for draft in known):
            return retry
        queue = await self._buffer(account).queue(account.organization_id, account.channel_id)
        if queue.full:
            return queue.capacity_check_at(now)
        slot = queue.next_slot(now)
        if slot is None:
            return now + SCHEDULE_REFRESH
        if slot > now + PREPARE_BEFORE_SLOT:
            return min(slot - PREPARE_BEFORE_SLOT, now + SCHEDULE_REFRESH)

        clips = await load_clips()
        claimed = [_known_clip(draft) for draft in known if not _auto_retryable(draft)]
        candidates = choose(clips, self.app.settings.tiktok_min_views, claimed)
        candidates.sort(key=lambda clip: as_utc(clip.created_at) if clip.created_at else now - timedelta(days=8),
                        reverse=True)
        for clip in candidates:
            if not await self._skip_reason(login, clip):
                await self._add(login, clip, auto_slot_at=slot)
                break
        return retry

    async def _skip_reason(self, login: str, clip: Clip) -> str | None:
        async with self.app.sessions() as session:
            streamer = await find_streamer(session, login)
        settings = self.app.config(streamer) if streamer else self.app.settings
        title, covering = await clip_context(self.app, login, clip)
        return clip_skip_reason(settings, clip, title, covering)

    @staticmethod
    def _source_rows(login: str):
        current = TikTokDraft.source_login == login
        return or_(current, TikTokDraft.source_login.is_(None)) if login == "5opka" else current

    async def _add(self, login: str, clip: Clip, *, auto_slot_at: datetime | None = None) -> tuple[TikTokDraft, bool]:
        async with self.app.sessions() as session, session.begin():
            # Сериализуем проверку пересечения и вставку, в том числе для двух разных slug.
            await session.execute(text("BEGIN IMMEDIATE"))
            if auto_slot_at is not None:
                taken = await session.scalar(select(TikTokDraft).where(
                    TikTokDraft.source_login == login,
                    or_(
                        TikTokDraft.status.in_(IN_FLIGHT),
                        and_(TikTokDraft.auto_slot_at == auto_slot_at, TikTokDraft.status.in_(("queued", "published"))),
                    ),
                ).limit(1))
                if taken:
                    return taken, False
            stored = (await session.scalars(select(TikTokDraft).where(or_(
                TikTokDraft.clip_id == clip.id,
                and_(self._source_rows(login), TikTokDraft.source_vod_id == clip.vod_id) if clip.span else False,
            )))).all()
            deferred = None
            for draft in stored:
                if auto_slot_at is not None and _auto_retryable(draft):
                    if draft.clip_id == clip.id:
                        deferred = draft
                    continue
                if not choose([clip], 0, [_known_clip(draft)]):
                    return draft, False
            if deferred is None:
                draft = TikTokDraft(
                    source_login=login, clip_id=clip.id, slug=clip.slug, source_vod_id=clip.vod_id,
                    vod_offset=clip.vod_offset, duration=clip.duration, auto_slot_at=auto_slot_at,
                    caption=caption_text(login, clip.title)[:CAPTION_LIMIT],
                )
                session.add(draft)
            else:
                draft = deferred
                draft.source_login, draft.auto_slot_at = login, auto_slot_at
                draft.status, draft.revision, draft.next_at = "preparing", draft.revision + 1, utcnow()
                draft.asset_id, draft.media_checks, draft.create_started_at = None, 0, None
                draft.error, draft.notice = None, None
        self.wake.set()
        return draft, True

    async def get(self, draft_id: int) -> TikTokDraft | None:
        async with self.app.sessions() as session:
            return await session.get(TikTokDraft, draft_id)

    def file(self, draft: TikTokDraft) -> Path:
        return self.app.settings.data_dir / "tiktok" / f"{draft.id}-{draft.layout}.mp4"

    @staticmethod
    def can_edit(draft: TikTokDraft) -> bool:
        return bool(draft.source_login and draft.status == "review" and as_utc(draft.next_at) > utcnow())

    async def edit(self, draft: TikTokDraft, **values) -> bool:
        if not self.can_edit(draft):
            return False
        return await self._change(
            draft, **values, status="preparing", revision=draft.revision + 1, next_at=utcnow(),
        )

    async def reject(self, draft: TikTokDraft) -> bool:
        if not self.can_edit(draft) or not await self._change(draft, status="rejected"):
            return False
        self._remove_files(draft.id)
        return True

    async def _change(self, draft: TikTokDraft, **values) -> bool:
        async with self.app.sessions() as session, session.begin():
            result = await session.execute(
                update(TikTokDraft).where(
                    TikTokDraft.id == draft.id, TikTokDraft.status == draft.status, TikTokDraft.revision == draft.revision,
                    TikTokDraft.asset_id == draft.asset_id, TikTokDraft.notice == draft.notice,
                ).values(**values)
            )
        if result.rowcount:
            self.wake.set()
        return bool(result.rowcount)

    async def run(self) -> None:
        while True:
            self.wake.clear()
            try:
                if await self.tick():
                    continue
            except Exception:
                log.exception("Не удалось обработать очередь TikTok")
            try:
                await asyncio.wait_for(self.wake.wait(), timeout=5)
            except asyncio.TimeoutError:
                pass

    async def tick(self) -> bool:
        async with self.app.sessions() as session:
            draft = await session.scalar(
                select(TikTokDraft)
                .where(TikTokDraft.next_at <= utcnow(), or_(
                    TikTokDraft.status.in_(ACTIVE),
                    TikTokDraft.notice.is_not(None),
                    and_(TikTokDraft.source_login.is_not(None), TikTokDraft.status.in_(("preparing", "review"))),
                ))
                .order_by(TikTokDraft.status == "preparing", TikTokDraft.next_at, TikTokDraft.id).limit(1)
            )
        if draft is None:
            return False
        if draft.notice:
            await self._notify(draft)
            return True
        steps = {
            "preparing": self._prepare,
            "review": self._queue_after_preview,
            "confirmed": self._send_to_buffer,
            "creating": self._reconcile,
            "queued": self._poll_post,
        }
        try:
            await steps[draft.status](draft)
        except Exception as exc:
            if not isinstance(exc, (BufferError, ToolError, OSError, TelegramAPIError)):
                log.exception("Неожиданный сбой обработки TikTok #%s", draft.id)
            if draft.status in ("creating", "queued"):
                log.warning("TikTok #%s: %s", draft.id, exc)
                if draft.status == "creating" and not draft.error:
                    await self._await_reconciliation(draft, str(exc))
                else:
                    now = utcnow()
                    retry = now + timedelta(minutes=5)
                    if draft.status == "queued":
                        due_at = as_utc(draft.due_at) if draft.due_at else None
                        retry = max(retry, _next_post_check(now, "scheduled", due_at))
                    await self._change(draft, next_at=retry)
            else:
                await self._fail(draft, str(exc))
        return True

    async def _prepare(self, draft: TikTokDraft) -> None:
        now = utcnow()
        if draft.auto_slot_at is not None and as_utc(draft.auto_slot_at) <= now:
            await self._wait_for_slot(draft, now)
            return
        account = self._account(draft.login)
        target = await self._buffer(account).target(account.organization_id, account.channel_id)
        path = self.file(draft)
        if not path.is_file():
            path.parent.mkdir(parents=True, exist_ok=True)
            source = path.parent / f"{draft.id}-source.mp4"
            with TemporaryDirectory(prefix="render-", dir=path.parent) as temp:
                output = Path(temp) / "clip.mp4"
                if not source.is_file():
                    # yt-dlp также видит отдельный вертикальный монтаж Twitch. Берём общий кадр.
                    downloaded = Path(temp) / "source.mp4"
                    await download_clip(
                        clip_url(draft.slug), downloaded,
                        "best[format_id!^=portrait][height<=1080]/best[format_id!^=portrait]",
                    )
                    downloaded.replace(source)
                await render_tiktok(source, output, draft.layout)
                output.replace(path)

        window = self.app.settings.tiktok_edit_window_sec
        message_id = None
        if self.app.owner_id is not None and window:
            try:
                message_id = await self._preview(draft, target, window)
            except (OSError, TelegramAPIError):
                log.warning("Не удалось отправить предпросмотр TikTok #%s", draft.id, exc_info=True)
        saved = await self._change(
            draft, status="review" if message_id else "confirmed", tg_message_id=message_id, error=None,
            buffer_org_id=target.organization_id, buffer_channel_id=target.channel_id,
            target_service_id=target.service_id, target_name=target.name,
            next_at=utcnow() + timedelta(seconds=window if message_id else 0),
        )
        if saved and draft.tg_message_id and self.app.owner_id is not None:
            await self._drop_preview_buttons(draft)

    async def _queue_after_preview(self, draft: TikTokDraft) -> None:
        if await self._change(draft, status="confirmed", next_at=utcnow()):
            if draft.tg_message_id and self.app.owner_id is not None:
                self.app.spawn(self._drop_preview_buttons(draft))

    async def _drop_preview_buttons(self, draft: TikTokDraft) -> None:
        try:
            await self.app.bot.edit_message_reply_markup(
                chat_id=self.app.owner_id, message_id=draft.tg_message_id, reply_markup=None,
            )
        except TelegramAPIError:
            log.info("Не удалось снять кнопки со старой карточки TikTok #%s", draft.id)

    async def _preview(self, draft: TikTokDraft, target: Target, window: int) -> int:
        def button(label: str, action: str) -> InlineKeyboardButton:
            return InlineKeyboardButton(
                text=label, callback_data=TikTokAction(action=action, draft_id=draft.id, revision=draft.revision).pack(),
            )

        markup = InlineKeyboardMarkup(inline_keyboard=[
            [button(label, layout) for layout, label in LAYOUTS.items()],
            [button("Скачать MP4", "download"), button("Изменить подпись", "caption")],
            [button("Отклонить", "reject")],
        ])
        source_url = clip_url(draft.slug)
        name = SOURCE_NAMES[draft.login]
        heading = (
            f'🎬 TikTok #{draft.id} · {name} · {LAYOUTS[draft.layout]} · <a href="{source_url}">Исходник Twitch</a>'
        )
        card = (
            f"{escape(draft.caption)}\n\n{heading}\nАккаунт TikTok → <b>{escape(target.name)}</b>\n\n"
            f"На правки или отмену есть {window} с. Клип автоматически отправится, когда в очереди Buffer будет место."
        )
        fits_caption = len(card.encode("utf-16-le")) <= 2048
        message = await self.app.bot.send_video(
            self.app.owner_id, FSInputFile(self.file(draft)), supports_streaming=True,
            caption=card if fits_caption else heading, reply_markup=markup if fits_caption else None,
        )
        if not fits_caption:
            message = await self.app.bot.send_message(
                self.app.owner_id, card, reply_markup=markup, reply_parameters=ReplyParameters(message_id=message.message_id),
            )
        return message.message_id

    async def _send_to_buffer(self, draft: TikTokDraft) -> None:
        now = utcnow()
        auto_slot = as_utc(draft.auto_slot_at) if draft.auto_slot_at else None
        if auto_slot is not None and auto_slot <= now:
            await self._wait_for_slot(draft, now)
            return
        account = self._account_for_draft(draft)
        buffer = self._buffer(account)
        if draft.asset_id:
            asset = await buffer.asset(account.organization_id, draft.asset_id)
            if asset["status"] == "processing":
                if draft.media_checks >= 15:
                    raise BufferError("истекло время обработки видео в Buffer")
                delay = min(60, 10 * 2 ** draft.media_checks)
                await self._change(
                    draft, media_checks=draft.media_checks + 1, next_at=utcnow() + timedelta(seconds=delay),
                )
                return
            if asset["status"] != "ready" or asset.get("type") != "video":
                raise BufferError("Buffer не смог обработать видео")

        queue = await buffer.queue(account.organization_id, account.channel_id)
        target = queue.target
        if (target.organization_id, target.channel_id, target.service_id) != (
            draft.buffer_org_id, draft.buffer_channel_id, draft.target_service_id,
        ):
            raise BufferError("целевой аккаунт изменился после предпросмотра")
        now = utcnow()
        if queue.full:
            await self._wait_for_slot(draft, queue.capacity_check_at(now))
            return
        if auto_slot is not None and queue.next_slot(now) != auto_slot:
            await self._wait_for_slot(draft, now)
            return
        if draft.asset_id is None:
            asset = await buffer.upload(self.file(draft), target.organization_id)
            # Сохраняем ID до опроса медиа и создания поста, чтобы пережить перезапуск.
            if asset.get("status") == "failed":
                await self._fail(draft, "Buffer не смог обработать видео.", asset_id=asset["id"])
                return
            await self._change(
                draft, asset_id=asset["id"],
                next_at=utcnow() + timedelta(seconds=5 if asset.get("status") == "processing" else 0),
            )
            return

        started = utcnow()
        # Это единственный переход, после которого разрешён createPost. После сбоя выполняем только поиск.
        if not await self._change(
            draft, status="creating", create_started_at=started, next_at=started + timedelta(minutes=2),
        ):
            return
        draft.status = "creating"
        draft.create_started_at = started
        try:
            post = await buffer.create_post(target.channel_id, draft.caption, draft.asset_id)
            await self._accept_post(draft, post)
        except PostRejected as exc:
            if is_queue_limit(str(exc)):
                await self._wait_for_slot(draft, utcnow() + timedelta(minutes=5))
            else:
                await self._fail(draft, f"Buffer отклонил постановку в очередь: {exc}")
        except (BufferError, KeyError, TypeError, ValueError) as exc:
            log.warning("Ответ createPost для TikTok #%s не подтверждён: %s", draft.id, exc)
            await self._change(draft, next_at=utcnow())

    async def _wait_for_slot(self, draft: TikTokDraft, retry_at: datetime) -> None:
        await self._change(
            draft, status="deferred" if draft.auto_slot_at else "confirmed",
            asset_id=None, media_checks=0, create_started_at=None, next_at=retry_at,
        )

    async def _reconcile(self, draft: TikTokDraft) -> None:
        buffer = self._buffer(self._account_for_draft(draft))
        post = await buffer.find_post(
            draft.buffer_org_id, draft.buffer_channel_id, draft.asset_id,
            as_utc(draft.create_started_at) - timedelta(minutes=5),
        )
        if post:
            await self._accept_post(draft, post)
        elif not draft.error:
            await self._await_reconciliation(draft, "Buffer пока не подтвердил создание поста.")
        else:
            await self._change(draft, next_at=utcnow() + timedelta(minutes=5))

    async def _await_reconciliation(self, draft: TikTokDraft, reason: str) -> None:
        await self._change(draft, error=reason[:600], notice="uncertain", next_at=utcnow())

    async def _accept_post(self, draft: TikTokDraft, post: dict) -> None:
        if post.get("channelId") != draft.buffer_channel_id:
            raise BufferError("Buffer вернул пост из другого канала")
        if error := self._post_error(post):
            await self._fail(draft, error, post_id=post["id"])
            return
        due_at = datetime.fromisoformat(post["dueAt"]) if post.get("dueAt") else None
        await self._change(
            draft, status="queued", post_id=post["id"], due_at=due_at, notice="queued",
            error=None, next_at=utcnow(),
        )

    @staticmethod
    def _post_error(post: dict) -> str | None:
        if post["status"] == "error":
            return (post.get("error") or {}).get("message") or "Buffer сообщил об ошибке публикации"
        if post["status"] in ("draft", "needs_approval") or post.get("schedulingType") == "notification":
            return "Buffer не поставил пост в очередь автоматической публикации"
        if post["status"] not in ("scheduled", "sending", "sent"):
            raise BufferError(f"неизвестный статус поста в Buffer: {post['status']}")
        return None

    async def _poll_post(self, draft: TikTokDraft) -> None:
        buffer = self._buffer(self._account_for_draft(draft))
        post = await buffer.post(draft.post_id)
        if post.get("channelId") != draft.buffer_channel_id:
            raise BufferError("Buffer вернул пост из другого канала")
        if error := self._post_error(post):
            await self._fail(draft, error)
        elif post["status"] == "sent":
            await self._change(
                draft, status="published", external_link=post.get("externalLink"),
                notice="published", next_at=utcnow(),
            )
        else:
            due_at = as_utc(datetime.fromisoformat(post["dueAt"])) if post.get("dueAt") else None
            updated_at = as_utc(datetime.fromisoformat(post["updatedAt"])) if post.get("updatedAt") else None
            next_check = _next_post_check(utcnow(), post["status"], due_at, updated_at)
            await self._change(draft, due_at=due_at, next_at=next_check)

    async def _fail(self, draft: TikTokDraft, reason: str, **values) -> None:
        await self._change(draft, status="failed", notice="failed", error=reason[:600], next_at=utcnow(), **values)

    async def _notify(self, draft: TikTokDraft) -> None:
        title = f"TikTok #{draft.id} · {SOURCE_NAMES[draft.login]}"
        next_at = utcnow()
        if draft.notice == "queued":
            when = f" · {local_time(draft.due_at, self.app.tz)}" if draft.due_at else ""
            account = f" для {escape(draft.target_name)}" if draft.target_name else ""
            message = f"🗓 {title} поставлен в очередь Buffer{account}{when}."
        elif draft.notice == "published":
            link = draft.external_link
            url = f' <a href="{escape(link)}">Открыть в TikTok</a>' if link and link.startswith("https://") else ""
            message = f"✅ {title} опубликован по данным Buffer.{url}"
        elif draft.notice == "uncertain":
            message = f"🟡 {title}: Buffer пока не подтвердил создание поста. Продолжаю искать его в Buffer."
            next_at += timedelta(minutes=5)
        else:
            message = f"🔴 {title}: {escape(draft.error or 'ошибка')}"
            if draft.post_id is None:
                message += f"\nДля повторной подготовки: /tiktok {clip_url(draft.slug)}"
        notified = self.app.owner_id is None
        if not notified:
            try:
                notified = await self.app.notify(message, reply_to=draft.tg_message_id) is not None
            except TelegramAPIError as exc:
                log.warning("Не удалось отправить статус TikTok #%s в Telegram: %s", draft.id, exc)
        if notified:
            if draft.post_id:
                self._remove_files(draft.id)
            await self._change(draft, notice=None, next_at=next_at)
        else:
            await self._change(draft, next_at=utcnow() + timedelta(minutes=1))

    def _remove_files(self, draft_id: int) -> None:
        for variant in (*LAYOUTS, "source"):
            try:
                (self.app.settings.data_dir / "tiktok" / f"{draft_id}-{variant}.mp4").unlink(missing_ok=True)
            except OSError:
                log.warning("Не удалось удалить MP4 черновика TikTok #%s", draft_id, exc_info=True)
