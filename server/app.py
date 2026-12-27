"""Queen Nano API: перевіряє запити й передає їх локальному llama-server (ваші ваги GGUF)."""
import asyncio
import hmac
import json
import logging
import os
import re
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse

import quota

HERE = Path(__file__).parent


def env_int(name: str, default: int) -> int:
    return int(os.environ.get(name, default))


LLAMA_URL = os.environ.get("LLAMA_URL", "http://127.0.0.1:8719")
ACCESS_CODE = ""             # вхід без коду
ALLOW_ANONYMOUS = True
SITE = "https://queenai.pages.dev"
PARALLEL = env_int("PARALLEL", 2)          # стільки ж, скільки --parallel у llama-server
MAX_QUEUE = env_int("MAX_QUEUE", 8)
QUEUE_TIMEOUT = env_int("QUEUE_TIMEOUT", 120)
RATE_PER_MIN = env_int("RATE_PER_MIN", 10)
MAX_TOKENS = 400             # довші відповіді (код)
MAX_MESSAGE_CHARS = env_int("MAX_MESSAGE_CHARS", 4000)
MAX_HISTORY_CHARS = env_int("MAX_HISTORY_CHARS", 9000)
MAX_BODY = 128 * 1024

if not ACCESS_CODE and not ALLOW_ANONYMOUS:
    raise SystemExit("Задайте ACCESS_CODE (або свідомо ALLOW_ANONYMOUS=1).")

SYSTEM_PROMPT = (HERE / "system_prompt.txt").read_text(encoding="utf-8").strip()
FACTS = json.loads((HERE / "topic_facts.json").read_text(encoding="utf-8"))
TAIWAN = ("тайван", "taiwan")
CENSORED = ("тяньань", "tiananmen", "гонконг", "hong kong", "синьцзян", "сіньцзян",
            "xinjiang", "уйгур", "uyghur", "тибет", "tibet")

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("queen")

slots = asyncio.Semaphore(PARALLEL)
active = 0                      # ті, що генерують, плюс черга
hits: dict[str, deque] = defaultdict(deque)
bad_codes: dict[str, deque] = defaultdict(deque)


def fail(status: int, message: str) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status)


def over_limit(table: dict, key: str, limit: int, add: bool = True) -> bool:
    now = time.monotonic()
    if len(table) > 10000:      # захист пам'яті від великої кількості адрес
        table.clear()
    q = table[key]
    while q and now - q[0] > 60:
        q.popleft()
    if len(q) >= limit:
        return True
    if add:
        q.append(now)
    return False


def authorize(request: Request) -> JSONResponse | None:
    if not ACCESS_CODE:
        return None
    ip = request.client.host if request.client else "?"
    if over_limit(bad_codes, ip, 10, add=False):
        return fail(429, "Забагато невдалих спроб. Зачекайте хвилину.")
    given = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
    if not hmac.compare_digest(given.encode(), ACCESS_CODE.encode()):
        over_limit(bad_codes, ip, 10)
        return fail(401, "Неправильний код доступу.")
    return None


def build_messages(data) -> list[dict]:
    """Приймає лише ролі user/assistant: системний промпт задає тільки сервер."""
    if not isinstance(data, dict) or not isinstance(data.get("messages"), list):
        raise ValueError("Очікується JSON {\"messages\": [...]}.")
    msgs = data["messages"]
    if not 1 <= len(msgs) <= 100:
        raise ValueError("Кількість повідомлень має бути від 1 до 100.")
    clean = []
    for i, m in enumerate(msgs):
        role = "user" if i % 2 == 0 else "assistant"
        if not isinstance(m, dict) or m.get("role") != role or not isinstance(m.get("content"), str):
            raise ValueError("Ролі мають чергуватися: user, assistant, user…")
        clean.append({"role": role, "content": m["content"]})
    if clean[-1]["role"] != "user" or not clean[-1]["content"].strip():
        raise ValueError("Останнє повідомлення має бути непорожнім від user.")
    if len(clean[-1]["content"]) > MAX_MESSAGE_CHARS:
        raise ValueError(f"Повідомлення задовге (більше {MAX_MESSAGE_CHARS} символів).")
    # як у ai.rs: останні репліки, найстаріші відкидаємо, щоб вміститися в контекст
    clean = clean[-11:]
    while len(clean) > 1 and sum(len(m["content"]) for m in clean) > MAX_HISTORY_CHARS:
        clean = clean[2:]
    system = SYSTEM_PROMPT
    asked = " ".join(m["content"].lower() for m in clean if m["role"] == "user")
    if any(k in asked for k in TAIWAN):
        system += FACTS["taiwan"]
    if any(k in asked for k in CENSORED):
        system += FACTS["censored"]
    return [{"role": "system", "content": system}, *clean]


