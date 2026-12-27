"""Вхід через Google (Firebase ID token) і ліміт токенів на вікно в 5 годин.

Лічильник живе у Firestore, тому перезапуск Render його не скидає.
Вмикається, коли задано FIREBASE_SERVICE_ACCOUNT (JSON ключа сервісного акаунта).
"""
import asyncio
import json
import logging
import math
import os
import re
import time
from dataclasses import dataclass
from urllib.parse import quote

import httpx
from google.auth import jwt
from google.auth.transport.requests import Request as GoogleRequest
from google.oauth2 import service_account

log = logging.getLogger("queen")

LIMIT = int(os.environ.get("QUOTA_TOKENS", 2000))
WINDOW = int(os.environ.get("QUOTA_WINDOW_SECONDS", 5 * 3600))
CERTS_URL = "https://www.googleapis.com/robot/v1/metadata/x509/securetoken@system.gserviceaccount.com"

_raw = os.environ.get("FIREBASE_SERVICE_ACCOUNT", "").strip()
ENABLED = bool(_raw)
PROJECT = ""
_creds = None
if ENABLED:     # зіпсований ключ зупиняє запуск, а не тихо вимикає ліміти
    _info = json.loads(_raw)
    PROJECT = _info["project_id"]
    _creds = service_account.Credentials.from_service_account_info(
        _info, scopes=["https://www.googleapis.com/auth/datastore"])

_certs: dict = {}
_certs_until = 0.0
_tasks: set = set()
transport = None    # для тестів


class Unavailable(Exception):
    pass


@dataclass
class Ticket:
    uid: str
    input: int
    max_tokens: int
    reserved: int
    reset_at: int


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=15, trust_env=False, transport=transport)


async def _get_certs() -> dict:
    global _certs, _certs_until
    if time.time() < _certs_until:
        return _certs
    try:
        async with _client() as c:
            r = await c.get(CERTS_URL)
        r.raise_for_status()
    except httpx.HTTPError as e:
        raise Unavailable("certs") from e
    age = re.search(r"max-age=(\d+)", r.headers.get("cache-control", ""))
    _certs, _certs_until = r.json(), time.time() + (int(age[1]) if age else 3600)
    return _certs


async def verify(authorization: str) -> str | None:
    """Повертає ключ лічильника (пошту, інакше uid) або None. Приймає лише вхід через Google."""
    if not authorization.startswith("Bearer "):
        return None
    certs = await _get_certs()
    try:
        claims = jwt.decode(authorization[7:].strip(), certs=certs, audience=PROJECT)
        uid = claims["sub"]
        if claims["iss"] != f"https://securetoken.google.com/{PROJECT}":
            return None
        if claims["firebase"]["sign_in_provider"] != "google.com":
            return None
    except Exception:       # підроблений, прострочений або чужий токен
        return None
    if not (isinstance(uid, str) and 0 < len(uid) <= 128):
        return None
    # у консолі Firestore документ quota називається поштою, а не випадковими літерами
    email = claims.get("email")
    if claims.get("email_verified") is True and isinstance(email, str) and "@" in email and "/" not in email:
        return email.lower()
    return uid


async def _headers() -> dict:
    if not _creds.valid:
        try:
            await asyncio.to_thread(_creds.refresh, GoogleRequest())
        except Exception as e:
            raise Unavailable("token") from e
    return {"Authorization": f"Bearer {_creds.token}"}


async def _change(uid: str, fn):
    """Атомарно читає та змінює лічильник: запис проходить, лише якщо документ не змінився."""
    url = (f"https://firestore.googleapis.com/v1/projects/{PROJECT}"
           f"/databases/(default)/documents/quota/{quote(uid, safe='')}")
    try:
        async with _client() as c:
            for attempt in range(8):
                r = await c.get(url, headers=await _headers())
                if r.status_code == 404:
                    used, reset_at, guard = 0, 0, {"currentDocument.exists": "false"}
                else:
                    r.raise_for_status()
                    doc = r.json()
                    used = int(doc["fields"]["used"]["integerValue"])
                    reset_at = int(doc["fields"]["reset_at"]["integerValue"])
                    guard = {"currentDocument.updateTime": doc["updateTime"]}
                if reset_at <= time.time():       # вікно минуло
                    used, reset_at = 0, 0
                new, result = fn(used, reset_at)
                if new is None:
                    return result
                w = await c.patch(url, params=guard, headers=await _headers(), json={"fields": {
                    "used": {"integerValue": str(new[0])}, "reset_at": {"integerValue": str(new[1])}}})
                if w.is_success:
                    return result
                if w.status_code not in (400, 409, 412):
                    w.raise_for_status()
                await asyncio.sleep(0.05 * (attempt + 1))
    except (httpx.HTTPError, KeyError, ValueError) as e:
        raise Unavailable("firestore") from e
    raise Unavailable("conflict")


def public(used: int, reset_at: int) -> dict:
    return {"limit": LIMIT, "used": min(used, LIMIT), "reset_at": reset_at}


async def status(uid: str) -> dict:
    return await _change(uid, lambda used, reset_at: (None, public(used, reset_at)))


async def reserve(uid: str, text: str, cap: int) -> tuple[Ticket | None, dict]:
    """Списує наперед найгірший випадок, щоб паралельні запити не перевищили ліміт."""
    cost_in = max(1, math.ceil(len(text) / 3))     # приблизна кількість токенів повідомлення

    def fn(used, reset_at):
        left = LIMIT - used
        if left <= cost_in:
            return None, (None, public(used, reset_at))
        out = min(cap, left - cost_in)
        reset_at = reset_at or int(time.time()) + WINDOW
        total = used + cost_in + out
        return (total, reset_at), (Ticket(uid, cost_in, out, cost_in + out, reset_at), public(total, reset_at))

    return await _change(uid, fn)


async def _settle(t: Ticket, spent: int) -> dict | None:
    def fn(used, reset_at):
        if reset_at != t.reset_at:      # почалося вже нове вікно
            return None, public(used, reset_at)
        total = max(0, used - t.reserved + min(spent, t.reserved))
        return (total, reset_at), public(total, reset_at)

    try:
        return await _change(t.uid, fn)
    except Unavailable as e:            # лишається списаним увесь резерв
        log.error("quota settle failed: %s", e)
        return None


def settle(t: Ticket, spent: int) -> asyncio.Task:
    """Окрема задача: повернення залишку не перерветься, якщо клієнт відключився."""
    task = asyncio.create_task(_settle(t, spent))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return task
