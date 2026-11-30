"""Превью на роликах: настоящая база; картинки, сборка, YouTube и Telegram — поддельные."""
import json
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from zoneinfo import ZoneInfo

try:
    import aiosqlite  # noqa: F401
    import greenlet  # noqa: F401
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app import analyst, faces, retitle, thumbs
    from app.ai import claude, compose, images, pipeline, thumbnail, timeline
    from app.bot import _streamer_status
    from app.checker import Checker
    from app.config import Settings
    from app.consent import CONSENT_VERSION, THUMBS_SINCE
    from app.context import App
    from app.db import AiResult, AiSpend, Segment, Status, Streamer, Vod, init_db, make_engine, utcnow
    from app.youtube import AuthError, YouTubeError
except ImportError:  # без зависимостей из requirements.txt: эти тесты идут в тестовом образе
    raise unittest.SkipTest("нужны зависимости бота")

SPEC = thumbnail.Spec("ПРОПАЛИ СУНДУКИ", "upset", "An empty cleared spot.")
JPEG = b"\xff\xd8preview"


class FakeYouTube:
    def __init__(self):
        self.pictures: list[tuple[str, bytes]] = []
        self.published: list[str] = []
        self.errors: list[Exception] = []

    async def set_thumbnail(self, token, video_id, picture):
        if self.errors:
            raise self.errors.pop(0)
        self.pictures.append((video_id, picture))

    async def videos(self, token, ids):
        return {i: {"status": {"uploadStatus": "processed", "privacyStatus": "private"},
                    "contentDetails": {"duration": "PT1H"}} for i in ids}

    async def set_privacy(self, token, video_id, privacy, current):
        self.published.append(video_id)
        return {"privacyStatus": privacy}


class RecordingApp(App):
    async def notify(self, text, *, markup=None, reply_to=None, silent=False):
        self.sent.append(SimpleNamespace(text=text, reply_to=reply_to))

    async def notify_photo(self, picture, caption, *, reply_to=None):
        self.photos.append(SimpleNamespace(picture=picture, caption=caption, reply_to=reply_to))

    async def refresh_segment(self, segment_id):
        pass


class Case(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name)
        self.engine = make_engine(self.data / "app.db")
        await init_db(self.engine)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        self.youtube = FakeYouTube()
        self.generated: list[str] = []
        self.composed: list[tuple] = []
        self.image_error = None
        self.add_faces("somebody")

        async def generate(http, key, prompt):
            if self.image_error:
                raise self.image_error
            self.generated.append(prompt)
            return b"background", 0.05

        def build(background, face, box, *, outline):
            self.composed.append((background, face.name, box, outline))
            return JPEG

        for target, name, value in ((images, "generate", generate), (compose, "compose", build)):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    async def asyncTearDown(self):
        await self.engine.dispose()
        self.tmp.cleanup()

    def add_faces(self, login, emotions=("smile", "upset")):
        folder = self.data / "faces" / login
        folder.mkdir(parents=True, exist_ok=True)
        for emotion in emotions:
            (folder / f"{emotion}.png").write_bytes(b"png")
        (folder / "faces.json").write_text(json.dumps({emotion: [1, 2, 3, 4] for emotion in emotions}))

    async def prepare(self, consent=CONSENT_VERSION, status=Status.PROCESSING, youtube_id="yt1", spec=SPEC, paused=False,
                      category="Minecraft", publish_after=None, login="somebody", result=True, **settings):
        values = dict(_env_file=None, telegram_bot_token="t", telegram_owner_id=1, twitch_channel="somebody",
                      secret_key="k", data_dir=self.data, openrouter_api_key="o", anthropic_api_key="a")
        values.update(settings)
        app = RecordingApp(settings=Settings(**values), sessions=self.sessions, bot=None, http=None,
                           youtube=self.youtube, vault=SimpleNamespace(decrypt=lambda value: "token"), tz=ZoneInfo("UTC"))
        app.sent, app.photos = [], []
        self.app = app
        async with self.sessions() as session, session.begin():
            streamer = Streamer(login=login, youtube_token="enc", youtube_channel_id="UC1", title_name="Стример",
                                consent_version=consent, paused=paused)
            session.add(streamer)
            await session.flush()
            session.add(Vod(id="1", streamer_id=streamer.id, title="Стрим", duration=3600))
            await session.flush()
            segment = Segment(vod_id="1", idx=1, start=0, end=3600, category=category, title="Откат <мира>",
                              youtube_id=youtube_id, status=status, tg_message_id=7, expected_duration=3600,
                              publish_after=publish_after)
            session.add(segment)
            await session.flush()
            if result:
                session.add(AiResult(segment_id=segment.id, title="т", from_model=True,
                                     thumb_spec=thumbnail.dump(spec) if spec else None, applied_at=utcnow()))
        self.streamer, self.segment_id = streamer, segment.id
        return app

    async def result(self):
        async with self.sessions() as session:
            return await session.get(AiResult, self.segment_id)

    async def tick(self):
        await thumbs.Thumbnailer(self.app).tick()

    async def retry_now(self):
        async with self.sessions() as session, session.begin():
            row = await session.get(AiResult, self.segment_id)
            row.thumb_retry_at = None

    async def check_now(self):
        async with self.sessions() as session, session.begin():
            segment = await session.get(Segment, self.segment_id)
            segment.check_at = utcnow()

    def cached(self):
        return faces.preview_path(self.app.settings, self.segment_id)