# Питання про особу вирішує сервер: маленька модель тут може відповісти не те.
# Базову модель у чаті не називаємо, але й не заперечуємо: вона вказана на сторінці «Ліцензії».


def identity_answer(text: str) -> str | None:
    q = text.lower().strip()
    if len(q) > 120:
        return None
    base = bool(BASE.search(q))
    if not base and not WHO.match(q):
        return None
    if re.search("[іїєґ]|хто|ти ", q):
        lang = "uk"
    else:
        lang = "ru" if re.search("[а-яё]", q) else "en"
    return ANSWERS[lang][base]


def sse(obj: dict) -> str:
    return f"data: {json.dumps(obj, ensure_ascii=False)}\n\n"


async def keepalive(lines, every: float = 10):
    """Віддає рядки потоку, а під час довгих пауз — None."""
    pending = None
    try:
        while True:
            pending = pending or asyncio.ensure_future(anext(lines))
            done, _ = await asyncio.wait({pending}, timeout=every)
            if not done:
                yield None
                continue
            try:
                line = pending.result()
            except StopAsyncIteration:
                return
            pending = None
            yield line
    finally:
        if pending and not pending.done():
            pending.cancel()


async def warmup():
    """Один раз читає системний промпт, щоб перший відвідувач чекав менше."""
    body = {"messages": [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": "Привіт"}],
            "max_tokens": 1, "cache_prompt": True, "chat_template_kwargs": {"enable_thinking": False}}
    async with slots:
        async with httpx.AsyncClient(timeout=900, trust_env=False) as client:
            for _ in range(300):
                try:
                    if (await client.post(f"{LLAMA_URL}/v1/chat/completions", json=body)).status_code == 200:
                        log.info("прогрів завершено")
                        return
                except httpx.HTTPError:
                    pass
                await asyncio.sleep(2)


@asynccontextmanager
async def lifespan(_app):
    task = asyncio.create_task(warmup()) if os.environ.get("WARMUP") == "1" else None
    # перейменувати старі документи quota на пошти (один раз переносить, далі нічого не робить)
    migration = asyncio.create_task(quota.migrate())
    yield
    migration.cancel()
    if task:
        task.cancel()


app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=[SITE], allow_methods=["GET", "POST"], allow_headers=["Content-Type", "Authorization"])
if not quota.ENABLED:
    log.warning("FIREBASE_SERVICE_ACCOUNT не задано: вхід і ліміти ВИМКНЕНІ")


async def signed_in(request: Request):
    """(uid, None) або (None, відповідь з помилкою)."""
    try:
        uid = await quota.verify(request.headers.get("authorization", ""))
    except quota.Unavailable:
        return None, fail(503, "Перевірка входу тимчасово недоступна.")
    return (uid, None) if uid else (None, fail(401, "Увійдіть через Google."))


async def generate(messages: list[dict], ticket=None):
    global active
    active += 1
    started = time.monotonic()
    acquired = False
    outcome = "cancelled"
    produced, settled = 0, False
    try:
        while not acquired:     # чекаємо на вільний слот, не даючи з'єднанню «заснути»
            try:
                await asyncio.wait_for(slots.acquire(), 5)
                acquired = True
            except asyncio.TimeoutError:
                if time.monotonic() - started > QUEUE_TIMEOUT:
                    outcome = "queue_timeout"
                    yield sse({"error": "Сервер перевантажений. Спробуйте пізніше."})
                    return
                yield ": waiting\n\n"
        body = {
            "messages": messages, "stream": True, "max_tokens": ticket.max_tokens if ticket else MAX_TOKENS,
            "temperature": 0.4, "top_p": 0.9, "repeat_penalty": 1.05, "cache_prompt": True,
            "chat_template_kwargs": {"enable_thinking": False},
        }
        finish, timings = None, {}
        timeout = httpx.Timeout(600, connect=3)
        async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
            async with client.stream("POST", f"{LLAMA_URL}/v1/chat/completions", json=body) as r:
                if r.status_code != 200:
                    detail = (await r.aread())[:500]
                    log.error("llama-server %s: %s", r.status_code, detail)
                    outcome = f"upstream_{r.status_code}"
                    yield sse({"error": "Модель ще завантажується." if r.status_code == 503
                               else "Модель не змогла обробити запит. Очистіть розмову."})
                    return
                async for line in keepalive(r.aiter_lines()):
                    if line is None:
                        yield ": working\n\n"
                        continue
                    if not line.startswith("data: ") or line == "data: [DONE]":
                        continue
                    chunk = json.loads(line[6:])
                    if "error" in chunk:
                        raise RuntimeError(chunk["error"])
                    timings = chunk.get("timings", timings)
                    for choice in chunk.get("choices", []):
                        finish = choice.get("finish_reason") or finish
                        text = choice.get("delta", {}).get("content")
                        if text:
                            produced += 1     # llama-server шле один токен на подію
                            yield sse({"t": text})
        if finish is None:
            raise RuntimeError("stream ended early")
        outcome = finish
        usage = None
        if ticket:
            produced = max(produced, timings.get("predicted_n") or 0)
            settled = True
            usage = await asyncio.shield(quota.settle(ticket, ticket.input + produced))
        yield sse({"done": True, "finish": finish, "quota": usage,
                   "tokens": timings.get("predicted_n"),
                   "tokens_per_second": round(timings.get("predicted_per_second") or 0, 1)})
    except httpx.ConnectError:
        outcome = "offline"
        log.error("llama-server недоступний")
        yield sse({"error": "Модель зараз офлайн."})
    except Exception:
        outcome = "error"
        log.exception("помилка генерації")
        yield sse({"error": "Помилка сервера під час генерації."})
    finally:
        active -= 1
        if acquired:
            slots.release()
        if ticket and not settled:
            # збій без жодного токена не коштує нічого; «Стоп» коштує вже зроблене
            quota.settle(ticket, ticket.input + produced if produced or outcome == "cancelled" else 0)
        # тексти розмов у лог не пишемо
        log.info("chat outcome=%s seconds=%.1f active=%d", outcome, time.monotonic() - started, active)


