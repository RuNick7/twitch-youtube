"""Главы для описания YouTube: границы ставит код по моментам разметки, а Haiku даёт главам названия.

Так заметная тема не может пропасть: каждый момент от минуты — своя глава. Когда модель сама решала, что
объединять, в названиях оставалась одна тема из нескольких.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from typing import Sequence

from ..segments import clean_line
from . import claude
from .timeline import Ask, Moment
from .titles import cut_words, has_profanity

log = logging.getLogger(__name__)

TITLE_MAX_CHARS = 60  # хватает, чтобы назвать две темы
MIN_CHAPTER_SEC = 60  # момент от минуты — своя глава; короче — часть соседней
MAX_CHAPTERS = 50  # больше не помещается в описание: самые короткие объединяются до того, как получат названия
ATTEMPTS = 2
MIN_ANSWERED = 0.8  # если названы не все главы и меньше этой доли, запрос повторяется
MIN_CHAPTERS = 3  # меньше трёх YouTube главами не считает
MAX_BYTES = 4200  # всё описание ролика — до 5000 байт, часть из них занимают сведения о стриме
MAX_TOKENS = 16000

SYSTEM = """Ты даёшь названия главам YouTube-ролика с записью стрима. Границы глав уже определены: у каждой главы есть номер и темы моментов внутри неё с длительностью.

