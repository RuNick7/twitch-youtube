"""Названия и главы от нейросети на роликах YouTube.

Разбор записи (analyst.py) сохраняет предложение для ролика, а здесь оно ставится на уже загруженный ролик:
название меняется, главы добавляются в конец описания. Только когда настройка ai_apply включена и владелец канала
принял политику, где это описано. Автопубликация ролика ждёт названия не дольше HOLD после своего срока.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import timedelta
from html import escape

import httpx
from sqlalchemy import select, update

from .ai import chapters
from .config import Settings
from .consent import AI_SINCE, accepted_version
from .context import App
from .db import AiResult, AiTask, Segment, Status, Streamer, Vod, as_utc, get_spans, utcnow
from .segments import DESCRIPTION_MAX_BYTES
from .ui import streamer_prefix, studio_link
from .youtube import AuthError, YouTubeError

log = logging.getLogger(__name__)

# Ролик уже на YouTube, и его тексты можно менять
APPLIABLE = (Status.PROCESSING, Status.WAITING, Status.REVIEW, Status.PRIVATE, Status.PUBLISHED, Status.LOCKED)
TICK_SEC = 60
ATTEMPTS = 5
RETRY = timedelta(minutes=30)
HOLD = timedelta(hours=3)  # дольше публикацию ради названия не задерживаем: поставим на опубликованный ролик
HEADER = "Главы:"
# Блок глав, который бот добавил раньше: заголовок и строки «время название» под ним
_BLOCK = re.compile(r"\n*^" + HEADER + r"\n(?:\d{1,2}(?::\d{2}){1,2} [^\n]*(?:\n|$))+", re.M)
# YouTube включает главы, только если первая отметка времени в описании — 00:00, а выше стоят диапазон отрезка
# («1:14:55–6:37:19») и название стрима, где тоже бывает время
_STAMP = re.compile(r"(?<!\d)(\d{1,2}):([0-5]\d)(?::([0-5]\d))?(?!\d)")
_RANGE_LINE = re.compile(r"^Фрагменты? стрима .*$", re.M)

_applying: set[int] = set()


def applies(settings: Settings, streamer: Streamer) -> bool:
    """Меняет ли бот сам названия и описания роликов этого стримера."""
    return bool(
        settings.ai_enabled
        and settings.ai_apply
        and streamer.youtube_token
        and accepted_version(streamer) >= AI_SINCE
    )


def _spoken(stamp: re.Match) -> str:
    first, second, third = stamp.groups()
    return f"{int(first)} мин" if third is None else f"{int(first)} ч {int(second)} мин"


def defuse(text: str) -> str:
    """Тот же текст без всего, что YouTube принял бы за отметку времени."""
    text = _RANGE_LINE.sub(lambda line: _STAMP.sub(_spoken, line.group(0)), text)
    return _STAMP.sub(lambda stamp: stamp.group(0).replace(":", "."), text)


def describe(current: str, rows: list, duration: float) -> str:
    """Описание ролика с главами rows ([секунда ролика, название]) в конце; прежний блок глав заменяется.

    Описание YouTube — не больше 5000 байт: главы укладываются в то, что осталось. Если уложить не меньше трёх
    не получается, описание не меняется.
    """
    base = defuse(_BLOCK.sub("", current).rstrip())
    prefix = f"{base}\n\n{HEADER}\n" if base else f"{HEADER}\n"
    fitted = chapters.fit(
        [chapters.VideoChapter(at, at, title) for at, title in rows],
        duration,
        max_bytes=DESCRIPTION_MAX_BYTES - len(prefix.encode()),
    )
    return prefix + chapters.render(fitted) if fitted else current


async def apply(app: App, segment_id: int) -> bool:
    """Ставит предложение нейросети на ролик. True — ставить больше нечего; False — пока рано или нельзя.

    Ошибки YouTube (в том числе AuthError) пробрасываются вызывающему.
    """
    async with app.sessions() as session:
        result = await session.get(AiResult, segment_id)
        if result is None or result.applied_at or result.from_model is None:
            # from_model пуст у предложений времён «наблюдения»: они обещали ролик не менять
            return True
        seg = await session.get(Segment, segment_id)
        vod = await session.get(Vod, seg.vod_id)
        streamer = await session.get(Streamer, vod.streamer_id)
    if not seg.youtube_id or seg.status not in APPLIABLE or streamer.paused or segment_id in _applying:
        return False
    if not applies(app.config(streamer), streamer):
        return False
    _applying.add(segment_id)
    try:
        token = app.vault.decrypt(streamer.youtube_token)
        current = await app.youtube.snippet(token, seg.youtube_id)
        changed, old_title, rows = False, seg.title, json.loads(result.chapters or "[]")
        if current is not None:  # удалённый ролик заметит проверка роликов, менять в нём нечего
            old_title = current.get("title") or seg.title
            old_description = current.get("description") or ""
            title = result.title if result.from_model and result.title else old_title
            duration = sum(end - start for start, end in get_spans(seg))
            description = describe(old_description, rows, duration) if rows else old_description
            changed = title != old_title or description != old_description
            if changed:
                await app.youtube.set_snippet(token, seg.youtube_id, current, title, description)
        async with app.sessions() as session, session.begin():
            values = {"applied_at": utcnow(), "error": None}
            await session.execute(update(AiResult).where(AiResult.segment_id == segment_id).values(**values))
            # В базу идёт только название, поставленное ботом: прочитанное с YouTube здесь никто не обновлял бы
            if changed and title != old_title:
                await session.execute(update(Segment).where(Segment.id == segment_id).values(title=title))
    finally:
        _applying.discard(segment_id)
    if changed:
        await app.refresh_segment(segment_id)
        lines = [f"🤖 {streamer_prefix(streamer, app.several)}<b>Название и главы поставлены на YouTube</b>"]
        if title != old_title:
            lines += [f"Название: {escape(title)}", f"Было: {escape(old_title)}"]
        if description != old_description:
            lines.append("Главы добавлены в описание.")
        lines.append(f'<a href="{studio_link(seg.youtube_id)}">Открыть в YouTube Studio</a>')
        await app.notify("\n".join(lines), reply_to=seg.tg_message_id, silent=True)
    return True


async def attempt(app: App, segment_id: int) -> bool:
    """apply, при сбое YouTube откладывающий повтор. После ATTEMPTS неудач сообщает, что поставить не вышло."""
    try:
        return await apply(app, segment_id)
    except AuthError:
        raise  # доступ к каналу пропал: это решает проверка роликов, попытки не тратим
    except (YouTubeError, httpx.HTTPError) as exc:
        log.warning("Не удалось поставить название на ролик сегмента %s: %s", segment_id, exc)
        async with app.sessions() as session, session.begin():
            result = await session.get(AiResult, segment_id)
            result.attempts = (result.attempts or 0) + 1
            result.retry_at = utcnow() + RETRY
            result.error = str(exc)[:1000]
            gave_up, title = result.attempts >= ATTEMPTS, result.title
            seg = await session.get(Segment, segment_id)
        if gave_up:
            await app.notify(
                f"🔴 Не получилось поставить название на ролик «{escape(seg.title)}»: {escape(str(exc)[:300])}\n"
                f"Предложение: {escape(title or '')}",
                reply_to=seg.tg_message_id,
            )
        return False


async def before_publish(app: App, seg: Segment, streamer: Streamer) -> bool:
    """Перед автопубликацией ставит название нейросети. True — с публикацией стоит подождать."""
    if seg.kind is not None or not applies(app.config(streamer), streamer):
        return False
    overdue = bool(seg.publish_after) and utcnow() >= as_utc(seg.publish_after) + HOLD
    async with app.sessions() as session:
        result = await session.get(AiResult, seg.id)
        task = await session.get(AiTask, seg.vod_id)
    if result is None:  # запись ещё разбирается
        return bool(task and task.status == "pending") and not overdue
    if result.applied_at or result.from_model is None or (result.attempts or 0) >= ATTEMPTS:
        return False
    return not await attempt(app, seg.id) and not overdue


class Applier:
    """Раз в минуту ставит готовые предложения на ролики, которые уже загружены."""

    def __init__(self, app: App):
        self.app = app

    async def run(self) -> None:
        while True:
            try:
                await self.tick()
            except Exception:
                log.exception("Сбой при смене названий роликов")
            try:
                await asyncio.wait_for(self.app.apply_wake.wait(), TICK_SEC)
            except asyncio.TimeoutError:
                pass
            self.app.apply_wake.clear()

    async def tick(self) -> None:
        async with self.app.sessions() as session:
            rows = (
                await session.execute(
                    select(AiResult.segment_id, Vod.streamer_id)
                    .join(Segment, Segment.id == AiResult.segment_id)
                    .join(Vod, Vod.id == Segment.vod_id)
                    .join(Streamer, Streamer.id == Vod.streamer_id)
                    .where(
                        AiResult.applied_at.is_(None),
                        AiResult.from_model.is_not(None),
                        (AiResult.attempts.is_(None)) | (AiResult.attempts < ATTEMPTS),
                        (AiResult.retry_at.is_(None)) | (AiResult.retry_at <= utcnow()),
                        Segment.youtube_id.is_not(None),
                        Segment.status.in_(APPLIABLE),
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
                await self._postpone(streamer_id)
            except Exception:  # неожиданный сбой на одном ролике не должен останавливать остальные
                log.exception("Не удалось поставить название на ролик сегмента %s", segment_id)
                async with self.app.sessions() as session, session.begin():
                    result = await session.get(AiResult, segment_id)
                    result.attempts = (result.attempts or 0) + 1
                    result.retry_at = utcnow() + RETRY

    async def _postpone(self, streamer_id: int) -> None:
        """Без доступа к каналу не обращаться к YouTube каждую минуту. Попытки при этом не тратятся."""
        segments = select(Segment.id).join(Vod, Vod.id == Segment.vod_id).where(Vod.streamer_id == streamer_id)
        async with self.app.sessions() as session, session.begin():
            await session.execute(
                update(AiResult)
                .where(AiResult.segment_id.in_(segments), AiResult.applied_at.is_(None))
                .values(retry_at=utcnow() + RETRY)
            )