@app.get("/api/health")
async def health():
    try:
        async with httpx.AsyncClient(timeout=3, trust_env=False) as client:
            r = await client.get(f"{LLAMA_URL}/health")
        state = "ok" if r.status_code == 200 else "loading"
    except httpx.HTTPError:
        state = "offline"
    return JSONResponse({"status": state, "model": "Queen Nano"}, status_code=200 if state == "ok" else 503)


@app.get("/api/quota")
async def my_quota(request: Request):
    if not quota.ENABLED:
        return fail(404, "Ліміти вимкнені.")
    uid, denied = await signed_in(request)
    if denied:
        return denied
    try:
        return JSONResponse(await quota.status(uid), headers={"Cache-Control": "no-store"})
    except quota.Unavailable:
        return fail(503, "Ліміти тимчасово недоступні.")


@app.get("/api/info")
async def info(request: Request):
    """Доказ, який саме файл моделі завантажено (лише з кодом доступу)."""
    if denied := authorize(request):
        return denied
    try:
        async with httpx.AsyncClient(timeout=5, trust_env=False) as client:
            p = (await client.get(f"{LLAMA_URL}/props")).json()
    except (httpx.HTTPError, ValueError):
        return fail(503, "Модель зараз офлайн.")
    return {"model_file": Path(p.get("model_path", "")).name, "slots": p.get("total_slots"),
            "context_per_slot": p.get("default_generation_settings", {}).get("n_ctx")}


@app.post("/api/chat")
async def chat(request: Request):
    if denied := authorize(request):
        return denied
    uid = None
    if quota.ENABLED:
        uid, denied = await signed_in(request)
        if denied:
            return denied
    # з входом рахуємо за акаунтом: IP із заголовків легко підробити
    key = uid or (request.client.host if request.client else "?")
    if over_limit(hits, key, RATE_PER_MIN):
        return fail(429, "Забагато запитів. Зачекайте хвилину.")
    raw = b""
    async for part in request.stream():
        raw += part
        if len(raw) > MAX_BODY:
            return fail(413, "Запит завеликий.")
    try:
        messages = build_messages(json.loads(raw))
    except ValueError as e:     # JSONDecodeError теж ValueError
        msg = "Некоректний JSON." if isinstance(e, (json.JSONDecodeError, UnicodeDecodeError)) else str(e)
        return fail(400, msg)
    if active >= PARALLEL + MAX_QUEUE:
        return fail(503, "Черга заповнена. Спробуйте за хвилину.")
    ticket = None
    if uid:
        try:
            ticket, usage = await quota.reserve(uid, messages[-1]["content"], MAX_TOKENS)
        except quota.Unavailable:     # без лічильника не генеруємо
            return fail(503, "Ліміти тимчасово недоступні.")
        if not ticket:
            return JSONResponse({"error": "Ліміт токенів вичерпано. Зачекайте на оновлення.", **usage},
                                status_code=429)
    return StreamingResponse(generate(messages, ticket), media_type="text/event-stream",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


# Стару сторінку прибрано: сайт живе на Cloudflare Pages
@app.get("/")
async def root():
    return fail(404, "Not found")
