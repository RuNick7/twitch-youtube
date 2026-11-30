"""Разбор одного ролика по расшифровке: моменты, главы и начало названия.

Общий для проверочной команды (python -m app.ai analyze) и для бота (app/analyst.py).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

from . import chapters, claude, timeline, titles
from .timeline import Ask, Context, Moment
from .transcript import Phrase

TITLE_EFFORT = "medium"  # название — один короткий запрос на ролик, и от него зависит больше всего


@dataclass(frozen=True)
class Analysis:
    moments: list[Moment]
    chapters: list[chapters.VideoChapter]
    headline: list  # части начала названия, как их вернула модель
    transcribed: float  # сколько секунд записи покрыто расшифровкой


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
    found, used = await chapters.suggest(ask, category=category, moments=moments, spans=spans, effort=effort)
    usage.add(used)
    headline, used = await titles.suggest(
        ask, category=category, name=context.streamer, moments=moments, part=part, effort=TITLE_EFFORT
    )
    usage.add(used)
    return Analysis(moments, found, headline, transcribed), usage
