"""Название ролика «Начало | Категория #N | Стример».

Начало придумывает Haiku отдельным запросом по моментам разметки и всей расшифровке: сначала выбирает самые
цепляющие события по порядку важности. Разговорный ролик называется «завязка: кульминация» (модель заполняет части
по отдельности, склеивает их код), игровой — двумя действиями «берём…, уходим…». Слова, которые модель всё равно
пропускает («стример», перечисление тем, длинная фраза), проверяются кодом, и запрос повторяется. Без годного ответа
берётся название стрима с Twitch.
"""

from __future__ import annotations

import re
from typing import Sequence

from ..segments import FALLBACK_CATEGORY, TITLE_MAX_CHARS, TITLE_SEPARATOR, clean_line
from . import claude, transcript
from .timeline import Ask, Moment, is_unclear
from .transcript import Phrase

TALK_CATEGORIES = ("just chatting", "talk shows & podcasts", "irl")  # остальные категории — игры
HEADLINE_MAX_CHARS = 70  # дальше YouTube в списках название обрезает
MIN_ROOM = 8  # меньше — для начала названия места нет
MAX_MOMENTS = 150  # сколько самых длинных моментов показывать модели
# Расшифровка длиннее прореживается: так запрос остаётся короче 100 тыс. токенов, дальше цена впятеро выше
TRANSCRIPT_MAX_CHARS = 140_000
MAX_TOKENS = 12000
ATTEMPTS = 3

_INTRO = """Ты редактор YouTube-канала с записями стримов. Придумай начало названия ролика — одну фразу, как придумал бы человек, который посмотрел ролик целиком и хочет, чтобы на него кликнули. Название будет «Начало | Категория | Автор», поэтому верни только начало.

Тебе даны моменты разметки и расшифровка речи. В расшифровке бывают ошибки распознавания, звук чужих видео и чтение чата.

Сначала в поле events перечисли 3–5 самых цепляющих событий ролика, самое важное первым, и для каждого в why — почему на него кликнут. Потом напиши начало названия."""

_TALK = """Это разговорный ролик. Порядок важности событий:
1. с самим автором что-то случилось или он на что-то решается: переезд или поездка, скандал, слив, провал, признание, угроза всё бросить;
2. необычная или смешная сцена, которая происходит на глазах: что-то идёт не так, и с этим борются, пугаются, спасают, смеются; особенно если к ней возвращаются несколько раз;
3. чужие новости и споры — только если им отдана большая часть ролика.

Название разговорного ролика складывается из двух частей, между ними встанет двоеточие: сначала завязка, потом самое горячее. Части короткие и не повторяют друг друга. Заполни четыре поля:
- arrival — только если в этом ролике автор только что приехал на новое место или переехал: без глаголов, в виде «Первый …» — первый день, вечер или ночь (что подходит по ролику) и где. Во всех остальных случаях пустая строка;
- incident — происшествие в 2–4 словах без подлежащего: что слили, сломали, сорвали, отменили, кто с кем поссорился. Решения и желания автора сюда не пиши. Не было происшествия — пустая строка;
- scene — самая зрелищная сцена ролика в 3–6 словах, с маленькой буквы, утверждением. Назови её как громкое событие: начни с существительного действия (что это — схватка, погоня, паника, спасение или другое), потом с чем или кем и где. Самого ведущего ролика в сцену не вписывай;
- decision — только если автор прямо сейчас всерьёз решает что-то крупное в своей жизни: уехать ли самому, участвовать ли в большом событии, уйти ли откуда-то, и к этому выбору разговор возвращается не раз. Тогда этот один выбор вопросом в 3–6 словах, начиная с глагола в неопределённой форме. Бытовые мелочи, работа техники, размышления о жизни и действия внутри сцены — не такой выбор: тогда пустая строка."""

