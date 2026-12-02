"""Названия и главы нейросети на роликах: настоящая база; YouTube и Telegram — поддельные."""
import json
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

try:
    import aiosqlite  # noqa: F401
    import greenlet  # noqa: F401
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app import analyst, retitle
    from app.ai import chapters, pipeline
    from app.checker import Checker
    from app.config import Settings
    from app.consent import AI_SINCE, CHANGES, CONSENT_VERSION, THUMBS_SINCE
    from app.context import App
    from app.db import AiResult, AiTask, Segment, Status, Streamer, Vod, as_utc, init_db, make_engine, utcnow
    from app.segments import DESCRIPTION_MAX_BYTES
    from app.ui import render_consent
    from app.youtube import AuthError, YouTubeError
except ImportError:  # без зависимостей из requirements.txt: эти тесты идут в тестовом образе
    raise unittest.SkipTest("нужны зависимости бота")

ROWS = [[0, "Приветствие"], [600, "Осада замка"], [1200, "Новый ПК"]]
OWN = "Стрим\n\nФрагмент стрима Somebody: Dota 2, 0:00–1:00:00.\n\nОпубликовано с разрешения автора."


class DescribeTest(unittest.TestCase):
    def test_chapters_go_after_the_description(self):
        text = retitle.describe(OWN, ROWS, 3600)
        self.assertEqual(text, retitle.defuse(OWN) + "\n\nГлавы:\n00:00 Приветствие\n10:00 Осада замка\n20:00 Новый ПК")

    def test_nothing_above_the_chapters_looks_like_a_timestamp(self):
        own = ("СТАРТ в 17:00!\n\nФрагменты стрима Somebody: Dota 2, 42:43–1:21:29, 2:05:10–2:40:00.\n"
               "Twitch: https://www.twitch.tv/somebody")
        text = retitle.describe(own, ROWS, 3600)
        self.assertIn("СТАРТ в 17.00!", text)
        self.assertIn("Dota 2, 42 мин–1 ч 21 мин, 2 ч 5 мин–2 ч 40 мин.", text)
        self.assertRegex(text, r"^[^:]*(?::(?!\d)[^:]*)*?00:00 Приветствие")  # первая отметка в описании — 00:00
        self.assertEqual(retitle.describe(text, ROWS, 3600), text)

    def test_earlier_block_is_replaced_and_other_text_stays(self):
        once = retitle.describe(OWN, ROWS, 3600) + "\n\nДописано владельцем"
        twice = retitle.describe(once, [[0, "а"], [600, "б"], [1200, "в"]], 3600)
        self.assertEqual(twice.count("Главы:"), 1)
        self.assertNotIn("Осада замка", twice)
        self.assertIn("Дописано владельцем", twice)
        self.assertTrue(twice.endswith("00:00 а\n10:00 б\n20:00 в"))

    def test_empty_description_and_long_video(self):
        self.assertTrue(retitle.describe("", ROWS, 3600).startswith("Главы:\n00:00 "))
        rows = [[i * 3700, "Название главы"] for i in range(3)]
        self.assertIn("\n2:03:20 Название главы", retitle.describe(OWN, rows, 3 * 3700))
        again = retitle.describe(retitle.describe(OWN, rows, 3 * 3700), rows, 3 * 3700)
        self.assertEqual(again.count("Главы:"), 1)

    def test_whole_description_fits_into_the_youtube_limit(self):
        long_text = "ы" * 1500  # 3000 байт
        rows = [[i * 100, "Длинное название главы про баланс игры"] for i in range(50)]
        text = retitle.describe(long_text, rows, 5000)
        self.assertLessEqual(len(text.encode()), DESCRIPTION_MAX_BYTES)
        self.assertTrue(text.startswith(long_text))
        self.assertGreaterEqual(text.count("\n"), 5)

    def test_no_room_or_too_few_chapters_leaves_the_description(self):
        self.assertEqual(retitle.describe(OWN, ROWS[:2], 3600), OWN)
        full = "а" * 2480
        self.assertEqual(retitle.describe(full, ROWS, 3600), full)


