"""Разбор одного ролика по расшифровке: моменты, главы и начало названия.

Общий для проверочной команды (python -m app.ai analyze) и для бота (app/analyst.py).
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Sequence

from . import chapters, claude, timeline, titles
from .timeline import Ask, Context, Moment, is_unclear
from .transcript import Phrase

TITLE_EFFORT = "medium"  # название — один короткий запрос на ролик, и от него зависит больше всего
# Больше такой доли ролика в неразборчивых моментах — расшифровке верить нельзя (так выглядел испорченный звук)
POOR_SHARE = 0.4


@dataclass(frozen=True)
class Analysis:
    moments: list[Moment]
    chapters: list[chapters.VideoChapter]
    headline: list  # части начала названия, как их вернула модель
    transcribed: float  # сколько секунд записи покрыто расшифровкой
    poor: bool = False  # расшифровка неразборчивая: ни названия, ни глав по ней не делаем


def unclear_share(moments: Sequence[Moment]) -> float:
    """Доля времени моментов, о которых модель написала, что речь не разобрать."""
    total = sum(moment.duration for moment in moments)
    return sum(m.duration for m in moments if is_unclear(m.topic)) / total if total else 0.0


def readable(found: Sequence[chapters.VideoChapter]) -> list[chapters.VideoChapter]:
    """Главы без «неразборчивой речи»: их время достаётся предыдущей, а первая начинается с начала ролика."""
    kept = [chapter for chapter in found if not is_unclear(chapter.title)]
    if kept and kept[0].at > 0:
        kept[0] = replace(kept[0], at=0)
    return kept


async def analyze_segment(
    ask: Ask,
    context: Context,
    phrases: Sequence[Phrase],
    *,
    category: str,
    spans: Sequence[tuple[float, float]],
    part: int | None = None,
    window: int = 60,
    effort: str = "low",
) -> tuple[Analysis, claude.Usage]:
    """phrases — расшифровка записи (лишнее вне отрезков spans не используется).

    У склеенного ролика отрезки разнесены по записи: каждый размечается отдельно, иначе момент растянулся бы
    через то, что стояло между ними.
    """
    usage = claude.Usage()
    moments: list[Moment] = []
    transcribed = 0.0
    for start, end in spans:
        piece = [phrase for phrase in phrases if start <= phrase.start < end]
        if not piece:
            continue
        found, used = await timeline.analyze(piece, context, ask, minutes=window, effort=effort)
        usage.add(used)
        moments += found
        transcribed += piece[-1].end - piece[0].start
    if unclear_share(moments) > POOR_SHARE:
        return Analysis(moments, [], [], transcribed, poor=True), usage
    found, used = await chapters.suggest(ask, category=category, moments=moments, spans=spans, effort=effort)
    usage.add(used)
    spoken = [phrase for phrase in phrases if any(start <= phrase.start < end for start, end in spans)]
    headline, used = await titles.suggest(
        ask, category=category, name=context.streamer, moments=moments, phrases=spoken, part=part,
        effort=TITLE_EFFORT,
    )
    usage.add(used)
    return Analysis(moments, readable(found), headline, transcribed), usage
