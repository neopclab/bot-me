import asyncio
from contextlib import asynccontextmanager
import os
from pathlib import Path
import secrets
import time

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from jinja2 import Environment, FileSystemLoader
from pydantic import BaseModel, Field

from .llm import Model, Problem, conversation
from .memory import consent_request
from .model_api import ModelAPI
from .search import answer_from_search
from .store import Store, Rule, Settings
from .telegram import Telegram

ROOT = Path(__file__).parent
WATCH_INTERVAL = 10
templates = Environment(loader=FileSystemLoader(ROOT / "templates"), autoescape=True)
NAV = [
    ("settings", "Настройки", "sliders"),
    ("chats", "Личные чаты", "chats"),
    ("write", "Написать", "pen"),
    ("account", "Telegram", "link"),
    ("log", "Журнал", "clock"),
]


class Token(BaseModel):
    value: str = Field(min_length=15, max_length=180)


class Toggle(BaseModel):
    on: bool


class Generation(BaseModel):
    text: str = Field(min_length=1, max_length=1600)
    peer: int | None = None


class Send(BaseModel):
    text: str = Field(min_length=1, max_length=4000)
    latest: int


def create_app():
    tasks = {}
    port = 8765
    cookie_name = "botme_panel"
    model_lock = asyncio.Lock()

    def checking():
        return app.state.model.checking or bool(tasks.get("model") and not tasks["model"].done())

    def schedule_model(*, startup=False, manual=False):
        if checking():
            return False
        model = app.state.model

        async def run():
            try:
                if startup:
                    await model.prepare()
                else:
                    await model.check(manual=manual)
            except Exception:
                # A provider error can include private input. Report only a generic status.
                model._failed("Сбой проверки модели")

        tasks["model"] = asyncio.create_task(run())
        return True

    async def watch():
        while True:
            await asyncio.sleep(WATCH_INTERVAL)
            tg, model = app.state.tg, app.state.model
            await tg.watch_poll()
            now = time.monotonic()
            if (tg.enabled and now >= model.next_probe and not model_lock.locked()
                    and not model.lock.locked() and (not tg.pending or not model.ready)):
                schedule_model()
            app.state.last_watch = now

    async def housekeeping():
        while True:
            await asyncio.sleep(300)
            app.state.db.expire()

    @asynccontextmanager
    async def lifespan(app):
        keys = Path(os.getenv("KEY_DIR", ".local/keys"))
        directory = Path(os.getenv("DATA_DIR", ".local/data"))
        db = Store(directory, keys)
        panel = keys / "panel.key"
        if not panel.exists():
            panel.write_text(secrets.token_urlsafe(32), encoding="ascii")
            os.chmod(panel, 0o600)
        app.state.key = panel.read_text(encoding="ascii").strip()
        app.state.api = ModelAPI.load(db)
        model = app.state.api.client()
        tg = Telegram(db, model)
        app.state.db, app.state.model, app.state.tg = db, model, tg
        model.notify = tg.log
        schedule_model(startup=True)
        tg.start()
        app.state.last_watch = time.monotonic()
        tasks["watch"] = asyncio.create_task(watch())
        tasks["search"] = asyncio.create_task(tg.search.monitor())
        tasks["cleanup"] = asyncio.create_task(housekeeping())
        try:
            yield
        finally:
            for task in tasks.values():
                task.cancel()
            await asyncio.gather(*tasks.values(), return_exceptions=True)
            await tg.close()
            await app.state.model.http.aclose()
            db.db.close()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")

    @app.middleware("http")
    async def guard(request: Request, call_next):
        host = request.headers.get("host", "")
        path = request.url.path
        if host not in (f"127.0.0.1:{port}", f"localhost:{port}"):
            return JSONResponse({"error": "Недоступный адрес"}, 403)
        if request.method != "GET" and (request.headers.get("origin") != "http://" + host
                                        or request.headers.get("x-bot-me") != "1"):
            return JSONResponse({"error": "Откройте локальную панель заново"}, 403)
        if path.startswith("/api/") and path != "/api/login":
            cookie = request.cookies.get(cookie_name, "")
            if not secrets.compare_digest(cookie.encode(), app.state.key.encode()):
                return JSONResponse({"error": "Откройте панель через Start.cmd"}, 401)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["Content-Security-Policy"] = ("default-src 'self'; frame-ancestors 'none'; "
                                                        "base-uri 'none'; form-action 'self'; object-src 'none'")
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.exception_handler(Problem)
    async def problem(_, exc):
        return JSONResponse({"error": str(exc)}, 400)

    @app.exception_handler(RequestValidationError)
    async def invalid(_, exc):
        return JSONResponse({"error": "Проверьте заполнение полей и выбранные условия."}, 422)

    @app.get("/health")
    async def health():
        # External failures are handled in-process. Restart a stuck worker only.
        ok = (not tasks["watch"].done() and time.monotonic() - app.state.last_watch < 45
              and app.state.tg.poll_healthy)
        return JSONResponse({"ok": ok}, status_code=200 if ok else 503)

    @app.get("/", response_class=HTMLResponse)
    async def index():
        return templates.get_template("index.html").render(nav=NAV)

    @app.post("/api/login")
    async def login(token: Token):
        if not secrets.compare_digest(token.value.encode(), app.state.key.encode()):
            raise Problem("Неверный ключ панели")
        r = JSONResponse({"ok": True})
        r.set_cookie(cookie_name, app.state.key, httponly=True, samesite="strict", path="/api")
        return r

    @app.post("/api/lock")
    async def lock():
        r = JSONResponse({"ok": True})
        r.delete_cookie(cookie_name, path="/api")
        return r

    def chat_of(peer):
        chat = app.state.db.chats.get(peer)
        if chat is None:
            raise Problem("Чат недоступен")
        return chat

    @app.get("/api/state")
    async def state():
        db, model, tg = app.state.db, app.state.model, app.state.tg
        account = tg.account
        chats = [dict(peer=c.peer, name=c.name, username=c.username, last=c.last, seen=c.seen,
                      can_send=tg.can_send(c),
                      auto_reply=tg.enabled and tg.connected and db.mode(c) != "off",
                      command_block=tg.command_block(c),
                      mode=db.mode(c), rule=c.rule, memory_limit=c.memory_limit,
                      count=len(c.history), fact_count=len(c.facts),
                      consent_request=consent_request(c.memory_limit) if c.memory_limit else "")
                 for c in sorted(db.chats.values(), key=lambda x: -x.last)]
        next_check = None
        if tg.enabled and not checking():
            next_check = int(time.time() + max(0, model.next_probe - time.monotonic()))
        return dict(settings=db.settings, model=model.name, status=model.status, ready=model.ready,
                    search=tg.search.public(),
                    health=dict(polling=tg.poll_healthy, model_checked=model.checked_at,
                                model_checking=checking(), next_check=next_check),
                    backend=model.backend, model_api=app.state.api.public(),
                    enabled=tg.enabled, connected=tg.connected, online=tg.online, owner=bool(account.get("owner")),
                    bot=account.get("username"), nonce=account.get("nonce"), chats=chats, log=list(tg.events))

    @app.post("/api/retry")
    async def retry():
        async with model_lock:
            schedule_model(startup=True)
        return {"ok": True}

    @app.post("/api/check")
    async def check():
        if model_lock.locked():
            return {"started": False}
        return {"started": schedule_model(manual=True)}

    @app.post("/api/model/list")
    async def list_models(data: ModelAPI):
        config = data.with_saved_key(app.state.api)
        return {"models": await config.list_models()}

    @app.post("/api/model")
    async def connect_model(data: ModelAPI):
        if not data.model:
            raise Problem("Выбери модель из списка.")
        async with model_lock:
            config = data.with_saved_key(app.state.api)
            candidate = config.client()
            previous = app.state.model
            try:
                if isinstance(candidate, Model):
                    await candidate.prepare(allow_pull=False)
                else:
                    await candidate.prepare()
                if not candidate.ready:
                    raise Problem(candidate.status)
                config.save(app.state.db)
                app.state.tg.cancel()
                app.state.api = config
                candidate.notify = app.state.tg.log
                app.state.model = app.state.tg.model = candidate
                app.state.tg.log(f"Модель подключена · {candidate.backend}")
            finally:
                if app.state.model is not candidate:
                    await candidate.http.aclose()
            tasks["model"].cancel()
            await asyncio.gather(tasks["model"], return_exceptions=True)
            await previous.http.aclose()
        return config.public()

    @app.post("/api/config")
    async def config(settings: Settings):
        db, tg = app.state.db, app.state.tg
        if "web_search" not in settings.model_fields_set:
            settings.web_search = db.settings.web_search
        tg.cancel()
        db.configure(settings)
        return {"ok": True}

    @app.post("/api/active")
    async def active(data: Toggle):
        app.state.tg.activate(data.on)
        return {"ok": True}

    @app.post("/api/attach")
    async def attach(token: Token):
        import re
        if not re.fullmatch(r"[0-9]{5,15}:[a-zA-Z0-9_-]{25,100}", token.value):
            raise Problem("Проверьте формат токена BotFather")
        await app.state.tg.attach(token.value)
        return {"ok": True}

    @app.post("/api/detach")
    async def detach():
        await app.state.tg.close(detach=True)
        return {"ok": True}

    @app.post("/api/chats/{peer}/rule")
    async def rule(peer: int, data: Rule):
        chat = chat_of(peer)
        if data.mode == "inherit" and data.long_term and (
            chat.rule.mode != "inherit" or data.memory != chat.automatic_memory
        ):
            raise Problem("Лимит памяти изменился. Открой чат заново.")
        app.state.tg.cancel(peer)
        chat.rule = data
        app.state.db.save(chat)
        return {"ok": True}

    @app.get("/api/chats/{peer}/facts")
    async def list_facts(peer: int):
        chat = chat_of(peer)
        app.state.db.prune(chat)
        return {"facts": [fact.public() for fact in reversed(chat.facts)]}

    @app.post("/api/chats/{peer}/facts/{fact_id}/delete")
    async def delete_fact(peer: int, fact_id: str):
        chat = chat_of(peer)
        if not chat.forget_fact(fact_id):
            raise Problem("Заметка уже удалена или недоступна.")
        app.state.tg.cancel(peer)
        app.state.db.save(chat)
        return {"ok": True}

    @app.post("/api/chats/{peer}/clear")
    async def clear(peer: int):
        chat = chat_of(peer)
        app.state.tg.cancel(peer)
        chat.clear_memory()
        app.state.db.save(chat)
        return {"ok": True}

    @app.post("/api/chats/{peer}/send")
    async def send(peer: int, data: Send):
        chat = chat_of(peer)
        if data.latest != chat.seen:
            raise Problem("Есть новое сообщение. Проверьте диалог перед отправкой.")
        await app.state.tg.send(chat, data.text)
        return {"ok": True}

    @app.post("/api/generate")
    async def generate(data: Generation):
        chat = chat_of(data.peer) if data.peer else None
        if chat:
            app.state.db.prune(chat)
        settings = app.state.db.settings
        if settings.web_search:
            brief = await app.state.tg.search.lookup(data.text)
            if brief:
                answer = await answer_from_search(app.state.model, brief, settings.thinking)
                return {"text": answer}
        messages = conversation(settings.prompt, chat.rule.prompt if chat else "", [], data.text,
                                draft=True, facts=chat.facts if chat else ())
        answer = await app.state.model.generate(messages, thinking=settings.thinking, draft=True)
        return {"text": answer}

    return app


app = create_app()
