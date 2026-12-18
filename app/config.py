from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import List, Literal

from pydantic import Field, SecretStr, TypeAdapter, ValidationError
from pydantic_settings import BaseSettings, SettingsConfigDict

from .segments import split_list

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class BufferAccount:
    api_key: SecretStr
    organization_id: str
    channel_id: str

    @property
    def configured(self) -> bool:
        return bool(self.api_key.get_secret_value() and self.organization_id and self.channel_id)


class Settings(BaseSettings):
    """Настройки из переменных окружения (файл .env)."""

    model_config = SettingsConfigDict(env_file=".env", env_ignore_empty=True, extra="ignore")

    telegram_bot_token: str
    # Пока не задан, /start присылает ID собеседника. Команды владельца и уведомления требуют его настройки.
    telegram_owner_id: int | None = None

    # Логин стримера: twitch.tv/<логин>
    twitch_channel: str
    # Имя стримера в конце названия ролика — так, как его ищут зрители (например, «Заквиель»).
    # Пусто — имя канала на Twitch. Записывается стримеру в базу, если там имени ещё нет, и дальше берётся оттуда
    streamer_name: str = ""

    # OAuth-клиент Google типа «TVs and Limited Input devices»
    google_client_id: str = ""
    google_client_secret: str = ""

    # Совместимость с первым вариантом настроек 5opka.
    buffer_api_key: SecretStr = SecretStr("")
    buffer_organization_id: str = ""
    buffer_tiktok_channel_id: str = ""

    buffer_5opka_api_key: SecretStr = SecretStr("")
    buffer_5opka_organization_id: str = ""
    buffer_5opka_tiktok_channel_id: str = ""
    buffer_zakviel_api_key: SecretStr = SecretStr("")
    buffer_zakviel_organization_id: str = ""
    buffer_zakviel_tiktok_channel_id: str = ""
    buffer_t2x2_api_key: SecretStr = SecretStr("")
    buffer_t2x2_organization_id: str = ""
    buffer_t2x2_tiktok_channel_id: str = ""
    tiktok_min_views: int = 100
    tiktok_edit_window_sec: int = Field(default=60, ge=0)

    # Ключ шифрования токенов в базе (Fernet)
    secret_key: str

    data_dir: Path = Path("/data")
    tz: str = "UTC"

    # Публикация: ролик без предупреждений становится публичным через publish_delay_min
    # после того, как YouTube его обработал (время на проверку Content ID)
    auto_publish: bool = True
    # Что не мешает автопубликации: ограничение 18+ и блокировка не больше чем в стольких странах (0 — любая
    # блокировка ждёт решения). Действует, когда владелец канала принял политику, где это описано
    auto_publish_age_restricted: bool = True
    auto_publish_max_blocked: int = 10
    publish_privacy: Literal["public", "unlisted"] = "public"
    publish_delay_min: int = 60
    # Сколько дней после публикации следить, не заблокировал ли YouTube ролик
    monitor_days: int = 3

    youtube_language: str = "ru"
    youtube_category_id: str = "20"  # Gaming
    # Плейлист на каждую категорию: опубликованный ролик добавляется в плейлист своей категории
    playlists: bool = True

    # Shorts из популярных клипов канала за последние 7 дней: от shorts_min_views просмотров
    # на Twitch, не больше shorts_per_day за сутки; список клипов проверяется раз в shorts_check_min минут
    shorts: bool = True
    shorts_min_views: int = 100
    shorts_per_day: int = 2
    shorts_check_min: int = 60
    # Shorts короткие и проверяются быстрее: публикуются через столько минут после обработки, а не через publish_delay_min
    shorts_publish_delay_min: int = 30

    # Политика конфиденциальности и условия использования: бот показывает их перед подключением канала.
    # Своя копия бота публикуется со своими страницами
    privacy_url: str = "https://runick7.github.io/twitch-youtube/privacy.html"
    terms_url: str = "https://runick7.github.io/twitch-youtube/terms.html"

    # Слежение за каналом: как часто проверять и сколько ждать после конца стрима
    watch_interval_sec: int = 300
    watch_grace_min: int = 10
    # Как часто во время стрима запрашивать его название: смена названия — граница сегмента
    title_poll_sec: int = 60

    # Нейросети: после нарезки стрима бот придумывает названия и главы роликов по расшифровке речи. Работает,
    # когда заданы ключ Anthropic и ключ распознавания (OpenRouter или Groq). С ai_apply бот сам ставит их на
    # YouTube (после согласия владельца канала с политикой), без него только присылает в Telegram.
    # Оценку расходов сверяем с ai_daily_limit_usd, остальное разбирается на следующий день
    ai_enabled: bool = True
    ai_apply: bool = True
    # Превью роликов: фон с надписью рисует модель изображений через OpenRouter, поверх накладывается фото
    # стримера из data/faces/<логин>/. Нужны ai_apply и согласие с политикой; расход идёт в ai_daily_limit_usd
    ai_thumbnails: bool = True
    ai_daily_limit_usd: float = 0.5
    openrouter_api_key: str = ""
    groq_api_key: str = ""
    anthropic_api_key: str = ""

    # Короче min_segment_sec — приклеить к соседнему, короче skip_shorter_min — не загружать
    min_segment_sec: int = 120
    skip_shorter_min: int = 7
    # Куски одного стрима с той же категорией и тем же названием — один ролик, если между ними прошло
    # не больше join_max_gap_min минут: после долгой другой игры начинается новый ролик
    join_repeated: bool = True
    join_max_gap_min: int = 15
    # Категории, у которых в названии ролика не пишется «часть N»
    no_part_categories: str = "Just Chatting,Minecraft"

    # Не загружать: сегменты этих категорий, если в названии стрима есть одно из слов
    # (так на стримах смотрят сериалы и фильмы), и категории из skip_categories всегда
    skip_title_keywords: str = "во все тяжкие,звоните солу,сериал,серия,фильм,кино"
    skip_title_categories: str = "Just Chatting"
    skip_categories: str = "Watch Party"
    # Загружать, но публиковать только после решения в Telegram
    warn_categories: str = "Slots,Virtual Casino,Poker"

    upload_chunk_mb: int = 32
    upload_limit_mbit: int = 200

    @property
    def legacy_buffer_account(self) -> BufferAccount:
        return BufferAccount(self.buffer_api_key, self.buffer_organization_id, self.buffer_tiktok_channel_id)

    @property
    def tiktok_accounts(self) -> dict[str, BufferAccount]:
        five = BufferAccount(
            self.buffer_5opka_api_key, self.buffer_5opka_organization_id, self.buffer_5opka_tiktok_channel_id,
        )
        if not (five.api_key.get_secret_value() or five.organization_id or five.channel_id):
            five = self.legacy_buffer_account
        accounts = {
            "5opka": five,
            "zakvielchannel": BufferAccount(
                self.buffer_zakviel_api_key, self.buffer_zakviel_organization_id, self.buffer_zakviel_tiktok_channel_id,
            ),
            "t2x2": BufferAccount(
                self.buffer_t2x2_api_key, self.buffer_t2x2_organization_id, self.buffer_t2x2_tiktok_channel_id,
            ),
        }
        return {login: account for login, account in accounts.items() if account.configured}

    @property
    def db_path(self) -> Path:
        return self.data_dir / "app.db"

    @property
    def keywords(self) -> List[str]:
        return split_list(self.skip_title_keywords)

    @property
    def title_categories(self) -> List[str]:
        return split_list(self.skip_title_categories)

    @property
    def skipped_categories(self) -> List[str]:
        return split_list(self.skip_categories)

    @property
    def warned_categories(self) -> List[str]:
        return split_list(self.warn_categories)

    @property
    def unnumbered_categories(self) -> List[str]:
        return split_list(self.no_part_categories)


