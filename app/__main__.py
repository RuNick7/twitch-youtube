"""Точка входа: бот, слежение за каналом и клипами, очередь загрузки, проверка роликов,
ежедневная сверка с YouTube и обновление yt-dlp в одном процессе."""

from __future__ import annotations

import asyncio
import logging
from zoneinfo import ZoneInfo

import httpx
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from sqlalchemy.ext.asyncio import async_sessionmaker

from .analyst import Analyst
from .bot import router
from .checker import Checker
from .config import Settings
from .consent import prompt_update
from .context import App
from .crypto import Vault
from .db import adopt_legacy_state, get_streamer, init_db, make_engine
from .refresher import Refresher
from .retitle import Applier
from .shorts import ShortsScout
from .streamers import watched
from .thumbs import Thumbnailer
from .tiktok import TikTok
from .tools import update_ytdlp, ytdlp_version
from .watcher import TitleTracker, Watcher
from .worker import Worker
from .youtube import YouTubeClient

log = logging.getLogger("app")

YTDLP_UPDATE_INTERVAL = 24 * 3600


async def keep_ytdlp_fresh(app: App) -> None:
    """Twitch периодически ломает yt-dlp, а исправления приходят со свежими версиями."""
    while True:
        await asyncio.sleep(YTDLP_UPDATE_INTERVAL)
        await update_ytdlp()
        app.ytdlp_version = await ytdlp_version()
        log.info("yt-dlp: %s", app.ytdlp_version)


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    settings = Settings()
    settings.data_dir.mkdir(parents=True, exist_ok=True)

    engine = make_engine(settings.db_path)
    await init_db(engine)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions() as session, session.begin():
        streamer = await get_streamer(session, settings.twitch_channel)
        await adopt_legacy_state(session, streamer, settings.streamer_name)

    bot = Bot(
        settings.telegram_bot_token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML, link_preview_is_disabled=True),
    )
    async with bot, httpx.AsyncClient(timeout=httpx.Timeout(30.0)) as http:
        app = App(
            settings=settings,
            sessions=sessions,
            bot=bot,
            http=http,
            youtube=YouTubeClient(settings.google_client_id, settings.google_client_secret, http),
            vault=Vault(settings.secret_key),
            tz=ZoneInfo(settings.tz),
        )
        if app.owner_id is not None:
            app.report_username = (await bot.me()).username or ""
        app.ytdlp_version = await ytdlp_version()
        log.info("yt-dlp: %s", app.ytdlp_version)
        log.info("Стримеры: %s", ", ".join(streamer.login for streamer in await watched(app)))

        dispatcher = Dispatcher()
        dispatcher["app"] = app
        dispatcher.include_router(router)

        app.spawn(Worker(app).run())
        app.spawn(Checker(app).run())
        app.spawn(Refresher(app).run())
        app.spawn(Analyst(app).run())  # без ключей нейросетей просто ждёт
        app.spawn(Applier(app).run())
        app.spawn(Thumbnailer(app).run())
        app.tiktok = TikTok(app)
        app.spawn(app.tiktok.run())
        # Shorts можно включить отдельному стримеру, поэтому клипы проверяются всегда
        scout = ShortsScout(app)
        app.spawn(scout.run())
        if app.tiktok.accounts:
            app.spawn(scout.run_tiktok())
        if settings.watch_interval_sec > 0:
            app.spawn(Watcher(app).run())
        if settings.title_poll_sec > 0:
            app.spawn(TitleTracker(app).run())
        app.spawn(keep_ytdlp_fresh(app))
        if app.owner_id is None:
            log.warning("TELEGRAM_OWNER_ID не задан: напишите боту /start, чтобы узнать свой ID")
        else:
            await app.notify("🟢 Бот запущен", silent=True)
            await prompt_update(app)
        try:
            await dispatcher.start_polling(bot)
        finally:
            await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