class ThumbnailerTest(Case):
    async def test_preview_is_made_put_on_the_video_once_and_shown(self):
        app = await self.prepare()
        await self.tick()
        self.assertEqual(self.youtube.pictures, [("yt1", JPEG)])
        [prompt] = self.generated
        self.assertIn('"ПРОПАЛИ СУНДУКИ"', prompt)
        self.assertIn('Game name: write "MINECRAFT"', prompt)
        self.assertEqual(self.composed, [(b"background", "upset.png", (1, 2, 3, 4), True)])
        row = await self.result()
        self.assertIsNotNone(row.thumb_applied_at)
        self.assertFalse(self.cached().exists())
        async with self.sessions() as session:
            [spent] = (await session.scalars(select(AiSpend))).all()
        self.assertEqual((spent.kind, spent.usd, spent.vod_id), ("image", 0.05, "1"))
        [photo] = app.photos
        self.assertEqual((photo.picture, photo.reply_to), (JPEG, 7))
        self.assertIn("Откат &lt;мира&gt;", photo.caption)
        self.assertIn("studio.youtube.com/video/yt1", photo.caption)
        await self.tick()
        self.assertEqual((len(self.youtube.pictures), len(self.generated)), (1, 1))

    async def test_talk_videos_get_a_shadow_instead_of_a_rim(self):
        await self.prepare(category="Just Chatting")
        await self.tick()
        self.assertFalse(self.composed[0][3])
        self.assertNotIn("Game name", self.generated[0])

    async def test_nothing_is_spent_when_not_allowed(self):
        cases = ({"consent": THUMBS_SINCE - 1}, {"ai_thumbnails": False}, {"ai_apply": False}, {"ai_enabled": False},
                 {"openrouter_api_key": ""}, {"ai_daily_limit_usd": 0}, {"paused": True}, {"login": "nophotos"},
                 {"spec": None}, {"youtube_id": None}, {"status": Status.QUEUED}, {"status": Status.FORGOTTEN})
        for options in cases:
            await self.asyncTearDown()
            await self.asyncSetUp()
            app = await self.prepare(**options)
            await self.tick()
            self.assertEqual((self.generated, self.youtube.pictures, app.photos, app.sent), ([], [], [], []), options)
            self.assertIsNone((await self.result()).thumb_applied_at, options)

    async def test_published_video_gets_a_preview_too(self):
        await self.prepare(status=Status.PUBLISHED)
        await self.tick()
        self.assertEqual(len(self.youtube.pictures), 1)

    async def test_photos_of_the_second_channel_of_the_streamer_are_used(self):
        await self.prepare(login="somebody_night")
        async with self.sessions() as session, session.begin():
            session.add(Streamer(login="somebody", youtube_token="enc", youtube_channel_id="UC1", title_name="Стример"))
        await self.tick()
        self.assertEqual(len(self.youtube.pictures), 1)

    async def test_failed_upload_keeps_the_paid_picture(self):
        await self.prepare()
        self.youtube.errors = [YouTubeError("сбой", "backendError", 500)]
        await self.tick()
        row = await self.result()
        self.assertEqual((row.thumb_attempts, row.thumb_applied_at), (1, None))
        self.assertTrue(self.cached().exists())
        await self.tick()  # раньше срока повтора
        self.assertEqual(self.youtube.pictures, [])
        await self.retry_now()
        await self.tick()
        self.assertEqual((len(self.generated), len(self.youtube.pictures)), (1, 1))

    async def test_gives_up_after_three_failures_and_says_so_once(self):
        app = await self.prepare()
        self.image_error = images.ImageError("модель недоступна")
        for _ in range(thumbs.ATTEMPTS + 2):
            await self.retry_now()
            await self.tick()
        self.assertEqual((await self.result()).thumb_attempts, thumbs.ATTEMPTS)
        [message] = app.sent
        self.assertIn("Не получилось поставить превью", message.text)
        self.assertFalse(self.cached().exists())

    async def test_youtube_rate_limit_does_not_spend_attempts(self):
        for error in (YouTubeError("часто", "uploadRateLimitExceeded", 429), YouTubeError("квота", "quotaExceeded", 403)):
            await self.asyncTearDown()
            await self.asyncSetUp()
            app = await self.prepare()
            self.youtube.errors = [error]
            await self.tick()
            row = await self.result()
            self.assertEqual((row.thumb_attempts, app.sent), (None, []), error)
            self.assertIsNotNone(row.thumb_retry_at)

    async def test_channel_without_custom_thumbnails_is_told_once(self):
        app = await self.prepare()
        self.youtube.errors = [YouTubeError("нельзя", "forbidden", 403)]
        await self.tick()
        row = await self.result()
        self.assertEqual(row.thumb_attempts, thumbs.ATTEMPTS)
        [message] = app.sent
        self.assertIn("не даёт ставить свои обложки", message.text)
        await thumbs._no_permission(app, self.segment_id)
        self.assertEqual(len(app.sent), 1)
        self.assertFalse(self.cached().exists())

    async def test_deleted_video_is_left_alone(self):
        app = await self.prepare()
        self.youtube.errors = [YouTubeError("нет ролика", "videoNotFound", 404)]
        await self.tick()
        self.assertIsNotNone((await self.result()).thumb_applied_at)
        self.assertEqual((app.photos, app.sent), ([], []))

    async def test_busy_image_service_does_not_spend_attempts(self):
        app = await self.prepare()
        self.image_error = images.ImageError("подождите", later=True)
        await self.tick()
        row = await self.result()
        self.assertEqual((row.thumb_attempts, app.sent), (None, []))
        self.assertIsNotNone(row.thumb_retry_at)

    async def test_daily_limit_postpones_to_tomorrow(self):
        app = await self.prepare(ai_daily_limit_usd=0.5)
        await analyst.spend(app, "1", "speech", 0.47)
        await self.tick()
        row = await self.result()
        self.assertEqual((self.generated, row.thumb_attempts), ([], None))
        self.assertGreater(row.thumb_retry_at.replace(tzinfo=None), utcnow().replace(tzinfo=None))
        [message] = app.sent
        self.assertIn("Дневной лимит", message.text)

    async def test_lost_access_is_left_to_the_checker(self):
        await self.prepare()
        self.youtube.errors = [AuthError("отозван")]
        await self.tick()
        row = await self.result()
        self.assertEqual(row.thumb_attempts, None)
        self.assertIsNotNone(row.thumb_retry_at)

    async def test_new_analysis_during_drawing_leaves_no_stale_picture(self):
        app = await self.prepare()

        async def set_thumbnail(token, video_id, picture):
            await analyst.queue(app, "1")  # владелец отправил /ai, пока рисовалась картинка
            raise YouTubeError("сбой", "backendError", 500)

        self.youtube.set_thumbnail = set_thumbnail
        await self.tick()
        self.assertEqual((app.sent, await self.result()), ([], None))
        self.assertFalse(self.cached().exists())

    async def test_new_analysis_forgets_the_old_picture(self):
        app = await self.prepare()
        self.cached().parent.mkdir(parents=True)
        self.cached().write_bytes(b"old")
        await analyst.queue(app, "1")
        self.assertFalse(self.cached().exists())
        self.assertIsNone(await self.result())