# Настройки, которые можно задать стримеру отдельно (Streamer.overrides). Остальные общие для всех стримеров
STREAMER_FIELDS = (
    "auto_publish",
    "auto_publish_age_restricted",
    "auto_publish_max_blocked",
    "publish_privacy",
    "publish_delay_min",
    "monitor_days",
    "youtube_language",
    "youtube_category_id",
    "playlists",
    "shorts",
    "shorts_min_views",
    "shorts_per_day",
    "shorts_publish_delay_min",
    "min_segment_sec",
    "skip_shorter_min",
    "join_repeated",
    "join_max_gap_min",
    "no_part_categories",
    "skip_title_keywords",
    "skip_title_categories",
    "skip_categories",
    "warn_categories",
    "ai_enabled",
    "ai_apply",
    "ai_thumbnails",
)
_ADAPTERS = {name: TypeAdapter(Settings.model_fields[name].annotation) for name in STREAMER_FIELDS}


def streamer_settings(settings: Settings, overrides: str | None) -> Settings:
    """Настройки стримера: общие из .env, а поверх — его отличия (JSON из Streamer.overrides)."""
    values = dict(_parse_overrides(overrides)) if overrides else {}
    return settings.model_copy(update=values) if values else settings


_WORDS = {"да": True, "вкл": True, "нет": False, "выкл": False}


def change_override(overrides: str | None, name: str, value: str | None) -> str | None:
    """Новое значение Streamer.overrides после команды /set: value — текст из сообщения, None — вернуть общее.

    ValueError — такой настройки у стримера нет или значение ей не подходит.
    """
    name = name.strip().lower()
    adapter = _ADAPTERS.get(name)
    if adapter is None:
        raise ValueError(f"настройки {name} нет среди тех, что задаются стримеру отдельно")
    values = dict(_parse_overrides(overrides)) if overrides else {}
    if value is None:
        values.pop(name, None)
    else:
        text = value.strip()
        try:
            parsed = adapter.validate_python(_WORDS.get(text.lower(), text))
        except ValidationError as exc:
            raise ValueError(f"значение «{text}» не подходит: {exc.errors()[0]['msg']}") from exc
        if isinstance(parsed, int) and not isinstance(parsed, bool) and parsed < 0:
            raise ValueError("число не может быть отрицательным")
        values[name] = parsed
    return json.dumps(values, ensure_ascii=False) if values else None


def describe_settings(settings: Settings, overrides: str | None) -> list[tuple[str, object, bool]]:
    """Настройки стримера для /set: (имя, действующее значение, задано ли оно стримеру отдельно)."""
    own = dict(_parse_overrides(overrides)) if overrides else {}
    return [(name, own.get(name, getattr(settings, name)), name in own) for name in STREAMER_FIELDS]


@lru_cache(maxsize=64)
def _parse_overrides(text: str) -> tuple[tuple[str, object], ...]:
    """Проверенные отличия. Неизвестные настройки и неверные значения пропускаются с предупреждением в логе."""
    try:
        raw = json.loads(text)
    except ValueError:
        raw = None
    if not isinstance(raw, dict):
        log.warning("Настройки стримера — не объект JSON: %s", text[:200])
        return ()
    values = []
    for key, value in raw.items():
        adapter = _ADAPTERS.get(key)
        if adapter is None:
            log.warning("Настройку %s нельзя задать стримеру отдельно", key)
            continue
        try:
            values.append((key, adapter.validate_python(value)))
        except ValidationError as exc:
            log.warning("Неверное значение настройки стримера %s=%r: %s", key, value, exc.errors()[0]["msg"])
    return tuple(values)