Для каждой главы верни её номер (chapter) и название (title):
- по-русски, до 60 символов, без точки;
- о главном в этой главе: самые долгие и заметные темы; если внутри две разные темы, назови обе;
- пиши суть («Планы на новый сезон», а не «Разговор с чатом»), без слов «стример» и «обсуждение» и без повтора названия игры в каждой главе;
- редкое название из игры, в котором не уверен (оно могло распознаться с ошибкой), заменяй простым словом («босс», «артефакт»);
- без мата и оскорблений, без кликбейта; только то, что есть в темах;
- назови все главы, ни одну не пропускай."""

SCHEMA = {
    "type": "object",
    "properties": {
        "chapters": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"chapter": {"type": "integer"}, "title": {"type": "string"}},
                "required": ["chapter", "title"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["chapters"],
    "additionalProperties": False,
}


@dataclass(frozen=True)
class VideoChapter:
    at: float  # секунда ролика, с которой начинается глава
    source: float  # та же точка на записи Twitch
    title: str


def video_position(spans: Sequence[tuple[float, float]], at: float) -> float:
    """Секунда ролика, склеенного из отрезков spans, для секунды at записи."""
    passed = 0.0
    for start, end in spans:
        if at < end:
            return passed + max(at - start, 0.0)
        passed += end - start
    return passed


def clock(seconds: float) -> str:
    """Время так, как YouTube понимает его в описании: 05:11 или 1:02:30."""
    whole = int(seconds)
    hours, minutes, rest = whole // 3600, whole % 3600 // 60, whole % 60
    return f"{hours}:{minutes:02d}:{rest:02d}" if hours else f"{minutes:02d}:{rest:02d}"


def render(chapters: Sequence[VideoChapter]) -> str:
    """Строки для описания ролика."""
    return "\n".join(f"{clock(chapter.at)} {chapter.title}" for chapter in chapters)


def group(moments: Sequence[Moment], min_sec: float = MIN_CHAPTER_SEC, max_count: int = MAX_CHAPTERS) -> list[list[Moment]]:
    """Моменты по главам: каждый от min_sec начинает свою главу, короткие входят в предыдущую (в начале — в
    следующую), а несколько коротких подряд, набравших min_sec, — тоже глава. Сверх max_count самые короткие
    главы объединяются с более короткими соседними."""
    groups: list[list[Moment]] = []
    short: list[Moment] = []
    for moment in moments:
        if moment.duration < min_sec:
            short.append(moment)
            if sum(item.duration for item in short) >= min_sec:
                groups.append(short)
                short = []
            continue
        if short and groups:
            groups[-1] += short
            short = []
        groups.append([*short, moment])
        short = []
    if short:
        if groups:
            groups[-1] += short
        else:
            groups.append(short)
    while len(groups) > max_count:
        sizes = [sum(item.duration for item in members) for members in groups]
        shortest = min(range(len(groups)), key=sizes.__getitem__)
        neighbor = min((i for i in (shortest - 1, shortest + 1) if 0 <= i < len(groups)), key=sizes.__getitem__)
        first, second = sorted((shortest, neighbor))
        groups[first] = groups[first] + groups.pop(second)
    return groups


def build_user_prompt(category: str, groups: Sequence[Sequence[Moment]]) -> str:
    lines = []
    for number, members in enumerate(groups):
        lines.append(f"Глава {number}:")
        lines += [f"  - {moment.duration / 60:.1f} мин, {moment.kind}: {moment.topic}" for moment in members]
    return f"Категория Twitch: {category}\n\n" + "\n".join(lines)


def _clean_title(text: object) -> str:
    title = clean_line(str(text or "")).strip(" .,;:-—")
    return "" if has_profanity(title) else cut_words(title, TITLE_MAX_CHARS)


def parse_titles(data: dict, count: int) -> dict[int, str]:
    """Названия глав из ответа модели по их номерам; мусор, повторы и мат отбрасываются."""
    titles: dict[int, str] = {}
    for item in data.get("chapters") or []:
        if not isinstance(item, dict):
            continue
        number = item.get("chapter")
        title = _clean_title(item.get("title"))
        if type(number) is int and 0 <= number < count and title:
            titles.setdefault(number, title)
    return titles


def assemble(
    groups: Sequence[Sequence[Moment]], titles: dict[int, str], spans: Sequence[tuple[float, float]]
) -> list[VideoChapter]:
    """Главы с временем: первая с начала ролика. Без названия от модели берётся тема самого долгого момента,
    а подряд идущие главы с одинаковым названием сливаются."""
    result: list[VideoChapter] = []
    for number, members in enumerate(groups):
        title = titles.get(number) or _clean_title(max(members, key=lambda m: m.duration).topic) or "Продолжение стрима"
        source = members[0].start if result else spans[0][0]
        at = video_position(spans, source) if result else 0.0
        if result and (at <= result[-1].at or title.casefold() == result[-1].title.casefold()):
            continue
        result.append(VideoChapter(at, source, title))
    return result


def lengths(chapters: Sequence[VideoChapter], duration: float) -> list[float]:
    ends = [chapter.at for chapter in chapters[1:]] + [duration]
    return [end - chapter.at for chapter, end in zip(chapters, ends)]


def fit(
    chapters: Sequence[VideoChapter], duration: float, min_sec: float = MIN_CHAPTER_SEC, max_bytes: int = MAX_BYTES
) -> list[VideoChapter]:
    """Убирает слишком короткие главы и укладывает список в max_bytes.

    Самая короткая глава присоединяется к более короткой из соседних. Названия объединяются, чтобы тема не пропала,
    а если вместе не помещаются — остаётся название соседней (она длиннее). Пустой список — глав меньше трёх,
    показывать их незачем.
    """
    result = list(chapters)
    joined = True  # пока список укладывается по длине, темы из названий не выбрасываются
    while len(result) > 1:
        sizes = lengths(result, duration)
        shortest = min(range(len(result)), key=sizes.__getitem__)
        too_big = len(render(result).encode()) > max_bytes
        if sizes[shortest] >= min_sec and not too_big:
            break
        joined = joined and not too_big
        neighbor = min((i for i in (shortest - 1, shortest + 1) if 0 <= i < len(result)), key=sizes.__getitem__)
        first, second = sorted((shortest, neighbor))
        both = f"{result[first].title} · {result[second].title}"
        title = both if joined and len(both) <= TITLE_MAX_CHARS else result[neighbor].title
        result[first] = replace(result[first], title=title)
        del result[second]
    return result if len(result) >= MIN_CHAPTERS else []


async def suggest(
    ask: Ask, *, category: str, moments: Sequence[Moment], spans: Sequence[tuple[float, float]], effort: str = "low"
) -> tuple[list[VideoChapter], claude.Usage]:
    """Главы ролика, склеенного из отрезков spans записи, и расход."""
    usage = claude.Usage()
    groups = group(moments)
    if len(groups) < MIN_CHAPTERS:
        return [], usage
    titles: dict[int, str] = {}
    for attempt in range(1, ATTEMPTS + 1):
        data, used = await ask(
            system=SYSTEM,
            user=build_user_prompt(category, groups),
            schema=SCHEMA,
            effort=effort,
            max_tokens=MAX_TOKENS,
        )
        usage.add(used)
        found = parse_titles(data, len(groups))
        titles = {**found, **titles}  # повтор заполняет только пропущенное
        if len(titles) >= MIN_ANSWERED * len(groups):
            break
        log.warning("Главы: названы %d из %d (попытка %d из %d)", len(found), len(groups), attempt, ATTEMPTS)
    duration = sum(end - start for start, end in spans)
    return fit(assemble(groups, titles, spans), duration), usage