_GAME = """Это игровой ролик. Порядок важности событий:
1. самое крупное действие в игре: ограбление, штурм, бой, погоня, побег, победа, гибель, катастрофа, большая постройка;
2. следующее за ним по яркости действие или провал;
3. то, что случилось с самими играющими, — только если это ярче игры.
Разговоры персонажей, переговоры, подсчёт денег, меню и настройки — не действия.

Начало названия напиши в поле headline — от лица играющих («мы»): два действия подряд в настоящем времени — что мы делаем и что из этого выходит. Одна фраза без двоеточия и без вопроса, начинается с глагола: слово «мы» не пиши, его видно из формы глагола. Персонажей и игроков по именам не называй."""

_RULES = """Не события: приветствие, настройка звука и трансляции, донаты, росписи, суммы сборов, цены и услуги, чтение чата, сохранение игры, планы на завтра, прощание.

Требования к началу названия:
- всего 6–10 слов, законченная живая фраза, а не список тем;
- конкретные вещи из расшифровки: что, где, с кем — место, предмет, действие. Не «разговор о», не «обсуждение», не «вопрос о», не «планы на»;
- сильные глаголы и образы: яркое слово вместо нейтрального, но без преувеличений;
- вопрос — только о конкретном выборе или исходе; пустые «что дальше?», «что будет?», «чем всё кончится?» запрещены;
- ничего не выдумывай и не добавляй того, чего не было;
- обычный грамотный русский язык, без придуманных слов;
- об авторе не пиши «он» и не называй его никаким словом;
- без слов «стример» и «стрим», без имени автора и названия категории, без капса, эмодзи, мата и оскорблений;
- чужие имена бери, только если событие именно про них; имя или название, которое могло распознаться с ошибкой, замени простым словом."""


def _schema(*fields: str) -> dict:
    event = {
        "type": "object",
        "properties": {"what": {"type": "string"}, "why": {"type": "string"}},
        "required": ["what", "why"],
        "additionalProperties": False,
    }
    return {
        "type": "object",
        "properties": {"events": {"type": "array", "items": event}, **{name: {"type": "string"} for name in fields}},
        "required": ["events", *fields],
        "additionalProperties": False,
    }


TALK_FIELDS = ("arrival", "incident", "scene", "decision")
# Разговорный ролик модель называет по частям: одной строкой она ставит в начало главную сцену и теряет завязку
TALK_SCHEMA = _schema(*TALK_FIELDS)
GAME_SCHEMA = _schema("headline")

