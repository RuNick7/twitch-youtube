"""Превью ролика: надпись, эмоция и предметы по разметке (Haiku) и подсказка для фона (модель изображений).

Модель рисует только фон с надписью. Настоящее фото стримера поверх накладывает бот (compose.py), поэтому
лицо нейросетям не передаётся.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from typing import Sequence

from ..segments import clean_line
from . import claude, titles, transcript
from .timeline import Ask, Moment

# Эмоции — это имена файлов вырезов в data/faces/<логин>/
EMOTIONS = {
    "smile": "улыбка",
    "laugh": "смех",
    "surprise": "удивление",
    "serious": "серьёзное лицо",
    "upset": "расстройство",
    "angry": "возмущение",
    "thinking": "задумчивость",
}
CAPTION_MAX_WORDS = 4
CAPTION_MAX_CHARS = 24  # две крупные строки; длиннее на телефоне не читается
SCENE_MAX_CHARS = 300
MAX_MOMENTS = 60  # самых длинных: превью строится по главному
MAX_TOKENS = 4000
ATTEMPTS = 2

SYSTEM = """Ты готовишь превью (обложку) YouTube-ролика с фрагментом стрима по названию ролика и списку моментов.

Верни три поля:
- caption: надпись на превью по-русски, 2–4 слова, не длиннее 24 знаков. Это крючок из названия ролика: самое интересное в нём. Только то, что было в моментах; без мата, оскорблений, эмодзи, кавычек, имени стримера и названия игры.
- emotion: выражение лица стримера, которое подходит этому событию, — одно из: smile (улыбка), laugh (смех), surprise (удивление), serious (серьёзное лицо), upset (расстройство), angry (возмущение), thinking (задумчивость).
- scene: что нарисовать на фоне, одним-двумя предложениями по-английски. Для разговорного ролика — один или два настоящих конкретных предмета, о которых шла речь (какое именно устройство, вещь, еда). Для игры — главное событие как сцена мира игры: место, предметы, существа и враги, без самого игрока. Без людей, брендовых логотипов, крови, оружия, направленного на людей, алкоголя, наркотиков и политической символики; если тема об этом, выбери нейтральный предмет."""

SCHEMA = {
    "type": "object",
    "properties": {
        "caption": {"type": "string"},
        "emotion": {"type": "string", "enum": list(EMOTIONS)},
        "scene": {"type": "string"},
    },
    "required": ["caption", "emotion", "scene"],
    "additionalProperties": False,
}

_COMMON = (
    "The right 45% of the frame must stay empty: only the plain continuation of the background, with no objects, "
    "characters or text there, because a photo of a person will be pasted into it later. No real people and no player "
    "character. No logos, brand names or printed labels on any object. No blood, gore, nudity, alcohol, drugs or "
    "political symbols. No other text, numbers or interface elements. One continuous picture without panels, frames or "
    "dividing lines."
)


@dataclass(frozen=True)
class Spec:
    caption: str  # заглавными
    emotion: str  # ключ EMOTIONS
    scene: str  # по-английски


def dump(spec: Spec) -> str:
    return json.dumps(asdict(spec), ensure_ascii=False)


def load(text: str | None) -> Spec | None:
    """Сохранённое описание превью; None — его нет или оно испорчено."""
    try:
        return parse(json.loads(text)) if text else None
    except ValueError:
        return None


def parse(data: object) -> Spec | None:
    """Описание превью из ответа модели; None — надпись или сцена не годятся."""
    if not isinstance(data, dict):
        return None
    caption = clean_line(str(data.get("caption") or "")).strip(" \"'«».,:;-—").upper()
    scene = clean_line(str(data.get("scene") or ""))[:SCENE_MAX_CHARS].strip()
    words = caption.split()
    if not words or len(words) > CAPTION_MAX_WORDS or len(caption) > CAPTION_MAX_CHARS or titles.has_profanity(caption):
        return None
    if not scene or '"' in caption:
        return None
    emotion = str(data.get("emotion") or "")
    return Spec(caption, emotion if emotion in EMOTIONS else "smile", scene)


def build_user_prompt(category: str, title: str, moments: Sequence[Moment]) -> str:
    longest = sorted(sorted(moments, key=lambda m: -m.duration)[:MAX_MOMENTS], key=lambda m: m.start)
    lines = "\n".join(f"{transcript.fmt_time(m.duration)} {m.topic}" for m in longest)
    kind = "разговорный" if titles.is_talk(category) else "игровой"
    return (
        f"Категория: {category} ({kind} ролик)\n"
        f"Название ролика: {title}\n\n"
        f"Моменты (длительность и тема):\n{lines}"
    )


async def suggest(
    ask: Ask, *, category: str, title: str, moments: Sequence[Moment], effort: str = "low"
) -> tuple[Spec | None, claude.Usage]:
    """Надпись, эмоция и сцена для превью ролика и расход. None — подходящего ответа не получилось."""
    usage = claude.Usage()
    if not moments:
        return None, usage
    for _ in range(ATTEMPTS):
        data, used = await ask(
            system=SYSTEM,
            user=build_user_prompt(category, title, moments),
            schema=SCHEMA,
            effort=effort,
            max_tokens=MAX_TOKENS,
        )
        usage.add(used)
        spec = parse(data)
        if spec:
            return spec, usage
    return None, usage


def background_prompt(category: str, spec: Spec) -> str:
    """Подсказка модели изображений: разговор — спокойный фон с предметами, игра — сцена в стиле игры."""
    if titles.is_talk(category):
        return "\n".join([
            "Create a background for a YouTube thumbnail, 16:9. Calm and clean editorial style: one soft muted background "
            "color, soft studio light, natural shadows. No neon, glow, sparks or particles.",
            f'Caption in the left half: write exactly "{spec.caption}" in large uppercase Russian letters in the Oswald '
            "Bold font, two lines at the top left, flat white or black, high contrast. Spell it letter for letter.",
            f"Below the caption, still in the left half, show: {spec.scene}",
            _COMMON,
        ])
    game = clean_line(category).replace('"', "")
    return "\n".join([
        f'Create a background for a YouTube thumbnail, 16:9, for the game "{game}": the world and art style of this game, '
        "cinematic, with rim light and a few floating sparks.",
        f"In the left half: {spec.scene}",
        f'Caption: write exactly "{spec.caption}" in giant uppercase Russian letters in the Oswald Bold font, two lines at '
        "the top left, warm yellow-to-orange gradient with a thick dark outline. Spell it letter for letter.",
        f'Game name: write "{game.upper()}" in the Oswald font, one third of the caption height, white on a dark plate at '
        "the bottom left.",
        _COMMON,
    ])