class BeforePublishTest(Case):
    async def check(self, app):
        async with self.sessions() as session:
            segment = await session.get(Segment, self.segment_id)
            streamer = await session.get(Streamer, self.streamer.id)
        return await thumbs.before_publish(app, segment, streamer)

    async def test_publication_waits_for_a_preview_but_not_forever(self):
        app = await self.prepare(publish_after=utcnow())
        self.assertTrue(await self.check(app))
        self.assertTrue(app.thumb_wake.is_set())
        await self.asyncTearDown()
        await self.asyncSetUp()
        app = await self.prepare(publish_after=utcnow() - retitle.HOLD - timedelta(minutes=1))
        self.assertFalse(await self.check(app))

    async def test_no_waiting_when_there_will_be_no_preview(self):
        for options in ({"consent": THUMBS_SINCE - 1}, {"spec": None}, {"result": False}, {"login": "nophotos"},
                        {"ai_thumbnails": False}):
            await self.asyncTearDown()
            await self.asyncSetUp()
            app = await self.prepare(publish_after=utcnow(), **options)
            self.assertFalse(await self.check(app), options)

    async def test_checker_publishes_after_the_preview_is_set(self):
        app = await self.prepare(status=Status.WAITING, publish_after=utcnow() - timedelta(minutes=1))
        checker = Checker(app)
        await self.check_now()
        await checker.tick()
        self.assertEqual(self.youtube.published, [])
        await self.tick()
        await self.check_now()
        await checker.tick()
        self.assertEqual(self.youtube.published, ["yt1"])


