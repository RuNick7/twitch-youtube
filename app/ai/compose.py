"""Сборка превью: на фон от модели изображений накладывается настоящий вырез стримера (Pillow).

Вырезы лежат в data/faces/<логин>/: <эмоция>.png с прозрачным фоном и faces.json — {эмоция: [x, y, ширина, высота]}
рамка лица внутри выреза. Само лицо не меняется: только масштаб, тень или обводка вокруг.
"""

from __future__ import annotations

import io
import json
from pathlib import Path

WIDTH, HEIGHT = 1280, 720
MAX_BYTES = 2_000_000
FACE_WIDTH = 0.215  # доля ширины кадра под лицо
FACE_X, FACE_Y = 0.765, 0.40  # центр лица
# Широкая поза: лицо сдвигается правее (не дальше FACE_X_WIDE), а если мало — вырез уменьшается. Левее LEFT_MOST
# не заходит ничего, левее CAPTION_EDGE — то, что на высоте головы и выше: там надпись
FACE_X_WIDE, LEFT_MOST, CAPTION_EDGE = 0.83, 0.42, 0.52
HEAD_ROOM = 0.04


class ComposeError(RuntimeError):
    pass


def load_faces(folder: Path) -> dict[str, tuple[Path, tuple[int, int, int, int]]]:
    """Эмоции стримера, для которых есть и вырез, и рамка лица. Пусто — фото не подготовлены."""
    try:
        boxes = json.loads((folder / "faces.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    faces = {}
    for emotion, box in boxes.items() if isinstance(boxes, dict) else ():
        picture = folder / f"{emotion}.png"
        if picture.is_file() and isinstance(box, list) and len(box) == 4 and all(isinstance(v, int) for v in box):
            if box[2] > 0 and box[3] > 0:
                faces[emotion] = (picture, tuple(box))
    return faces


def pick(faces: dict, emotion: str) -> str:
    """Эмоция из набора: нужная, а если её нет — улыбка или любая."""
    for name in (emotion, "smile"):
        if name in faces:
            return name
    return sorted(faces)[0]


def place(
    frame: tuple[int, int], cutout: tuple[int, int], box: tuple[int, int, int, int], upper: int
) -> tuple[float, int, int]:
    """Масштаб выреза и левый верхний угол на кадре frame.

    upper — самый левый непрозрачный столбец выреза на высоте головы и выше (см. upper_edge).
    """
    width, height = frame
    x, y, w, h = box
    scale = FACE_WIDTH * width / w
    center = x + w / 2
    # (граница на кадре, на сколько центр лица правее крайней точки выреза)
    limits = [(LEFT_MOST * width, center), (CAPTION_EDGE * width, center - upper)]
    needed = max(edge + reach * scale for edge, reach in limits)
    target = min(max(FACE_X * width, needed), FACE_X_WIDE * width)
    for edge, reach in limits:
        if reach > 0:
            scale = min(scale, (target - edge) / reach)
    left = round(target - center * scale)
    tall = round(cutout[1] * scale)
    top = max(round(FACE_Y * height - (y + h / 2) * scale), round(HEAD_ROOM * height))
    top = max(top, height - tall)  # туловище доходит до нижнего края
    return scale, left, top


def upper_edge(alpha, box: tuple[int, int, int, int]) -> int:
    """Самый левый непрозрачный столбец маски от верха выреза до подбородка; пусто — левый край лица."""
    x, y, _, h = box
    found = alpha.crop((0, 0, alpha.width, max(1, min(alpha.height, y + h)))).point(lambda v: 255 if v > 8 else 0).getbbox()
    return found[0] if found else x


def compose(background: bytes, face: Path, box: tuple[int, int, int, int], *, outline: bool) -> bytes:
    """JPEG 1280×720 не больше MAX_BYTES. outline — светлая обводка с тёплым свечением (игры), иначе тень."""
    from PIL import Image, ImageFilter, UnidentifiedImageError  # нужен только здесь

    try:
        base = Image.open(io.BytesIO(background)).convert("RGB")
        person = Image.open(face).convert("RGBA")
    except (OSError, UnidentifiedImageError) as exc:
        raise ComposeError(f"картинку не открыть: {exc}") from exc
    # фон приводится к 16:9 с обрезкой лишнего: разные размеры моделей не искажают картинку
    ratio = max(WIDTH / base.width, HEIGHT / base.height)
    base = base.resize((round(base.width * ratio), round(base.height * ratio)), Image.LANCZOS)
    dx, dy = (base.width - WIDTH) // 2, (base.height - HEIGHT) // 2
    result = base.crop((dx, dy, dx + WIDTH, dy + HEIGHT)).convert("RGBA")

    scale, left, top = place((WIDTH, HEIGHT), person.size, box, upper_edge(person.getchannel("A"), box))
    person = person.resize((max(1, round(person.width * scale)), max(1, round(person.height * scale))), Image.LANCZOS)
    layer = Image.new("RGBA", result.size, (0, 0, 0, 0))
    layer.paste(person, (left, top), person)
    alpha = layer.getchannel("A")
    if outline:
        glow = alpha.filter(ImageFilter.MaxFilter(19)).filter(ImageFilter.GaussianBlur(13))
        warm = Image.new("RGBA", result.size, (255, 170, 60, 0))
        warm.putalpha(glow.point(lambda v: int(v * 0.85)))
        result.alpha_composite(warm)
        rim = Image.new("RGBA", result.size, (255, 255, 255, 0))
        rim.putalpha(alpha.filter(ImageFilter.MaxFilter(9)))
        result.alpha_composite(rim)
    else:
        moved = Image.new("L", result.size, 0)
        moved.paste(alpha, (-17, 6))
        shadow = Image.new("RGBA", result.size, (0, 0, 0, 0))
        shadow.putalpha(moved.filter(ImageFilter.GaussianBlur(20)).point(lambda v: int(v * 0.5)))
        result.alpha_composite(shadow)
    result.alpha_composite(layer)

    flat = result.convert("RGB")
    for quality in (92, 85, 75, 60):
        out = io.BytesIO()
        flat.save(out, "JPEG", quality=quality, optimize=True)
        if out.tell() <= MAX_BYTES:
            return out.getvalue()
    raise ComposeError("превью не укладывается в размер")
