"""Подготовка MP4 для карточки Telegram и публикации в TikTok."""

from __future__ import annotations

import re
from pathlib import Path

from .tools import ToolError, run


LANDSCAPE = "16x9"
PORTRAIT = "9x16"
TELEGRAM_VIDEO_LIMIT = 50_000_000
# Сохраняем весь кадр. Для нестандартного источника добавляем поля внутри горизонтального 16:9.
LANDSCAPE_FILTER = (
    "scale='min(iw,1920)':'min(ih,1080)':force_original_aspect_ratio=decrease:force_divisible_by=2,"
    "pad='max(iw,2*round(ih*8/9))':'max(ih,2*round(iw*9/32))':(ow-iw)/2:(oh-ih)/2"
)
# Размеры кратны 18×32 для точного 9:16 и чётных сторон YUV420.
PORTRAIT_FILTER = (
    "crop='18*min(trunc(iw/18),trunc(ih/32))':'ow*16/9',"
    "scale='max(360,min(iw,1080))':-2"
)


async def render_tiktok(source: Path, destination: Path, layout: str) -> None:
    import imageio_ffmpeg

    ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    _, _, info = await run(ffmpeg, "-hide_banner", "-i", str(source), timeout=30)
    if not re.search(r"Stream #0:\d+.*: Video:", info):
        raise ToolError("FFmpeg не нашёл видео в клипе")
    audio = ["-map", "0:a:0"]
    extra_input = []
    if not re.search(r"Stream #0:\d+.*: Audio:", info):
        extra_input = ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"]
        audio = ["-map", "1:a:0", "-shortest"]
    framing = {LANDSCAPE: LANDSCAPE_FILTER, PORTRAIT: PORTRAIT_FILTER}[layout]
    code, _, err = await run(
        ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
        "-threads", "2", "-noautorotate", "-display_rotation:v:0", "0", "-i", str(source), *extra_input,
        "-map", "0:v:0", *audio, "-map_metadata", "-1",
        "-vf", f"{framing},setsar=1,fps='min(source_fps,60)',format=yuv420p",
        "-c:v", "libx264", "-threads", "2", "-preset", "veryfast", "-crf", "21", "-maxrate", "5M", "-bufsize", "10M",
        "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", str(destination),
        timeout=900,
    )
    if code != 0:
        raise ToolError(f"ffmpeg: {err.strip()[-300:] or code}")
    if destination.stat().st_size > TELEGRAM_VIDEO_LIMIT:
        raise ToolError("MP4 больше 50 МБ и не помещается в Telegram")