_TRAILING_WORDS = {"и", "в", "с", "на", "по", "за", "из", "от", "до", "к", "о", "у", "а", "но", "для", "при", "про"}
# Глагол в неопределённой форме в начале второй части: именем он быть не может, пишется с маленькой буквы
_INFINITIVE_FIRST = re.compile(r"[А-ЯЁа-яё][а-яё]*(?:ть|ти|чь)(?:ся|сь)?\b")
# Грубая страховка на случай, если модель всё же написала мат: слова ищутся с начала слова, чтобы не цеплять
# «употребляя», «хлеб», «потребление» и подобные
_PROFANITY = re.compile(
    r"\b(?:бля\w*|[её]б(?:а|у|и|л|н)\w*|\w*хуй\w*|ху[яеи]\w*|\w*пизд\w*|сук[аиу]\b|сучк\w*|сукин\w*|муд[ао]к\w*"
    r"|залуп\w*|говн\w*|дерьм\w*|жоп[аыуе]\b)",
    re.IGNORECASE,
)
_STREAMER_WORD = re.compile(r"\bстрим\w*", re.IGNORECASE)
_STREAMER_PREFIX = re.compile(r"^(?:стример(?:ша)?|автор)\b[\s,:—-]*", re.IGNORECASE)
_AUTHOR_WORD = re.compile(r"\b(?:автор(?:а|у|ом|ша)?|блогер\w*)\b", re.IGNORECASE)
_BUREAUCRATIC = re.compile(r"\b(?:обсужден\w*|разговор\w* о|вопрос\w* о)\b", re.IGNORECASE)
# Вопрос ни о чём, которым модель заканчивает фразу, когда не знает, что ещё сказать
_EMPTY_QUESTION = re.compile(
    r"\bчто (?:же )?(?:будет )?дальше\b|\bа что потом\b|\bчто (?:же |теперь )?будет\s*(?:\?|$)"
    r"|\bчем (?:же )?(?:вс[её] |это )?(?:за)?конч(?:ится|илось)",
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
    return " ".join(category.lower().split()) in TALK_CATEGORIES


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


def _clean(text: str) -> str:
    return " ".join(clean_line(text).replace("|", " ").split()).strip(" .,;:-—\"«»")


def pick_parts(raw: Sequence[object], category: str, name: str = "") -> list[str]:
    """Годное начало названия из ответа модели (список из одной фразы) или пусто."""
    for item in raw or ():
        if not isinstance(item, str):
            continue
        text = _STREAMER_PREFIX.sub("", _clean(item))
        text = text[:1].upper() + text[1:]
        key = _key(text)
        if key and key not in (_key(category), _key(name)) and not has_profanity(text) and not is_unclear(text):
            return [text]
    return []


def headline(parts: Sequence[str], category: str, room: int) -> str:
    """Начало названия не длиннее room: от длинной фразы остаётся часть до двоеточия, иначе она режется по словам."""
    text = parts[0] if parts else ""
    if len(text) > room:
        before = text.split(": ", 1)[0]
        text = before if before != text and MIN_ROOM <= len(before) <= room else cut_words(text, room)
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
    # HEADLINE_MAX_CHARS — цель для модели; законченную фразу чуть длиннее не режем, пока название помещается целиком
    room = limit - len(tail) - len(TITLE_SEPARATOR)
    head = headline(pick_parts(parts, category, name), category, room) if room >= MIN_ROOM else ""
    if not head and room >= MIN_ROOM:
        head = cut_words(clean_line(stream_title), room)
    return head + TITLE_SEPARATOR + tail if head else tail[:limit]


def complaint(text: str, room: int, name: str) -> str | None:
    """Чем плоха фраза от модели; None — годится."""
    if not text:
        return "пусто"
    if len(text) > room:
        return f"в нём {len(text)} символов, а нужно не больше {room}"
    if _STREAMER_WORD.search(text):
        return "в нём слово «стрим» или «стример»"
    if _AUTHOR_WORD.search(text):
        return "в нём слово «автор» или «блогер»: об авторе не говорят, называют только само событие"
    if name and _key(name) in _key(text):
        return "в нём имя автора"
    if _BUREAUCRATIC.search(text):
        return "в нём канцелярские «обсуждение», «разговор о» или «вопрос о»"
    if _EMPTY_QUESTION.search(text):
        return "в нём пустой вопрос вроде «что дальше»: замени его конкретным событием"
    if text.count(",") >= 2:
        return "это перечисление тем, а нужна одна фраза"
    if has_profanity(text):
        return "в нём мат"
    letters = [c for c in text if c.isalpha()]
    if len(letters) > 10 and sum(c.isupper() for c in letters) > len(letters) * 0.6:
        return "оно написано капсом"
    return None


def system_prompt(category: str) -> str:
    """Задание модели: у разговорного и игрового ролика свои порядок событий и вид названия."""
    return "\n\n".join((_INTRO, _TALK if is_talk(category) else _GAME, _RULES))


def answered_headline(data: dict, common: frozenset[str] = frozenset()) -> str:
    """Начало названия из ответа модели: готовое или «завязка: кульминация», где завязка — приезд или происшествие.

    common — слова, которые в расшифровке пишутся с маленькой буквы: с такого вторая часть не начинается с большой.
    """
    if data.get("headline"):
        return _clean(str(data["headline"]))
    arrival, incident, scene, decision = (_clean(str(data.get(name) or "")) for name in TALK_FIELDS)
    if decision and not decision.endswith("?"):
        decision += "?"
    # На новом месте ролик — про то, что там происходит; без переезда выбор автора важнее сцены
    opening, climax = (arrival, scene or decision) if arrival else (incident, decision or scene)
    if opening and climax and (_INFINITIVE_FIRST.match(climax) or climax.split()[0].lower() in common):
        climax = climax[0].lower() + climax[1:]
    words = climax.split()
    if len(words) > 3 and words[-2].lower() in _TRAILING_WORDS and f" {words[-2]} {words[-1]}".lower() in opening.lower():
        climax = " ".join(words[:-2])  # «Первый вечер на вилле: … на вилле»
    text = ": ".join(filter(None, (opening, climax)))
    return text[:1].upper() + text[1:]


def lowercase_words(moments: Sequence[Moment], phrases: Sequence[Phrase]) -> frozenset[str]:
    """Слова, встреченные в расшифровке и темах с маленькой буквы, то есть не имена."""
    text = " ".join([*(moment.topic for moment in moments), *(phrase.text for phrase in phrases)])
    return frozenset(re.findall(r"\b[а-яё]{3,}\b", text))


def digest(phrases: Sequence[Phrase], limit: int = TRANSCRIPT_MAX_CHARS) -> str:
    """Расшифровка по минутам: «[ч:мм] фразы». Слишком длинная прореживается поровну в каждой минуте."""
    minutes: dict[int, list[str]] = {}
    for phrase in phrases:
        minutes.setdefault(int(phrase.start // 60), []).append(phrase.text.strip())
    blocks = [(minute, " ".join(texts)) for minute, texts in sorted(minutes.items())]
    total = sum(len(text) + 10 for _, text in blocks)
    share = min(1.0, limit / total) if total else 1.0
    return "\n".join(
        f"[{minute // 60}:{minute % 60:02d}] {text if share == 1.0 else cut_words(text, max(40, int(len(text) * share)))}"
        for minute, text in blocks
    )


def build_user_prompt(category: str, moments: Sequence[Moment], room: int, phrases: Sequence[Phrase] = ()) -> str:
    longest = sorted(moments, key=lambda moment: moment.duration, reverse=True)[:MAX_MOMENTS]
    lines = [
        # «Стример …» в начале тем модель переписывает в название, поэтому это слово убирается
        f"{transcript.fmt_time(m.start)}, {m.duration / 60:.1f} мин, {m.kind}: {_STREAMER_PREFIX.sub('', m.topic)}"
        for m in sorted(longest, key=lambda moment: moment.start)
    ]
    kind = "разговорная часть" if is_talk(category) else "игровая часть"
    if is_talk(category):
        opening = room * 2 // 5
        length = f"arrival и incident — до {opening} символов, scene и decision — до {room - opening - 2}"
    else:
        length = f"headline — не больше {room} символов"
    text = (
        f"Категория Twitch: {category} ({kind})\n"
        f"Длина: {length}. Это очень коротко.\n\n"
        "Моменты:\n" + "\n".join(lines)
    )
    return text + ("\n\nРасшифровка по минутам:\n" + digest(phrases) if phrases else "")


async def suggest(
    ask: Ask,
    *,
    category: str,
    name: str,
    moments: Sequence[Moment],
    phrases: Sequence[Phrase] = (),
    part: int | None = None,
    effort: str = "medium",
) -> tuple[list, claude.Usage]:
    """Начало названия от модели (список из одной фразы; пустой — не вышло) и расход."""
    usage = claude.Usage()
    if not moments:
        return [], usage
    room = room_for_headline(category, name, part)
    schema = TALK_SCHEMA if is_talk(category) else GAME_SCHEMA
    system, prompt = system_prompt(category), build_user_prompt(category, moments, room, phrases)
    common = lowercase_words(moments, phrases)
    spare, note = "", ""
    for _ in range(ATTEMPTS):
        data, used = await ask(system=system, user=prompt + note, schema=schema, effort=effort, max_tokens=MAX_TOKENS)
        usage.add(used)
        text = answered_headline(data, common)
        reason = complaint(text, room, name)
        if reason is None:
            return [text], usage
        # запасной вариант: не идеальный, но без мата — pick_parts уберёт «Стример» в начале, compose обрежет
        if pick_parts([text], category, name) and (not spare or len(text) < len(spare)):
            spare = text
        note = f"\n\nПредыдущий вариант «{text}» не годится: {reason}. Дай другой."
    return ([spare] if spare else []), usage
