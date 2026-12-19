import json
import unittest
from base64 import b64encode
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import httpx
from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import SendVideo
from pydantic import SecretStr
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.buffer import API_URL, UPLOAD_URL, WEEKDAYS, BufferError, BufferQueue, Target
from app.clips import Clip
from app.config import Settings
from app.context import App
from app.db import TikTokDraft, as_utc, init_db, make_engine, utcnow
from app.shorts import ShortsScout
from app.tiktok import TikTok, caption_prefix, caption_text

CAPTION_PREFIX = caption_prefix("5opka")
QUEUE_LIMIT = "Scheduled posts limit reached. You have 10 scheduled posts out of 10 allowed."


def queue_response(org, channel, service, service_id, slot, occupied=(), capacity=10):
    return {
        "account": {"organizations": [{"id": org, "limits": {"scheduledPosts": capacity}}]},
        "channel": {
            "id": channel, "organizationId": org, "service": service, "serviceId": service_id,
            "name": "@operator", "timezone": "UTC", "postingSchedule": [
                {"day": WEEKDAYS[slot.weekday()], "paused": False, "times": [slot.strftime("%H:%M")]},
            ],
        },
        "posts": {"edges": [{"node": {"dueAt": due.isoformat()}} for due in occupied]},
    }


class BufferQueueTest(unittest.TestCase):
    def test_schedule_uses_local_weekdays_and_skips_an_occupied_minute(self):
        now = datetime(2026, 12, 19, 20, 45, tzinfo=timezone.utc)
        busy = datetime(2026, 12, 19, 21, 0, 3, tzinfo=timezone.utc)
        queue = BufferQueue(
            Target("org", "channel", "account", "@operator"), ZoneInfo("Europe/Moscow"),
            {"sun": (time(0, 0), time(2, 0))}, (busy,), 10,
        )
        self.assertEqual(queue.next_slot(now), datetime(2026, 12, 19, 23, 0, tzinfo=timezone.utc))


class TikTokTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        settings = Settings(
            _env_file=None, telegram_bot_token="123456:fake", telegram_owner_id=123, twitch_channel="5opka",
            secret_key="unused", data_dir=Path(temp.name),
            buffer_api_key="buffer-test", buffer_organization_id="org", buffer_tiktok_channel_id="channel",
        )
        engine = make_engine(settings.db_path)
        self.addAsyncCleanup(engine.dispose)
        await init_db(engine)
        http = httpx.AsyncClient(transport=httpx.MockTransport(self.buffer_response))
        self.addAsyncCleanup(http.aclose)
        self.app = App(settings, async_sessionmaker(engine, expire_on_commit=False), SimpleNamespace(
            send_message=AsyncMock(return_value=SimpleNamespace(message_id=11)),
            send_video=AsyncMock(return_value=SimpleNamespace(message_id=10)),
            edit_message_reply_markup=AsyncMock(),
        ), http, None, None, ZoneInfo("UTC"))
        self.tiktok = self.app.tiktok = TikTok(self.app)
        self.uploads = 0
        self.creates = 0
        self.searches = 0
        self.processing_checks = 1
        self.upload_error = False
        self.create_error = False
        self.create_error_message = "Post rejected"
        self.create_timeout = False
        self.search_visible = True
        self.post_status = "scheduled"
        self.post_reads = 0
        self.post_updated_at = None
        self.service = "tiktok"
        self.service_id = "account"
        self.now_slot = utcnow().isoformat()
        self.queue_slot = (utcnow() + timedelta(minutes=12)).replace(second=0, microsecond=0)
        self.occupied = []
        self.capacity = 10

    def buffer_response(self, request: httpx.Request) -> httpx.Response:
        self.assertEqual(request.headers["Authorization"], "Bearer buffer-test")
        if str(request.url) == UPLOAD_URL:
            self.uploads += 1
            self.assertEqual(request.headers["Tus-Resumable"], "1.0.0")
            self.assertEqual(request.headers["Content-Type"], "application/offset+octet-stream")
            self.assertEqual(request.headers["Upload-Length"], str(len(request.content)))
            self.assertEqual(request.content, b"mp4 data")
            organization = b64encode(b"org").decode()
            self.assertIn(f"organizationId {organization}", request.headers["Upload-Metadata"])
            if self.upload_error:
                return httpx.Response(422)
            return httpx.Response(201, json={"id": "asset", "type": "video", "status": "processing"})

        self.assertEqual(str(request.url), API_URL)
        payload = json.loads(request.content)
        query, variables = payload["query"], payload["variables"]
        post = {
            "id": "post", "channelId": "channel", "schedulingType": "automatic", "status": self.post_status,
            "dueAt": self.now_slot, "updatedAt": self.post_updated_at,
            "externalLink": "https://www.tiktok.com/@operator/video/123",
            "error": {"message": "Test publication failure"} if self.post_status == "error" else None,
        }
        if "query TikTokQueue" in query:
            self.assertEqual(variables, {
                "channel": "channel", "limit": 10,
                "posts": {"organizationId": "org", "filter": {"channelIds": ["channel"],
                                                             "status": ["scheduled", "sending"]}},
            })
            data = queue_response("org", "channel", self.service, self.service_id,
                                  self.queue_slot, self.occupied, self.capacity)
        elif "query TikTokChannels" in query:
            self.assertEqual(variables, {"org": "org"})
            data = {"channels": [{"id": "channel", "service": self.service, "name": "@operator",
                                  "serviceId": self.service_id}]}
        elif "query TikTokAsset" in query:
            self.assertEqual(variables, {"input": {"organizationId": "org", "ids": ["asset"]}})
            state = "processing" if self.processing_checks else "ready"
            self.processing_checks = max(0, self.processing_checks - 1)
            data = {"assets": {"edges": [{"node": {"id": "asset", "type": "video", "status": state}}]}}
        elif "mutation TikTokCreatePost" in query:
            self.creates += 1
            self.assertEqual(self.processing_checks, 0)
            post_input = variables["input"]
            self.assertEqual(post_input["assets"], [{"video": {"id": "asset"}}])
            self.assertEqual(post_input["channelId"], "channel")
            self.assertEqual(post_input["schedulingType"], "automatic")
            self.assertEqual(post_input["mode"], "addToQueue")
            self.assertTrue(post_input["text"].startswith(CAPTION_PREFIX))
            if self.create_timeout:
                raise httpx.ReadTimeout("response lost", request=request)
            result = {"message": self.create_error_message} if self.create_error else {"post": post}
            data = {"createPost": result}
        elif "query TikTokFindPost" in query:
            self.searches += 1
            self.assertEqual(variables["input"]["filter"]["channelIds"], ["channel"])
            self.assertTrue(variables["input"]["filter"]["startDate"])
            if not self.search_visible:
                data = {"posts": {"edges": [], "pageInfo": {"hasNextPage": False}}}
            elif variables["after"] is None:
                other = {**post, "id": "another-post", "assets": [{"id": "another-asset"}]}
                data = {"posts": {
                    "edges": [{"node": other}], "pageInfo": {"hasNextPage": True, "endCursor": "next"},
                }}
            else:
                data = {"posts": {
                    "edges": [{"node": {**post, "assets": [{"id": "asset"}]}}],
                    "pageInfo": {"hasNextPage": False},
                }}
        else:
            self.assertIn("query TikTokPost", query)
            self.assertEqual(variables, {"input": {"id": "post"}})
            self.post_reads += 1
            data = {"post": post}
        return httpx.Response(200, json={"data": data})

    async def prepare(self):
        clip = Clip("clip", "Slug", "Заголовок", 500, 35, vod_id="vod", vod_offset=100)
        draft, created = await self.tiktok._add("5opka", clip)
        self.assertTrue(created)
        mp4 = self.tiktok.file(draft)
        mp4.parent.mkdir(exist_ok=True)
        mp4.write_bytes(b"mp4 data")
        await self.tick()
        draft = await self.tiktok.get(draft.id)
        self.assertEqual(draft.status, "review")
        return draft

    async def tick(self):
        async with self.app.sessions() as session, session.begin():
            await session.execute(update(TikTokDraft).values(next_at=utcnow() - timedelta(seconds=1)))
        self.assertTrue(await self.tiktok.tick())

    async def send(self):
        await self.tick()  # окно предпросмотра истекло
        await self.tick()  # upload
        self.assertEqual(self.uploads, 1)
        await self.tick()  # processing
        self.assertEqual(self.creates, 0)
        await self.tick()  # ready, createPost
        self.assertEqual(self.creates, 1)

    async def test_publish_automatically_and_notify_queue_then_publication(self):
        draft = await self.prepare()
        card = self.app.bot.send_video.call_args.kwargs
        buttons = [button.text for row in card["reply_markup"].inline_keyboard for button in row]
        self.assertNotIn("Поставить в очередь TikTok", buttons)
        self.assertIn("автоматически", card["caption"])
        self.assertIn("@operator", card["caption"])
        self.assertIn("https://clips.twitch.tv/Slug", card["caption"])
        self.assertTrue(card["caption"].startswith(CAPTION_PREFIX))
        self.assertEqual(self.uploads, 0)
        self.assertFalse(await self.tiktok.tick())
        await self.send()
        queued = await self.tiktok.get(draft.id)
        self.assertEqual((queued.status, queued.asset_id, queued.post_id), ("queued", "asset", "post"))
        await self.tick()
        self.assertIn("поставлен в очередь", self.app.bot.send_message.call_args.args[1])
        await self.tick()
        self.assertEqual((await self.tiktok.get(draft.id)).status, "queued")
        self.post_status = "sent"
        await self.tick()
        await self.tick()
        published = await self.tiktok.get(draft.id)
        self.assertEqual(published.status, "published")
        self.assertIn(published.external_link, self.app.bot.send_message.call_args.args[1])

    async def test_future_post_waits_for_the_slot_across_restart(self):
        due = utcnow() + timedelta(days=3)
        self.now_slot = due.isoformat()
        draft = await self.prepare()
        await self.send()
        await self.tick()  # уведомление о постановке в очередь
        await self.tick()  # первая сверка Buffer

        before_slot = due - timedelta(minutes=5)
        self.assertEqual(as_utc((await self.tiktok.get(draft.id)).next_at), before_slot)
        worker = TikTok(self.app)
        with patch("app.tiktok.utcnow", return_value=due - timedelta(hours=12)):
            self.assertFalse(await worker.tick())
        self.assertEqual(self.post_reads, 1)

        with patch("app.tiktok.utcnow", return_value=before_slot):
            self.assertTrue(await worker.tick())
        after_slot = due + timedelta(minutes=1)
        self.assertEqual(as_utc((await worker.get(draft.id)).next_at), after_slot)
        with patch("app.tiktok.utcnow", return_value=due):
            self.assertFalse(await worker.tick())
        self.assertEqual(self.post_reads, 2)

        self.post_status = "sent"
        with patch("app.tiktok.utcnow", return_value=after_slot):
            self.assertTrue(await worker.tick())
            self.assertTrue(await worker.tick())  # уведомление о публикации
            self.assertFalse(await worker.tick())
        self.assertEqual((await worker.get(draft.id)).status, "published")
        self.assertEqual(self.post_reads, 3)

    async def test_long_publication_delays_increase_the_poll_interval(self):
        due = utcnow() + timedelta(days=1)
        self.now_slot = due.isoformat()
        draft = await self.prepare()
        await self.send()
        await self.tick()

        for elapsed, wait in (
            (timedelta(minutes=1), timedelta(minutes=1)),
            (timedelta(minutes=5), timedelta(minutes=10)),
            (timedelta(hours=1), timedelta(hours=1)),
            (timedelta(days=1), timedelta(hours=6)),
        ):
            with self.subTest(elapsed=elapsed), patch("app.tiktok.utcnow", return_value=due + elapsed):
                await self.tick()
                saved = await self.tiktok.get(draft.id)
                self.assertEqual(as_utc(saved.next_at), due + elapsed + wait)
                self.assertEqual(saved.status, "queued")

    async def test_sending_post_is_checked_before_its_old_slot(self):
        self.now_slot = (utcnow() + timedelta(days=3)).isoformat()
        draft = await self.prepare()
        await self.send()
        await self.tick()
        self.post_status = "sending"  # «Опубликовать сейчас» в Buffer
        sending_at = utcnow()
        self.post_updated_at = sending_at.isoformat()
        with patch("app.tiktok.utcnow", return_value=sending_at):
            await self.tick()
        self.assertEqual(as_utc((await self.tiktok.get(draft.id)).next_at), sending_at + timedelta(minutes=1))

    async def test_restart_after_preview_only_creates_once(self):
        draft = await self.prepare()
        self.tiktok = TikTok(self.app)
        await self.send()
        self.tiktok = TikTok(self.app)
        self.assertFalse(await self.tiktok.edit(draft, layout="9x16"))
        await self.tick()
        await self.tick()
        self.assertEqual((self.uploads, self.creates), (1, 1))

    async def test_timeout_checks_buffer_on_restart_without_resubmitting_even_if_missing(self):
        draft = await self.prepare()
        self.create_timeout = True
        self.search_visible = False
        await self.send()
        self.tiktok = TikTok(self.app)
        await self.tick()  # empty result
        await self.tick()  # notify that the outcome is uncertain
        self.assertIn("пока не подтвердил", self.app.bot.send_message.call_args.args[1])
        await self.tick()  # still empty, still no createPost
        self.search_visible = True
        await self.tick()  # recover matching asset on the second page
        saved = await self.tiktok.get(draft.id)
        self.assertEqual((saved.status, saved.post_id), ("queued", "post"))
        self.assertEqual((self.uploads, self.creates, self.searches), (1, 1, 4))

    async def test_upload_error_does_not_create_post_and_notifies(self):
        draft = await self.prepare()
        self.upload_error = True
        await self.tick()  # переход к отправке
        await self.tick()  # загрузка
        await self.tick()  # уведомление
        failed = await self.tiktok.get(draft.id)
        self.assertEqual((failed.status, self.creates), ("failed", 0))
        self.assertIn("HTTP 422", self.app.bot.send_message.call_args.args[1])

    async def test_definitive_create_error_is_reported_without_reconciling(self):
        draft = await self.prepare()
        self.create_error = True
        await self.send()
        await self.tick()
        self.assertEqual((await self.tiktok.get(draft.id)).status, "failed")
        self.assertIn("Post rejected", self.app.bot.send_message.call_args.args[1])
        self.assertEqual(self.searches, 0)

    async def test_failure_after_scheduling(self):
        draft = await self.prepare()
        await self.send()
        await self.tick()
        self.post_status = "error"
        await self.tick()
        await self.tick()
        self.assertEqual((await self.tiktok.get(draft.id)).status, "failed")
        self.assertIn("Test publication failure", self.app.bot.send_message.call_args.args[1])

    async def test_verifies_service_before_render(self):
        self.service = "instagram"
        draft, _ = await self.tiktok._add("5opka", Clip("foreign", "Foreign", "Title", 200, 30))
        await self.tick()
        self.assertEqual((await self.tiktok.get(draft.id)).status, "failed")
        self.assertEqual(self.uploads, 0)
        self.app.bot.send_video.assert_not_called()

    async def test_rechecks_account_before_upload(self):
        draft = await self.prepare()
        self.service_id = "new-account"
        await self.tick()  # переход к отправке
        await self.tick()  # аккаунт в Buffer изменился
        self.assertEqual((await self.tiktok.get(draft.id)).status, "failed")
        self.assertEqual(self.uploads, 0)

    async def test_existing_scout_proposes_popular_non_overlapping_clips_without_youtube(self):
        def node(id_, views, offset, title="Clip"):
            return {"id": id_, "slug": id_, "title": title, "viewCount": views, "videoOffsetSeconds": offset,
                    "video": {"id": "vod"}, "game": {"name": "Just Chatting"}, "durationSeconds": 30}

        nodes = [node("best", 300, 10), node("overlaps", 250, 20),
                 node("movie", 220, 100, "смотрим фильм"), node("unpopular", 5, 200)]
        scout = ShortsScout(self.app)
        with patch("app.shorts.client_id", new=AsyncMock(return_value="twitch")), patch(
            "app.shorts.popular_clips", new=AsyncMock(return_value=nodes),
        ) as popular:
            await scout.scan_tiktok("5opka")
            popular.assert_awaited_once_with(self.app.http, "5opka", "twitch")
        self.assertEqual((await self.tiktok.get(1)).slug, "best")
        self.assertIsNone(await self.tiktok.get(2))

    async def test_full_queue_blocks_auto_selection_and_manual_upload(self):
        first = utcnow() + timedelta(minutes=8)
        self.occupied = [first + timedelta(hours=i) for i in range(10)]
        self.capacity = 100
        fetch = AsyncMock()
        next_check = await self.tiktok.discover("5opka", fetch)
        self.assertEqual(next_check, first + timedelta(minutes=1))
        fetch.assert_not_awaited()
        self.assertIsNone(await self.tiktok.get(1))

        draft = await self.prepare()
        await self.tick()
        await self.tick()
        waiting = await self.tiktok.get(draft.id)
        self.assertEqual(waiting.status, "confirmed")
        self.assertEqual(as_utc(waiting.next_at), next_check)
        self.assertEqual((self.uploads, self.creates), (0, 0))

    async def test_occupied_slot_skips_selection_until_next_available_slot(self):
        self.occupied = [self.queue_slot]
        fetch = AsyncMock()
        now = utcnow()
        next_check = await self.tiktok.discover("5opka", fetch)
        self.assertGreaterEqual(next_check, now + timedelta(hours=6))
        self.assertLess(next_check, now + timedelta(hours=6, seconds=2))
        fetch.assert_not_awaited()

    async def test_near_slot_prefers_fresh_eligible_clip_and_recovers_old_queue_rejection(self):
        now = utcnow()
        fresh = Clip("fresh", "Fresh", "Clip", 100, 25, now - timedelta(minutes=15))
        old = Clip("old", "Old", "Clip", 12000, 25, now - timedelta(days=2))
        unpopular = Clip("weak", "Weak", "Clip", 99, 25, now)
        draft, _ = await self.tiktok._add("5opka", fresh)
        await self.tiktok._change(
            draft, status="failed", asset_id="previous-upload", error=QUEUE_LIMIT,
        )
        fetch = AsyncMock(return_value=[old, fresh, unpopular])
        await self.tiktok.discover("5opka", fetch)
        await self.tiktok.discover("5opka", fetch)
        fetch.assert_awaited_once()
        recovered = await self.tiktok.get(draft.id)
        self.assertEqual(recovered.status, "preparing")
        self.assertEqual(as_utc(recovered.auto_slot_at), self.queue_slot)
        self.assertIsNone(recovered.asset_id)
        self.assertIsNone(await self.tiktok.get(draft.id + 1))

    async def test_auto_draft_does_not_upload_if_slot_was_taken_during_preview(self):
        draft, _ = await self.tiktok._add(
            "5opka", Clip("clip", "Slug", "Title", 200, 30), auto_slot_at=self.queue_slot,
        )
        mp4 = self.tiktok.file(draft)
        mp4.parent.mkdir(exist_ok=True)
        mp4.write_bytes(b"mp4 data")
        await self.tick()
        await self.tick()
        self.occupied = [self.queue_slot]
        await self.tick()
        self.assertEqual((await self.tiktok.get(draft.id)).status, "deferred")
        self.assertEqual((self.uploads, self.creates), (0, 0))

    async def test_queue_limit_create_race_waits_without_reconciling_or_repeating(self):
        draft = await self.prepare()
        self.create_error = True
        self.create_error_message = QUEUE_LIMIT
        await self.send()
        saved = await self.tiktok.get(draft.id)
        self.assertEqual(saved.status, "confirmed")
        self.assertIsNone(saved.create_started_at)
        self.assertIsNone(saved.post_id)
        self.assertFalse(await self.tiktok.tick())
        self.assertEqual((self.creates, self.searches), (1, 0))

    async def test_rechecks_smaller_plan_limit_before_create_post(self):
        self.capacity = 3
        self.processing_checks = 0
        draft = await self.prepare()
        await self.tick()
        await self.tick()
        self.assertEqual(self.uploads, 1)
        first = utcnow() + timedelta(hours=1)
        self.occupied = [first + timedelta(hours=i) for i in range(3)]
        await self.tick()
        self.assertEqual(self.creates, 0)
        saved = await self.tiktok.get(draft.id)
        self.assertEqual(saved.status, "confirmed")
        self.assertEqual(as_utc(saved.next_at), first + timedelta(minutes=1))

    async def test_manual_validates_broadcaster_and_deduplicates(self):
        node = {"id": "clip", "slug": "Slug", "title": "Title", "durationSeconds": 20,
                "broadcaster": {"login": "another"}}
        with patch("app.tiktok.client_id", new=AsyncMock(return_value="twitch")), patch(
            "app.tiktok.clip_details", new=AsyncMock(return_value=node),
        ):
            link = "https://www.twitch.tv/5opka/clip/Slug?share=1"
            with self.assertRaisesRegex(ValueError, "нужен клип 5opka, Заквиеля или T2x2"):
                await self.tiktok.manual(link)
            node["broadcaster"]["login"] = "5opka"
            draft, created = await self.tiktok.manual(link)
            self.assertTrue(created)
            existing, created = await self.tiktok.manual("https://clips.twitch.tv/Slug")
            self.assertFalse(created)
            self.assertEqual(existing.id, draft.id)

    async def test_caption_and_layout_edits_invalidate_old_card(self):
        draft = await self.prepare()
        self.assertTrue(await self.tiktok.edit(draft, layout="9x16", caption=caption_text("5opka", "Новая подпись")))
        portrait = await self.tiktok.get(draft.id)
        self.tiktok.file(portrait).write_bytes(b"mp4 data")
        await self.tick()
        self.assertFalse(await self.tiktok.edit(draft, caption="Устаревшая карточка"))
        self.assertEqual(portrait.caption, f"{CAPTION_PREFIX}\nНовая подпись")
        self.assertEqual(portrait.layout, "9x16")
        self.assertIn("Новая подпись", self.app.bot.send_video.call_args.kwargs["caption"])

    async def test_preview_delivery_error_does_not_block_publication(self):
        self.app.bot.send_video.side_effect = TelegramNetworkError(
            method=SendVideo(chat_id=123, video="unused"), message="Telegram unavailable",
        )
        draft, _ = await self.tiktok._add("5opka", Clip("offline", "Offline", "Title", 200, 30))
        mp4 = self.tiktok.file(draft)
        mp4.parent.mkdir(exist_ok=True)
        mp4.write_bytes(b"mp4 data")
        await self.tick()
        self.assertEqual((await self.tiktok.get(draft.id)).status, "confirmed")
        for _ in range(3):
            await self.tick()
        self.assertEqual(self.creates, 1)

    async def test_old_unconfirmed_draft_does_not_start_by_itself(self):
        async with self.app.sessions() as session, session.begin():
            session.add(TikTokDraft(
                clip_id="legacy", slug="Legacy", duration=30, caption=CAPTION_PREFIX,
                status="review", next_at=utcnow() - timedelta(days=1),
            ))
        self.assertFalse(await self.tiktok.tick())
        self.assertEqual(self.uploads, 0)

    async def test_scout_and_autopublication_use_three_separate_accounts(self):
        await self.check_routing()

    async def test_invalid_buffer_account_leaves_other_streamers_working(self):
        await self.check_routing(invalid_login="zakvielchannel")

    async def test_same_buffer_channel_cannot_be_assigned_to_two_streamers(self):
        self.app.settings = self.app.settings.model_copy(update={
            "buffer_zakviel_api_key": SecretStr("different-key"),
            "buffer_zakviel_organization_id": "different-org",
            "buffer_zakviel_tiktok_channel_id": "channel",
        })
        tiktok = TikTok(self.app)
        with self.assertRaisesRegex(BufferError, "назначен другому стримеру"):
            await tiktok.discover("zakvielchannel", AsyncMock())
        self.assertEqual(self.uploads, 0)

    async def check_routing(self, invalid_login=None):
        sources = {"5opka": "5opka", "zakvielchannel": "zakviel", "t2x2": "t2x2"}
        settings = {}
        for account in sources.values():
            settings.update({
                f"buffer_{account}_api_key": SecretStr(account),
                f"buffer_{account}_organization_id": f"org-{account}",
                f"buffer_{account}_tiktok_channel_id": f"channel-{account}",
            })
        self.app.settings = self.app.settings.model_copy(update={
            **settings, "tiktok_edit_window_sec": 0, "telegram_owner_id": None,
        })
        seen = {"upload": [], "create": [], "post": []}

        def fake_buffer(request):
            account = request.headers["Authorization"].removeprefix("Bearer ")
            login = next(login for login, value in sources.items() if account == value)
            org, channel, asset, post_id = (f"{prefix}-{account}" for prefix in ("org", "channel", "asset", "post"))
            if str(request.url) == UPLOAD_URL:
                self.assertIn(f"organizationId {b64encode(org.encode()).decode()}", request.headers["Upload-Metadata"])
                seen["upload"].append(account)
                return httpx.Response(201, json={"id": asset, "type": "video", "status": "ready"})
            payload = json.loads(request.content)
            query, variables = payload["query"], payload["variables"]
            post = {"id": post_id, "channelId": channel, "schedulingType": "automatic", "status": "sent"}
            service = "instagram" if login == invalid_login else "tiktok"
            if "TikTokQueue" in query:
                self.assertEqual(variables["channel"], channel)
                self.assertEqual(variables["posts"]["organizationId"], org)
                data = queue_response(org, channel, service, account, self.queue_slot)
            elif "TikTokChannels" in query:
                self.assertEqual(variables, {"org": org})
                data = {"channels": [{"id": channel, "service": service, "serviceId": account, "name": f"@{account}"}]}
            elif "TikTokAsset" in query:
                self.assertEqual(variables, {"input": {"organizationId": org, "ids": [asset]}})
                data = {"assets": {"edges": [{"node": {"id": asset, "type": "video", "status": "ready"}}]}}
            elif "TikTokCreatePost" in query:
                self.assertEqual(variables["input"]["channelId"], channel)
                self.assertEqual(variables["input"]["assets"], [{"video": {"id": asset}}])
                self.assertTrue(variables["input"]["text"].startswith(caption_prefix(login)))
                seen["create"].append(account)
                data = {"createPost": {"post": post}}
            else:
                self.assertIn("query TikTokPost", query)
                self.assertEqual(variables, {"input": {"id": post_id}})
                seen["post"].append(account)
                data = {"post": post}
            return httpx.Response(200, json={"data": data})

        self.app.http = httpx.AsyncClient(transport=httpx.MockTransport(fake_buffer))
        self.addAsyncCleanup(self.app.http.aclose)
        self.tiktok = self.app.tiktok = TikTok(self.app)

        async def popular(http, login, client):
            return [{"id": login, "slug": login, "title": "Title", "viewCount": 200,
                     "durationSeconds": 30, "video": {"id": "vod"}, "videoOffsetSeconds": 10}]

        with patch("app.shorts.client_id", new=AsyncMock(return_value="twitch")), patch(
            "app.shorts.popular_clips", side_effect=popular,
        ):
            scout = ShortsScout(self.app)
            for login in sources:
                if login == invalid_login:
                    with self.assertRaises(BufferError):
                        await scout.scan_tiktok(login)
                else:
                    await scout.scan_tiktok(login)
        async with self.app.sessions() as session:
            drafts = (await session.scalars(select(TikTokDraft))).all()
        expected = [account for login, account in sources.items() if login != invalid_login]
        self.assertCountEqual([sources[draft.login] for draft in drafts], expected)
        for draft in drafts:
            path = self.tiktok.file(draft)
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(b"mp4 data")
        for _ in range(24):
            if not await self.tiktok.tick():
                break
        for event in seen.values():
            self.assertCountEqual(event, expected)
        for draft in drafts:
            saved = await self.tiktok.get(draft.id)
            self.assertEqual(saved.status, "published")
            self.assertEqual(saved.post_id, f"post-{sources[saved.login]}")
        self.app.bot.send_video.assert_not_called()
        self.app.bot.send_message.assert_not_called()
