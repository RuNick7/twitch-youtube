"""Название ролика «Начало | Категория #N | Стример».

Начало придумывает Haiku отдельным запросом по моментам разметки: у разговорного ролика — две-три темы короткими
фразами, у игрового — один цепляющий заголовок про главное событие. Без подходящего ответа берётся название стрима
с Twitch, как сейчас у бота.
"""

from __future__ import annotations

import re
from typing import Sequence

from ..segments import FALLBACK_CATEGORY, TITLE_MAX_CHARS, TITLE_SEPARATOR, clean_line
from . import claude, transcript
from .timeline import Ask, Moment

TALK_CATEGORIES = ("just chatting", "talk shows & podcasts", "irl")  # остальные категории — игры
TALK_TOPICS = 3
TALK_TOPICS_MIN = 2  # меньше — запрос повторяется: изредка модель возвращает одну тему
TOPIC_MAX_CHARS = 45  # одна тема разговорного ролика
HEADLINE_MAX_CHARS = 70  # дальше YouTube в списках название обрезает
MIN_ROOM = 8  # меньше — для начала названия места нет
MAX_MOMENTS = 150  # сколько самых длинных моментов показывать модели
MAX_TOKENS = 8000
ATTEMPTS = 2

_HONEST = """- интригующе, но честно: только то, что действительно было в моментах. Не добавляй ошибок, потерь, побед и исходов, которых там нет; если чем кончилось, неизвестно, — задай вопрос, а не утверждай;
- редкое название из игры или имя, в котором не уверен (оно могло распознаться с ошибкой), заменяй простым словом («босс», «артефакт», «зритель»);
- без капса, эмодзи, мата и оскорблений, без имени стримера и названия категории."""

TALK_SYSTEM = """Ты придумываешь начало названия YouTube-ролика с разговорной частью стрима по списку его моментов (длительность и тема). Название будет «Темы | Категория | Стример»: верни только темы в поле parts.

- 2–3 самые интересные и заметные темы ролика, самая сильная первой: истории, конфликты, споры и новости важнее технических мелочей и ответов на сообщения;
- каждая тема — живая фраза из 2–5 слов, по которой понятна суть (что случилось или о чём спорят), не одно слово и не общие слова («разговоры», «ответы чату»);
- каждая тема — отдельный элемент parts; на ролике они идут подряд через запятую, поэтому вторую и третью начинай со строчной буквы, кроме имён и названий;
""" + _HONEST

GAME_SYSTEM = """Ты придумываешь начало названия YouTube-ролика с игровой частью стрима по списку его моментов (длительность и тема). Название будет «Заголовок | Игра | Стример»: верни только заголовок — один элемент в поле parts.

- выбери одно главное событие этой части: провал, потерю, неожиданность, бой с боссом, победу, находку, конфликт; долгое по времени — ещё не яркое: поиск, крафт, добычу, прокачку и настройки бери, только если ничего другого не было;
- распиши именно это событие одним цепляющим заголовком из 4–10 слов, как кликбейт, который не обманывает: эмоция, интрига, ставка, вопрос;
- пиши о событии, а не о стримере: без слова «стример» и без длительности («долгий», «12 минут»);
- не перечисляй несколько событий;
""" + _HONEST

SCHEMA = {
    "type": "object",
    "properties": {"parts": {"type": "array", "items": {"type": "string"}}},
    "required": ["parts"],
    "additionalProperties": False,
}

_TRAILING_WORDS = {"и", "в", "с", "на", "по", "за", "из", "от", "до", "к", "о", "у", "а", "но", "для", "при", "про"}
# Грубая страховка на случай, если модель всё же написала мат: слова ищутся с начала слова, чтобы не цеплять
# «употребляя», «хлеб», «потребление» и подобные
_PROFANITY = re.compile(
    r"\b(?:бля\w*|[её]б(?:а|у|и|л|н)\w*|\w*хуй\w*|ху[яеи]\w*|\w*пизд\w*|сук[аиу]\b|сучк\w*|сукин\w*|муд[ао]к\w*"
    r"|залуп\w*|говн\w*|дерьм\w*|жоп[аыуе]\b)",
    re.IGNORECASE,
)


def has_profanity(text: str) -> bool:
    return bool(_PROFANITY.search(text))


def cut_words(text: str, limit: int) -> str:
    """Обрезка по границе слова, без повисшего предлога в конце."""
    if len(text) <= limit:
        return text
    cut = text[:limit]
    if " " in cut and text[limit] != " ":
        cut = cut[: cut.rfind(" ")]
    words = cut.rstrip(" ,;:-—").split(" ")
    while len(words) > 1 and words[-1].lower() in _TRAILING_WORDS:
        words.pop()
    return " ".join(words).rstrip(" ,;:-—")


