"""HTTP-клиент Buffer для загрузки видео и автоматической публикации."""

from __future__ import annotations

import asyncio
from base64 import b64encode
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx


API_URL = "https://api.buffer.com"
UPLOAD_URL = "https://uploads.buffer.com/uploads"
UPLOAD_LIMIT = 100 * 1024**2  # один запрос tus
POST_FIELDS = "id channelId status schedulingType dueAt externalLink error { message }"
TARGET_FIELDS = "id service serviceId name displayName isDisconnected isLocked isQueuePaused"
MAX_QUEUED_POSTS = 10
WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


class BufferError(RuntimeError):
    def __init__(self, message: str, code: str | int | None = None):
        super().__init__(message)
        self.code = code


class PostRejected(BufferError):
    """Buffer явно отклонил createPost и не создал пост."""


def is_queue_limit(message: str | None) -> bool:
    return "scheduled posts limit reached" in (message or "").lower()


@dataclass(frozen=True)
class Target:
    organization_id: str
    channel_id: str
    service_id: str
    name: str


@dataclass(frozen=True)
class BufferQueue:
    target: Target
    timezone: ZoneInfo
    schedule: dict[str, tuple[time, ...]]
    occupied: tuple[datetime | None, ...]
    capacity: int

    @property
    def full(self) -> bool:
        return len(self.occupied) >= self.capacity

    def next_slot(self, now: datetime) -> datetime | None:
        """Ближайшее свободное время из недельного расписания канала, в UTC."""
        if not any(self.schedule.values()):
            return None
        occupied = {value.replace(second=0, microsecond=0) for value in self.occupied if value is not None}
        today = now.astimezone(self.timezone).date()
        # Даже при одном слоте в неделю n занятых дат не блокируют n+1 недель.
        for offset in range(7 * (len(occupied) + 1) + 1):
            day = today + timedelta(days=offset)
            for clock in self.schedule.get(WEEKDAYS[day.weekday()], ()):
                wall_time = datetime.combine(day, clock)
                slot = wall_time.replace(tzinfo=self.timezone).astimezone(timezone.utc)
                if slot > now and slot not in occupied and slot.astimezone(self.timezone).replace(tzinfo=None) == wall_time:
                    return slot
        return None

    def capacity_check_at(self, now: datetime) -> datetime:
        checks = [now + timedelta(hours=6)]
        for due in self.occupied:
            checks.append(due + timedelta(minutes=1) if due and due > now else now + timedelta(minutes=30))
        return min(checks)


