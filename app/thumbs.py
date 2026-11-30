"""Превью роликов на YouTube.

Надпись, эмоцию и сцену придумывает разбор записи (analyst.py). Здесь модель изображений рисует по ним фон,
бот накладывает фото стримера и ставит картинку на загруженный ролик. Только когда включены ai_apply
и ai_thumbnails, владелец канала принял политику, где это описано, и для стримера есть фото.
Картинка стоит денег: идёт в дневной лимит ai_daily_limit_usd, а готовая хранится до постановки, чтобы
не платить за неё второй раз. Автопубликация ролика ждёт превью не дольше retitle.HOLD после своего срока.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from html import escape

import httpx
from sqlalchemy import select, update

from . import analyst, faces, retitle
from .ai import compose, images, thumbnail, titles
from .config import Settings
from .consent import THUMBS_SINCE, accepted_version
from .context import App
from .db import AiResult, Segment, Streamer, Vod, as_utc, utcnow
from .ui import streamer_prefix, studio_link
from .youtube import LIMIT_REASONS, AuthError, YouTubeError

log = logging.getLogger(__name__)

TICK_SEC = 60
ATTEMPTS = 3  # каждая неудачная картинка стоит денег
RETRY = timedelta(minutes=30)
# YouTube просит подождать: попытка не тратится
LATER_REASONS = LIMIT_REASONS | {"uploadRateLimitExceeded"}

_working: set[int] = set()


def applies(settings: Settings, streamer: Streamer) -> bool:
    """Ставит ли бот сам превью на ролики этого стримера (если для него есть фото)."""
    return bool(faces.wanted(settings) and streamer.youtube_token and accepted_version(streamer) >= THUMBS_SINCE)


async def _save(app: App, segment_id: int, **values) -> None:
    async with app.sessions() as session, session.begin():
        await session.execute(update(AiResult).where(AiResult.segment_id == segment_id).values(**values))


async def _picture(app: App, segment: Segment, spec: thumbnail.Spec, photos: dict) -> bytes:
    """Готовая картинка превью: с прошлой попытки или новая (платная)."""
    path = faces.preview_path(app.settings, segment.id)
    if path.is_file():
        return path.read_bytes()
    if await analyst.spent_today(app) + images.ESTIMATE_USD > app.settings.ai_daily_limit_usd:
        raise analyst.LimitReached
    prompt = thumbnail.background_prompt(segment.category, spec)
    background, cost = await images.generate(app.http, app.settings.openrouter_api_key, prompt)
    await analyst.spend(app, segment.vod_id, "image", cost)
    face, box = photos[compose.pick(photos, spec.emotion)]
    outline = not titles.is_talk(segment.category)
    picture = await asyncio.to_thread(compose.compose, background, face, box, outline=outline)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(picture)
    return picture


async def apply(app: App, segment_id: int) -> bool:
    """Ставит превью на ролик. True — ставить больше нечего; False — пока рано или нельзя.

    Ошибки YouTube (в том числе AuthError), картинок и LimitReached пробрасываются вызывающему.
    """
    async with app.sessions() as session:
        result = await session.get(AiResult, segment_id)
        spec = thumbnail.load(result.thumb_spec) if result else None
        if result is None or result.thumb_applied_at or spec is None:
            return True
        seg = await session.get(Segment, segment_id)
        vod = await session.get(Vod, seg.vod_id)
        streamer = await session.get(Streamer, vod.streamer_id)
    if not seg.youtube_id or seg.status not in retitle.APPLIABLE or streamer.paused or segment_id in _working:
        return False
    if not applies(app.config(streamer), streamer):
        return False
    photos = await faces.find(app, streamer)
    if not photos:
        return False
    _working.add(segment_id)
    try:
        picture = await _picture(app, seg, spec, photos)
        token = app.vault.decrypt(streamer.youtube_token)
        try:
            await app.youtube.set_thumbnail(token, seg.youtube_id, picture)
        except YouTubeError as exc:
            if exc.status != 404:  # удалённый ролик заметит проверка роликов
                raise
            picture = b""
        await _save(app, segment_id, thumb_applied_at=utcnow(), thumb_error=None)
        faces.preview_path(app.settings, segment_id).unlink(missing_ok=True)
    finally:
        _working.discard(segment_id)
    if picture:
        await app.notify_photo(
            picture,
            f"🖼 {streamer_prefix(streamer, app.several)}Превью поставлено на ролик «{escape(seg.title)}». "
            f'<a href="{studio_link(seg.youtube_id)}">Открыть в YouTube Studio</a>',
            reply_to=seg.tg_message_id,
        )
    return True


async def attempt(app: App, segment_id: int) -> bool:
    """apply, при сбое откладывающий повтор. После ATTEMPTS неудач сообщает, что превью не будет."""
    try:
        return await apply(app, segment_id)
    except AuthError:
        raise  # доступ к каналу пропал: это решает проверка роликов
    except analyst.LimitReached:
        await _save(app, segment_id, thumb_retry_at=analyst.next_day(app))
        await analyst.notify_limit(app)
    except YouTubeError as exc:
        if exc.status == 403 and exc.reason == "forbidden":
            await _no_permission(app, segment_id)
        elif exc.reason in LATER_REASONS or exc.status == 429:
            await _save(app, segment_id, thumb_retry_at=utcnow() + RETRY, thumb_error=str(exc)[:1000])
        else:
            await _failed(app, segment_id, exc)
    except images.ImageError as exc:
        if exc.later:
            await _save(app, segment_id, thumb_retry_at=utcnow() + RETRY, thumb_error=str(exc)[:1000])
        else:
            await _failed(app, segment_id, exc)
    except (httpx.HTTPError, compose.ComposeError, OSError) as exc:
        await _failed(app, segment_id, exc)
    return False


async def _failed(app: App, segment_id: int, exc: Exception) -> None:
    log.warning("Не удалось поставить превью на ролик сегмента %s: %s", segment_id, exc)
    async with app.sessions() as session, session.begin():
        result = await session.get(AiResult, segment_id)
        if result is None:  # пока делалась картинка, запись отправили разбирать заново
            faces.preview_path(app.settings, segment_id).unlink(missing_ok=True)
            return
        result.thumb_attempts = (result.thumb_attempts or 0) + 1
        result.thumb_retry_at = utcnow() + RETRY
        result.thumb_error = str(exc)[:1000]
        gave_up = result.thumb_attempts >= ATTEMPTS
        seg = await session.get(Segment, segment_id)
    if gave_up:
        faces.preview_path(app.settings, segment_id).unlink(missing_ok=True)
        await app.notify(
            f"🔴 Не получилось поставить превью на ролик «{escape(seg.title)}»: {escape(str(exc)[:300])}",
            reply_to=seg.tg_message_id,
        )


async def _no_permission(app: App, segment_id: int) -> None:
    """Каналу не разрешены свои обложки: повторять незачем, сообщить один раз за запуск."""
    await _save(app, segment_id, thumb_attempts=ATTEMPTS, thumb_error="свои обложки каналу не разрешены")
    faces.preview_path(app.settings, segment_id).unlink(missing_ok=True)
    async with app.sessions() as session:
        seg = await session.get(Segment, segment_id)
        vod = await session.get(Vod, seg.vod_id)
        streamer = await session.get(Streamer, vod.streamer_id)
    key = f"thumbnails:{streamer.youtube_channel_id or streamer.id}"
    if key in app.warned:
        return
    app.warned.add(key)
    await app.notify(
        f"🔴 {streamer_prefix(streamer, app.several)}YouTube не даёт ставить свои обложки на канале. Подтвердите "
        "номер телефона в YouTube Studio (Настройки → Канал → доступность функций). Превью новых роликов бот "
        "поставит сам, для уже разобранной записи отправьте /ai."
    )


async def before_publish(app: App, seg: Segment, streamer: Streamer) -> bool:
    """Перед автопубликацией: True — превью вот-вот будет, с публикацией стоит подождать."""
    if seg.kind is not None or not applies(app.config(streamer), streamer):
        return False
    if seg.publish_after and utcnow() >= as_utc(seg.publish_after) + retitle.HOLD:
        return False
    async with app.sessions() as session:
        result = await session.get(AiResult, seg.id)
    if result is None or result.thumb_applied_at or not result.thumb_spec:
        return False  # ожидание разбора записи держит retitle.before_publish
    if (result.thumb_attempts or 0) >= ATTEMPTS or not await faces.find(app, streamer):
        return False
    app.thumb_wake.set()
    return True


class Thumbnailer:
    """Раз в минуту делает и ставит превью роликам, которые уже загружены."""

    def __init__(self, app: App):
        self.app = app

    async def run(self) -> None:
        while True:
            try:
                await self.tick()
            except Exception:
                log.exception("Сбой при постановке превью")
            try:
                await asyncio.wait_for(self.app.thumb_wake.wait(), TICK_SEC)
            except asyncio.TimeoutError:
                pass
            self.app.thumb_wake.clear()

    async def tick(self) -> None:
        async with self.app.sessions() as session:
            rows = (
                await session.execute(
                    select(AiResult.segment_id, Vod.streamer_id)
                    .join(Segment, Segment.id == AiResult.segment_id)
                    .join(Vod, Vod.id == Segment.vod_id)
                    .join(Streamer, Streamer.id == Vod.streamer_id)
                    .where(
                        AiResult.thumb_spec.is_not(None),
                        AiResult.thumb_applied_at.is_(None),
                        (AiResult.thumb_attempts.is_(None)) | (AiResult.thumb_attempts < ATTEMPTS),
                        (AiResult.thumb_retry_at.is_(None)) | (AiResult.thumb_retry_at <= utcnow()),
                        Segment.youtube_id.is_not(None),
                        Segment.status.in_(retitle.APPLIABLE),
                        Streamer.youtube_token.is_not(None),
                    )
                    .order_by(AiResult.segment_id)
                )
            ).all()
        lost: set[int] = set()  # каналы без доступа: об этом сообщает проверка роликов
        for segment_id, streamer_id in rows:
            if streamer_id in lost:
                continue
            try:
                await attempt(self.app, segment_id)
            except AuthError:
                lost.add(streamer_id)
                await _save(self.app, segment_id, thumb_retry_at=utcnow() + RETRY)
            except Exception as exc:  # неожиданный сбой на одном ролике не должен останавливать остальные
                log.exception("Не удалось поставить превью на ролик сегмента %s", segment_id)
                await _failed(self.app, segment_id, exc)
