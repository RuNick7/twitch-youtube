"""Файлы превью в data_dir: фото стримеров (faces/<логин>/) и готовые, но ещё не поставленные картинки (thumbs/)."""

from __future__ import annotations

from pathlib import Path

from .ai import compose
from .config import Settings
from .context import App
from .db import Streamer, channel_mates


async def find(app: App, streamer: Streamer) -> dict:
    """Вырезы эмоций стримера (см. compose.load_faces). Фото общие для его каналов Twitch: годится папка любого.

    Пусто — фото не подготовлены, и превью этому стримеру бот не делает.
    """
    async with app.sessions() as session:
        mates = await channel_mates(session, streamer)
    for login in [streamer.login, *(mate.login for mate in mates if mate.id != streamer.id)]:
        faces = compose.load_faces(app.settings.data_dir / "faces" / login)
        if faces:
            return faces
    return {}


def wanted(settings: Settings) -> bool:
    """Нужны ли этому стримеру превью (без учёта согласия и фото)."""
    return bool(
        settings.ai_enabled
        and settings.ai_apply
        and settings.ai_thumbnails
        and settings.openrouter_api_key
        and settings.ai_daily_limit_usd > 0
    )


def preview_path(settings: Settings, segment_id: int) -> Path:
    return settings.data_dir / "thumbs" / f"{segment_id}.jpg"