class FakeYouTube:
    def __init__(self):
        self.snippets: dict[str, dict] = {}
        self.updates: list[tuple[str, str, str]] = []
        self.published: list[str] = []
        self.error = None

    async def snippet(self, token, video_id):
        if self.error:
            raise self.error
        return self.snippets.get(video_id)

    async def set_snippet(self, token, video_id, current, title, description):
        self.updates.append((video_id, title, description))
        self.snippets[video_id] = {**current, "title": title, "description": description}

    async def videos(self, token, ids):
        return {i: {"status": {"uploadStatus": "processed", "privacyStatus": "private"},
                    "contentDetails": {"duration": "PT1H"}} for i in ids}

    async def set_privacy(self, token, video_id, privacy, current):
        self.published.append(video_id)
        return {"privacyStatus": privacy}


class RecordingApp(App):
    async def notify(self, text, *, markup=None, reply_to=None, silent=False):
        self.sent.append(SimpleNamespace(text=text, reply_to=reply_to, silent=silent))

    async def refresh_segment(self, segment_id):
        self.refreshed.append(segment_id)


class Case(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.engine = make_engine(Path(self.tmp.name) / "app.db")
        await init_db(self.engine)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        self.youtube = FakeYouTube()
        self.youtube.snippets["yt1"] = {"title": "Dota 2 | Стрим | Часть 1 | Стример", "description": OWN, "categoryId": "20"}

    async def asyncTearDown(self):
        await self.engine.dispose()
        self.tmp.cleanup()

    async def prepare(self, consent=CONSENT_VERSION, status=Status.PROCESSING, youtube_id="yt1", result=True,
                      from_model=True, rows=ROWS, task=None, paused=False, kind=None, publish_after=None, **settings):
        values = dict(_env_file=None, telegram_bot_token="t", twitch_channel="somebody", secret_key="k")
        values.update(settings)
        app = RecordingApp(settings=Settings(**values), sessions=self.sessions, bot=None, http=None,
                           youtube=self.youtube, vault=SimpleNamespace(decrypt=lambda value: "token"), tz=ZoneInfo("UTC"))
        app.sent, app.refreshed = [], []
        self.app = app
        async with self.sessions() as session, session.begin():
            streamer = Streamer(login="somebody", youtube_token="enc", consent_version=consent, paused=paused)
            session.add(streamer)
            await session.flush()
            session.add(Vod(id="1", streamer_id=streamer.id, title="Стрим", duration=3600))
            await session.flush()
            segment = Segment(vod_id="1", idx=1, start=0, end=3600, category="Dota 2", title="Dota 2 | Стрим | Часть 1 | Стример",
                              youtube_id=youtube_id, status=status, kind=kind, tg_message_id=7, expected_duration=3600,
                              publish_after=publish_after)
            session.add(segment)
            await session.flush()
            if result:
                session.add(AiResult(segment_id=segment.id, title="Замок пал! | Dota 2 #1 | Стример", from_model=from_model,
                                     chapters=json.dumps(rows, ensure_ascii=False) if rows else None))
            if task:
                session.add(AiTask(vod_id="1", status=task))
        self.streamer, self.segment_id = streamer, segment.id
        return app

    async def row(self, model=Segment):
        async with self.sessions() as session:
            return await session.get(model, self.segment_id)


class ApplierTest(Case):
    async def test_title_and_chapters_are_put_on_the_uploaded_video_once(self):
        app = await self.prepare()
        worker = retitle.Applier(app)
        await worker.tick()
        [(video, title, description)] = self.youtube.updates
        self.assertEqual((video, title), ("yt1", "Замок пал! | Dota 2 #1 | Стример"))
        self.assertTrue(description.startswith(retitle.defuse(OWN)) and description.endswith("20:00 Новый ПК"), description)
        self.assertEqual(self.youtube.snippets["yt1"]["categoryId"], "20")
        self.assertEqual((await self.row()).title, title)
        self.assertIsNotNone((await self.row(AiResult)).applied_at)
        [message] = app.sent
        self.assertEqual((message.reply_to, message.silent, app.refreshed), (7, True, [self.segment_id]))
        self.assertIn("Было: Dota 2 | Стрим | Часть 1 | Стример", message.text)
        self.assertIn("studio.youtube.com/video/yt1", message.text)
        await worker.tick()
        self.assertEqual(len(self.youtube.updates), 1)

    async def test_published_video_gets_it_too(self):
        await self.prepare(status=Status.PUBLISHED)
        await retitle.Applier(self.app).tick()
        self.assertEqual(len(self.youtube.updates), 1)

    async def test_waits_for_the_upload(self):
        for status, youtube_id in ((Status.QUEUED, None), (Status.UPLOADING, None), (Status.FORGOTTEN, "yt1")):
            await self.asyncTearDown()
            await self.asyncSetUp()
            app = await self.prepare(status=status, youtube_id=youtube_id)
            await retitle.Applier(app).tick()
            self.assertFalse(await retitle.apply(app, self.segment_id), status)
            self.assertEqual((self.youtube.updates, (await self.row(AiResult)).applied_at), ([], None), status)

    async def test_nothing_changes_without_consent_setting_or_while_paused(self):
        for options in ({"consent": AI_SINCE - 1}, {"ai_apply": False}, {"ai_enabled": False}, {"paused": True}):
            await self.asyncTearDown()
            await self.asyncSetUp()
            app = await self.prepare(**options)
            await retitle.Applier(app).tick()
            self.assertEqual((self.youtube.updates, app.sent), ([], []), options)
            self.assertIsNone((await self.row(AiResult)).applied_at, options)

    async def test_fallback_title_is_not_put_but_chapters_are(self):
        self.youtube.snippets["yt1"]["title"] = "Переименовано владельцем"
        await self.prepare(from_model=False)
        await retitle.Applier(self.app).tick()
        [(_, title, description)] = self.youtube.updates
        self.assertEqual(title, "Переименовано владельцем")
        self.assertIn("Главы:", description)
        self.assertNotIn("Было:", self.app.sent[0].text)
        # прочитанное с YouTube в базу не переносится
        self.assertEqual((await self.row()).title, "Dota 2 | Стрим | Часть 1 | Стример")

    async def test_title_without_chapters(self):
        await self.prepare(rows=None)
        await retitle.Applier(self.app).tick()
        [(_, title, description)] = self.youtube.updates
        self.assertEqual((title, description), ("Замок пал! | Dota 2 #1 | Стример", OWN))
        self.assertNotIn("Главы добавлены", self.app.sent[0].text)

    async def test_nothing_to_change_costs_no_update(self):
        self.youtube.snippets["yt1"]["title"] = "Замок пал! | Dota 2 #1 | Стример"
        await self.prepare(rows=None)
        await retitle.Applier(self.app).tick()
        self.assertEqual((self.youtube.updates, self.app.sent), ([], []))
        self.assertIsNotNone((await self.row(AiResult)).applied_at)

    async def test_deleted_video_is_left_alone(self):
        self.youtube.snippets.clear()
        await self.prepare()
        await retitle.Applier(self.app).tick()
        self.assertEqual((self.youtube.updates, self.app.sent), ([], []))
        self.assertIsNotNone((await self.row(AiResult)).applied_at)

    async def test_failures_are_retried_later_and_then_reported_once(self):
        app = await self.prepare()
        self.youtube.error = YouTubeError("HTTP 403: quota", "quotaExceeded", 403)
        worker = retitle.Applier(app)
        for number in range(1, retitle.ATTEMPTS + 1):
            await worker.tick()
            result = await self.row(AiResult)
            self.assertEqual(result.attempts, number)
            self.assertGreater(as_utc(result.retry_at), utcnow() + timedelta(minutes=25))
            await worker.tick()  # раньше срока не повторяется
            self.assertEqual((await self.row(AiResult)).attempts, number)
            async with self.sessions() as session, session.begin():
                (await session.get(AiResult, self.segment_id)).retry_at = None
        await worker.tick()
        [alert] = app.sent
        self.assertIn("Не получилось поставить название", alert.text)
        self.assertIn("Замок пал!", alert.text)
        self.assertEqual((await self.row(AiResult)).attempts, retitle.ATTEMPTS)

    async def test_lost_access_does_not_spend_attempts(self):
        await self.prepare()
        self.youtube.error = AuthError("доступ отозван")
        await retitle.Applier(self.app).tick()
        result = await self.row(AiResult)
        self.assertEqual((result.attempts, self.app.sent), (None, []))
        self.assertGreater(as_utc(result.retry_at), utcnow() + timedelta(minutes=25))


class BeforePublishTest(Case):
    async def waiting(self, **options):
        app = await self.prepare(status=Status.WAITING, **options)
        return app, await retitle.before_publish(app, await self.row(), self.streamer)

    async def test_ready_proposal_is_applied_before_publication(self):
        _, wait = await self.waiting()
        self.assertEqual((wait, len(self.youtube.updates)), (False, 1))

    async def test_publication_waits_while_the_recording_is_analysed_but_not_forever(self):
        for after, expected in ((utcnow(), True), (utcnow() - retitle.HOLD - timedelta(minutes=1), False)):
            await self.asyncTearDown()
            await self.asyncSetUp()
            _, wait = await self.waiting(result=False, task="pending", publish_after=after)
            self.assertEqual(wait, expected, after)

    async def test_no_waiting_when_there_is_nothing_to_wait_for(self):
        for options in ({"result": False}, {"result": False, "task": "failed"}, {"result": False, "task": "done"},
                        {"kind": "short", "result": False, "task": "pending"},
                        {"consent": AI_SINCE - 1, "result": False, "task": "pending"},
                        {"ai_apply": False, "result": False, "task": "pending"}):
            await self.asyncTearDown()
            await self.asyncSetUp()
            _, wait = await self.waiting(**options)
            self.assertFalse(wait, options)

    async def test_failed_update_holds_publication_for_a_while(self):
        self.youtube.error = YouTubeError("HTTP 500", None, 500)
        _, wait = await self.waiting(publish_after=utcnow())
        self.assertTrue(wait)
        await self.asyncTearDown()
        await self.asyncSetUp()
        self.youtube.error = YouTubeError("HTTP 500", None, 500)
        _, wait = await self.waiting(publish_after=utcnow() - retitle.HOLD * 2)
        self.assertFalse(wait)

    async def test_checker_holds_then_publishes_with_the_new_title(self):
        app = await self.prepare(status=Status.WAITING, result=False, task="pending", publish_after=utcnow())
        checker = Checker(app)
        item = (await self.youtube.videos("token", ["yt1"]))["yt1"]
        await checker.check(await self.row(), item, self.streamer)
        row = await self.row()
        self.assertEqual((row.status, self.youtube.published), (Status.WAITING, []))
        self.assertGreater(as_utc(row.check_at), utcnow() + timedelta(minutes=4))
        async with self.sessions() as session, session.begin():
            session.add(AiResult(segment_id=self.segment_id, title="Замок пал!", from_model=True))
        await checker.check(await self.row(), item, self.streamer)
        self.assertEqual((self.youtube.published, [u[1] for u in self.youtube.updates]), (["yt1"], ["Замок пал!"]))
        self.assertIn("Опубликовано: «Замок пал!»", app.sent[-1].text)


class UpgradeTest(Case):
    """На сервере уже есть таблица предложений времён «наблюдения»: главы строками и колонка videos."""

    async def old_database(self):
        async with self.engine.begin() as conn:
            await conn.exec_driver_sql("DROP TABLE ai_results")
            await conn.exec_driver_sql(
                "CREATE TABLE ai_results (segment_id INTEGER NOT NULL PRIMARY KEY, title VARCHAR(256), chapters TEXT, "
                "videos TEXT, created_at DATETIME NOT NULL)"
            )
        await init_db(self.engine)
        app = await self.prepare(result=False, status=Status.WAITING, publish_after=utcnow())
        async with self.engine.begin() as conn:
            await conn.exec_driver_sql(
                "INSERT INTO ai_results (segment_id, title, chapters, videos, created_at) VALUES "
                f"({self.segment_id}, 'Старое предложение', '00:00 Приветствие', NULL, '2026-11-28 10:00:00')"
            )
        return app

    async def test_old_proposals_are_never_applied_and_do_not_delay_publication(self):
        app = await self.old_database()
        await retitle.Applier(app).tick()
        self.assertTrue(await retitle.apply(app, self.segment_id))
        self.assertFalse(await retitle.before_publish(app, await self.row(), self.streamer))
        self.assertEqual((self.youtube.updates, app.sent), ([], []))

    async def test_new_proposals_are_saved_next_to_the_old_column(self):
        await self.old_database()
        async with self.sessions() as session, session.begin():
            await session.delete(await session.get(AiResult, self.segment_id))
        async with self.sessions() as session, session.begin():
            session.add(AiResult(segment_id=self.segment_id, title="Новое", from_model=True))
        await retitle.Applier(self.app).tick()
        self.assertEqual([update[1] for update in self.youtube.updates], ["Новое"])

    async def test_broken_proposal_does_not_stop_the_others(self):
        app = await self.prepare()
        async with self.sessions() as session, session.begin():
            (await session.get(AiResult, self.segment_id)).chapters = "не JSON"
            session.add(Segment(vod_id="1", idx=2, start=0, end=3600, category="Dota 2", title="Второй",
                                youtube_id="yt2", status=Status.PROCESSING))
            await session.flush()
            second = (await session.scalar(select(Segment).where(Segment.idx == 2))).id
            session.add(AiResult(segment_id=second, title="Название второго", from_model=True))
        self.youtube.snippets["yt2"] = {"title": "Второй", "description": "", "categoryId": "20"}
        await retitle.Applier(app).tick()
        self.assertEqual([update[:2] for update in self.youtube.updates], [("yt2", "Название второго")])
        result = await self.row(AiResult)
        self.assertEqual(result.attempts, 1)
        self.assertGreater(as_utc(result.retry_at), utcnow() + timedelta(minutes=25))


class ReportModeTest(Case):
    def analysis(self):
        found = [chapters.VideoChapter(at, at, title) for at, title in ROWS]
        return pipeline.Analysis([], found, ["замок пал за минуту!"], 3600)

    async def report(self, **options):
        app = await self.prepare(result=False, **options)
        async with self.sessions() as session:
            vod = await session.get(Vod, "1")
        await analyst.Analyst(app)._report(self.segment_id, vod, self.streamer, self.analysis())
        return app

    async def test_with_automatic_titles_the_proposal_is_not_sent_separately(self):
        app = await self.report()
        self.assertEqual((app.sent, app.apply_wake.is_set()), ([], True))
        result = await self.row(AiResult)
        self.assertEqual((result.title, result.from_model), ("Замок пал за минуту! | Dota 2 | somebody", True))
        self.assertEqual(json.loads(result.chapters), ROWS)

    async def test_without_consent_it_is_sent_with_a_hint(self):
        app = await self.report(consent=AI_SINCE - 1)
        [message] = app.sent
        self.assertIn("ролик не меняется", message.text)
        self.assertIn("примите обновлённую политику: /youtube", message.text)

    async def test_with_apply_switched_off_it_is_only_sent(self):
        app = await self.report(ai_apply=False)
        [message] = app.sent
        self.assertIn("ролик не меняется", message.text)
        self.assertNotIn("политику", message.text)


class ConsentTest(unittest.TestCase):
    def test_screen_and_update_message_mention_neural_networks(self):
        settings = Settings(_env_file=None, telegram_bot_token="t", twitch_channel="s", secret_key="k")
        text = render_consent(settings, "Стример")
        for words in ("менять названия", "главы в описание", "OpenRouter", "Anthropic"):
            self.assertIn(words, text)
        off = settings.model_copy(update={"ai_apply": False})
        self.assertNotIn("Anthropic", render_consent(off, "Стример"))
        self.assertEqual((CONSENT_VERSION, AI_SINCE, THUMBS_SINCE), (6, 5, 6))
        self.assertIn("названия и главы", CHANGES[AI_SINCE])
        self.assertIn("фото стримера", CHANGES[THUMBS_SINCE])
        for words in ("превью", "фото стримера", "нейросетям не передаётся"):
            self.assertIn(words, text)
        without = settings.model_copy(update={"ai_thumbnails": False})
        self.assertNotIn("превью", render_consent(without, "Стример"))


if __name__ == "__main__":
    unittest.main()