class AnalysisTest(Case):
    async def spec_of(self, app, answer=None, error=None):
        async def ask(**request):
            if error:
                raise error
            self.asked = request
            return answer, claude.Usage(1, 10, 5, 0.001)

        found = pipeline.Analysis([timeline.Moment(0, 600, "game", "откат мира", "high")], [], ["Откат мира стёр базу"], 600)
        async with self.sessions() as session:
            segment = await session.get(Segment, self.segment_id)
            vod = await session.get(Vod, "1")
        return await analyst.Analyst(app)._preview_spec(ask, segment, vod, self.streamer, found)

    async def test_description_is_asked_with_the_new_title_and_saved(self):
        app = await self.prepare(result=False)
        spec = await self.spec_of(app, {"caption": "пропали сундуки", "emotion": "upset", "scene": "Empty spot."})
        self.assertIn("Название ролика: Откат мира стёр базу\n", self.asked["user"])
        async with self.sessions() as session:
            segment = await session.get(Segment, self.segment_id)
            vod = await session.get(Vod, "1")
        await analyst.Analyst(app)._report(segment.id, vod, self.streamer, None, spec)
        self.assertEqual(thumbnail.load((await self.result()).thumb_spec), spec)
        self.assertTrue(app.thumb_wake.is_set())

    async def test_failure_leaves_the_video_without_a_preview(self):
        app = await self.prepare(result=False)
        self.assertIsNone(await self.spec_of(app, error=claude.ClaudeError("сбой")))


class StatusTest(Case):
    async def line(self, app):
        async with self.sessions() as session:
            streamer = await session.get(Streamer, self.streamer.id)
        return next(row for row in await _streamer_status(app, streamer, False) if row.startswith("Превью:"))

    async def test_status_says_why_there_are_no_previews(self):
        for options, words in (({}, "ставятся на YouTube"), ({"login": "nophotos"}, "нет фото в data/faces/nophotos"),
                               ({"consent": THUMBS_SINCE - 1}, "ждут согласия"), ({"ai_thumbnails": False}, "выключены")):
            await self.asyncTearDown()
            await self.asyncSetUp()
            app = await self.prepare(**options)
            self.assertIn(words, await self.line(app), options)


if __name__ == "__main__":
    unittest.main()
