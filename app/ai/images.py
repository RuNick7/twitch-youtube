"""Фон превью через OpenRouter Images API (Nano Banana 2.1): одна картинка 16:9 по описанию."""

from __future__ import annotations

import asyncio
import base64
import binascii
import logging

import httpx

log = logging.getLogger(__name__)

URL = "https://openrouter.ai/api/v1/images"
MODEL = "google/gemini-nano-banana-2.1"
ESTIMATE_USD = 0.06  # настоящая цена приходит в ответе: около $0.05 за картинку
TIMEOUT = 300.0
ATTEMPTS = 3
RETRY_SEC = 20.0
WAIT_MAX_SEC = 120.0
ACCOUNT_STATUSES = (401, 403)


class ImageError(RuntimeError):
    def __init__(self, message: str, account: bool = False, later: bool = False):
        super().__init__(message)
        self.account = account  # дело в ключе или балансе, а не в этой картинке
        self.later = later  # OpenRouter просит подождать: лимит запросов или заняты другими


async def generate(http: httpx.AsyncClient, api_key: str, prompt: str) -> tuple[bytes, float]:
    """Картинка по подсказке и цена запроса. ImageError — картинки не будет."""
    body = {"model": MODEL, "prompt": prompt, "aspect_ratio": "16:9", "resolution": "1K"}
    problem, later = "нет ответа", False
    for attempt in range(1, ATTEMPTS + 1):
        wait = RETRY_SEC * attempt
        try:
            resp = await http.post(URL, headers={"Authorization": f"Bearer {api_key}"}, json=body, timeout=TIMEOUT)
        except httpx.TransportError as exc:
            problem, later = str(exc) or type(exc).__name__, False
        else:
            if resp.status_code == 200:
                return _image(resp)
            problem = _problem(resp)
            # 402 бывает и «подождите, идут другие запросы», и «нет денег»
            busy = resp.status_code == 402 and "in_flight" in resp.text
            if resp.status_code in ACCOUNT_STATUSES or (resp.status_code == 402 and not busy):
                raise ImageError(f"OpenRouter не принял ключ или на балансе нет денег ({problem})", account=True)
            if resp.status_code not in (408, 429) and resp.status_code < 500 and not busy:
                raise ImageError(f"OpenRouter отклонил запрос картинки ({problem})")
            wait = min(_retry_after(resp) or wait, WAIT_MAX_SEC)
            later = busy or resp.status_code == 429
        if attempt < ATTEMPTS:
            log.info("Картинка: %s, повтор через %.0f с", problem, wait)
            await asyncio.sleep(wait)
    raise ImageError(f"OpenRouter не отдал картинку: {problem}", later=later)


def _image(resp: httpx.Response) -> tuple[bytes, float]:
    try:
        data = resp.json()
        picture = base64.b64decode(data["data"][0]["b64_json"], validate=True)
    except (ValueError, KeyError, IndexError, TypeError, binascii.Error) as exc:
        raise ImageError("в ответе OpenRouter нет картинки") from exc
    if not picture:
        raise ImageError("в ответе OpenRouter пустая картинка")
    spent = (data.get("usage") or {}).get("cost")
    return picture, float(spent) if spent is not None else ESTIMATE_USD


def _problem(resp: httpx.Response) -> str:
    try:
        message = resp.json()["error"]["message"]
    except (ValueError, KeyError, TypeError):
        message = resp.text
    return f"HTTP {resp.status_code}: {str(message)[:300]}"


def _retry_after(resp: httpx.Response) -> float | None:
    try:
        return max(0.0, float(resp.headers.get("Retry-After", "")))
    except ValueError:
        return None