def is_talk(category: str) -> bool:
    return clean_line(category).casefold() in TALK_CATEGORIES


def _tail(category: str, name: str, part: int | None) -> str:
    section = clean_line(category) or FALLBACK_CATEGORY
    if part:
        section = f"{section} #{part}"
    return TITLE_SEPARATOR.join(filter(None, (section, clean_line(name))))


def room_for_headline(category: str, name: str, part: int | None = None, limit: int = TITLE_MAX_CHARS) -> int:
    """Сколько символов остаётся началу названия."""
    return min(limit - len(_tail(category, name, part)) - len(TITLE_SEPARATOR), HEADLINE_MAX_CHARS)


def _key(text: str) -> str:
    return re.sub(r"\W+", "", text.lower().replace("ё", "е"))


def pick_parts(raw: Sequence[object], category: str, name: str = "") -> list[str]:
    """Годные части начала названия из ответа модели: у разговора до трёх тем, у игры один заголовок."""
    talk = is_talk(category)
    seen = {_key(category), _key(name)}
    result: list[str] = []
    items = [item for item in raw or () if isinstance(item, str)]
    if talk:  # иногда все темы приходят одной строкой через запятую
        items = [piece for item in items for piece in (re.split(r"[,;]", item) if len(item) > TOPIC_MAX_CHARS else [item])]
    for item in items:
        text = clean_line(item).replace("|", " ")
        if talk:
            text = text.replace(",", " ")  # темы соединяются запятыми
        text = " ".join(text.split()).strip(" .,;:-—")
        key = _key(text)
        if not key or key in seen or has_profanity(text):
            continue
        if talk and len(text) > TOPIC_MAX_CHARS:
            continue
        seen.add(key)
        result.append(text)
    return result[: TALK_TOPICS if talk else 1]


def headline(parts: Sequence[str], category: str, room: int) -> str:
    """Начало названия не длиннее room: темы разговора через запятую (не помещающиеся пропускаются), заголовок игры
    обрезается по словам."""
    if is_talk(category):
        chosen: list[str] = []
        for part in parts:
            if len(", ".join([*chosen, part])) <= room:
                chosen.append(part)
        text = ", ".join(chosen)
    else:
        text = cut_words(parts[0], room) if parts else ""
    return text[:1].upper() + text[1:]


def compose(
    parts: Sequence[object],
    stream_title: str,
    category: str,
    name: str,
    part: int | None = None,
    limit: int = TITLE_MAX_CHARS,
) -> str:
    """«Начало | Категория #N | Стример» не длиннее limit; part — номер части, если он есть у этой категории.

    Категория, номер и стример обязательны.
    """
    tail = _tail(category, name, part)
    room = room_for_headline(category, name, part, limit)
    head = headline(pick_parts(parts, category, name), category, room) if room >= MIN_ROOM else ""
    if not head and room >= MIN_ROOM:
        head = cut_words(clean_line(stream_title), limit - len(tail) - len(TITLE_SEPARATOR))
    return head + TITLE_SEPARATOR + tail if head else tail[:limit]


def build_user_prompt(category: str, moments: Sequence[Moment], room: int) -> str:
    longest = sorted(moments, key=lambda moment: moment.duration, reverse=True)[:MAX_MOMENTS]
    lines = [
        f"{transcript.fmt_time(m.start)}, {m.duration / 60:.1f} мин, {m.kind}: {m.topic}"
        for m in sorted(longest, key=lambda moment: moment.start)
    ]
    return (
        f"Категория Twitch: {category}\n"
        f"Всё, что вернёшь в parts, вместе — не длиннее {room} символов.\n\n"
        "Моменты:\n" + "\n".join(lines)
    )


async def suggest(
    ask: Ask, *, category: str, name: str, moments: Sequence[Moment], part: int | None = None, effort: str = "medium"
) -> tuple[list, claude.Usage]:
    """Части начала названия, как их вернула модель, и расход."""
    usage = claude.Usage()
    if not moments:
        return [], usage
    wanted = TALK_TOPICS_MIN if is_talk(category) else 1
    best: list = []
    for _ in range(ATTEMPTS):
        data, used = await ask(
            system=TALK_SYSTEM if is_talk(category) else GAME_SYSTEM,
            user=build_user_prompt(category, moments, room_for_headline(category, name, part)),
            schema=SCHEMA,
            effort=effort,
            max_tokens=MAX_TOKENS,
        )
        usage.add(used)
        found = list(data.get("parts") or [])
        if len(pick_parts(found, category, name)) > len(pick_parts(best, category, name)):
            best = found
        if len(pick_parts(best, category, name)) >= wanted:
            break
    return best, usage