class BufferClient:
    def __init__(self, http: httpx.AsyncClient, api_key: str):
        self.http = http
        self.headers = {"Authorization": f"Bearer {api_key}"}

    async def _request(self, url: str, **kwargs) -> dict:
        try:
            response = await self.http.post(
                url, **kwargs, timeout=60, follow_redirects=False,
            )
        except httpx.HTTPError as exc:
            raise BufferError(f"Buffer недоступен ({type(exc).__name__})") from exc
        if not response.is_success:
            raise BufferError(f"Buffer ответил HTTP {response.status_code}", code=response.status_code)
        try:
            result = response.json()
        except ValueError as exc:
            raise BufferError("Buffer вернул некорректный JSON") from exc
        if not isinstance(result, dict):
            raise BufferError("Buffer вернул неожиданный ответ")
        return result

    async def _graphql(self, query: str, variables: dict) -> dict:
        payload = await self._request(API_URL, headers=self.headers, json={"query": query, "variables": variables})
        if errors := payload.get("errors"):
            error = errors[0]
            message = error.get("message") or "ошибка GraphQL"
            raise BufferError(f"Buffer: {message}", code=(error.get("extensions") or {}).get("code"))
        data = payload.get("data")
        if not isinstance(data, dict):
            raise BufferError("Buffer вернул пустой ответ GraphQL")
        return data

    async def target(self, organization_id: str, channel_id: str) -> Target:
        data = await self._graphql(
            f"""query TikTokChannels($org: OrganizationId!) {{
                channels(input: {{organizationId: $org}}) {{ {TARGET_FIELDS} }}
            }}""",
            {"org": organization_id},
        )
        channel = next((row for row in data.get("channels", []) if row["id"] == channel_id), None)
        return self._target(channel, organization_id, channel_id)

    @staticmethod
    def _target(channel: dict | None, organization_id: str, channel_id: str) -> Target:
        if not channel or channel.get("service", "").lower() != "tiktok":
            raise BufferError("канал TikTok не найден в выбранной организации Buffer")
        if channel.get("isDisconnected") or channel.get("isLocked") or channel.get("isQueuePaused"):
            raise BufferError("канал TikTok в Buffer отключён, заблокирован или его очередь на паузе")
        name = channel.get("name") or channel.get("displayName")
        if not name or not channel.get("serviceId"):
            raise BufferError("Buffer не вернул имя или ID аккаунта TikTok")
        return Target(organization_id, channel_id, channel["serviceId"], name)

    async def queue(self, organization_id: str, channel_id: str) -> BufferQueue:
        data = await self._graphql(
            f"""query TikTokQueue($channel: ChannelId!, $posts: PostsInput!, $limit: Int!) {{
                account {{ organizations {{ id limits {{ scheduledPosts }} }} }}
                channel(input: {{id: $channel}}) {{
                    {TARGET_FIELDS} organizationId timezone postingSchedule {{ day paused times }}
                }}
                posts(first: $limit, input: $posts) {{ edges {{ node {{ dueAt }} }} }}
            }}""",
            {
                "channel": channel_id, "limit": MAX_QUEUED_POSTS,
                "posts": {"organizationId": organization_id,
                          "filter": {"channelIds": [channel_id], "status": ["scheduled", "sending"]}},
            },
        )
        channel = data["channel"]
        if not channel or (channel["id"], channel["organizationId"]) != (channel_id, organization_id):
            raise BufferError("Buffer вернул очередь другого канала или организации")
        target = self._target(channel, organization_id, channel_id)
        org = next((org for org in data["account"]["organizations"] if org["id"] == organization_id), None)
        if org is None:
            raise BufferError("Buffer не вернул лимит для выбранной организации")
        schedule = {
            entry["day"]: tuple(sorted(time.fromisoformat(value) for value in entry["times"]))
            for entry in channel["postingSchedule"] if not entry["paused"]
        }
        due_dates = tuple(
            datetime.fromisoformat(node["dueAt"]).astimezone(timezone.utc) if node.get("dueAt") else None
            for node in (edge["node"] for edge in data["posts"]["edges"])
        )
        return BufferQueue(target, ZoneInfo(channel["timezone"]), schedule, due_dates,
                           min(MAX_QUEUED_POSTS, org["limits"]["scheduledPosts"]))

    async def upload(self, path: Path, organization_id: str) -> dict:
        size = path.stat().st_size
        if not 0 < size <= UPLOAD_LIMIT:
            raise BufferError("MP4 пустой или больше 100 МиБ")
        metadata = {"filename": path.name, "organizationId": organization_id}
        headers = {
            **self.headers,
            "Tus-Resumable": "1.0.0",
            "Content-Type": "application/offset+octet-stream",
            "Content-Length": str(size),
            "Upload-Length": str(size),
            "Upload-Metadata": ",".join(
                f"{key} {b64encode(value.encode()).decode('ascii')}" for key, value in metadata.items()
            ),
        }

        async def chunks():
            with path.open("rb") as file:
                while chunk := await asyncio.to_thread(file.read, 1024**2):
                    yield chunk

        asset = await self._request(UPLOAD_URL, headers=headers, content=chunks())
        if not asset.get("id"):
            raise BufferError("Buffer не вернул ID загруженного видео")
        return asset

    async def asset(self, organization_id: str, asset_id: str) -> dict:
        data = await self._graphql(
            """query TikTokAsset($input: AssetsInput!) {
                assets(input: $input) { edges { node { id status type } } }
            }""",
            {"input": {"organizationId": organization_id, "ids": [asset_id]}},
        )
        edges = data["assets"]["edges"]
        if not edges:
            raise BufferError("видео не найдено в Buffer")
        return edges[0]["node"]

    async def create_post(self, channel_id: str, caption: str, asset_id: str) -> dict:
        try:
            result = await self._graphql(
                f"""mutation TikTokCreatePost($input: CreatePostInput!) {{
                    createPost(input: $input) {{
                        ... on PostActionSuccess {{ post {{ {POST_FIELDS} }} }}
                        ... on MutationError {{ message }}
                    }}
                }}""",
                {"input": {
                    "channelId": channel_id, "text": caption, "schedulingType": "automatic", "mode": "addToQueue",
                    "needsApproval": False, "assets": [{"video": {"id": asset_id}}],
                }},
            )
        except BufferError as exc:
            if exc.code in (
                401, 403, 429, "UNAUTHORIZED", "FORBIDDEN", "INSUFFICIENT_SCOPE",
                "GRAPHQL_VALIDATION_FAILED", "RATE_LIMIT_EXCEEDED",
            ):
                raise PostRejected(str(exc)) from exc
            raise
        action = result.get("createPost") or {}
        if action.get("message"):
            raise PostRejected(action["message"])
        post = action.get("post") or {}
        if not post.get("id"):
            raise BufferError("Buffer не вернул ID поста")
        return post

    async def find_post(
        self, organization_id: str, channel_id: str, asset_id: str, since: datetime,
    ) -> dict | None:
        """Сверяет неизвестный результат мутации по уникальному ID загруженного MP4."""
        cursor = None
        while True:
            data = await self._graphql(
                f"""query TikTokFindPost($input: PostsInput!, $after: String) {{
                    posts(first: 50, after: $after, input: $input) {{
                        edges {{ node {{ {POST_FIELDS} assets {{ id }} }} }}
                        pageInfo {{ hasNextPage endCursor }}
                    }}
                }}""",
                {
                    "input": {
                        "organizationId": organization_id,
                        "filter": {
                            "channelIds": [channel_id], "startDate": since.isoformat(),
                            "status": ["scheduled", "sending", "sent", "error", "draft", "needs_approval"],
                        },
                    },
                    "after": cursor,
                },
            )
            posts = data["posts"]
            for edge in posts["edges"]:
                post = edge["node"]
                if post["channelId"] == channel_id and any(asset["id"] == asset_id for asset in post["assets"]):
                    return post
            page = posts["pageInfo"]
            if not page["hasNextPage"]:
                return None
            if not page["endCursor"] or page["endCursor"] == cursor:
                raise BufferError("Buffer вернул некорректный курсор списка постов")
            cursor = page["endCursor"]

    async def post(self, post_id: str) -> dict:
        result = await self._graphql(
            f"query TikTokPost($input: PostInput!) {{ post(input: $input) {{ {POST_FIELDS} updatedAt }} }}",
            {"input": {"id": post_id}},
        )
        post = result.get("post")
        if not post or post.get("id") != post_id:
            raise BufferError("Buffer не вернул запрошенный пост")
        return post
