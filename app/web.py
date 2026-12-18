import asyncio
from contextlib import asynccontextmanager
import os
from pathlib import Path
import secrets

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from jinja2 import Environment, FileSystemLoader
from pydantic import BaseModel, Field

from .commands import parse_command
from .llm import Model, Problem, conversation
from .store import Store, Rule, Settings
from .telegram import Telegram

ROOT = Path(__file__).parent
templates = Environment(loader=FileSystemLoader(ROOT / "templates"), autoescape=True)
NAV = [
    ("settings", "Автоответы", "sliders"),
    ("chats", "Личные чаты", "chats"),
    ("write", "Написать", "pen"),
    ("account", "Подключение", "link"),
    ("log", "Журнал", "clock"),
]


class Token(BaseModel):
    value: str = Field(min_length=15, max_length=180)


class Toggle(BaseModel):
    on: bool


class Line(BaseModel):
    role: str = Field(pattern="^(user|assistant)$")
    content: str = Field(max_length=1800)


class Generation(BaseModel):
    text: str = Field(min_length=1, max_length=1600)
    prompt: str = Field(min_length=1, max_length=1800)
    history: list[Line] = Field(default_factory=list, max_length=12)
    draft: bool = False
    thinking: bool | None = None
    peer: int | None = None


class Send(BaseModel):
    text: str = Field(min_length=1, max_length=4000)
    latest: int


def create_app():
    tasks = {}

    def prepare():
        if not tasks.get("model") or tasks["model"].done():
            tasks["model"] = asyncio.create_task(app.state.model.prepare())

    async def housekeeping():
        while True:
            await asyncio.sleep(300)
            app.state.db.expire()

    @asynccontextmanager
    async def lifespan(app):
        keys = Path(os.getenv("KEY_DIR", ".local/keys"))
        db = Store(Path(os.getenv("DATA_DIR", ".local/data")), keys)
        panel = keys / "panel.key"
        if not panel.exists():
            panel.write_text(secrets.token_urlsafe(32), encoding="ascii")
            os.chmod(panel, 0o600)
        app.state.key = panel.read_text(encoding="ascii").strip()
        model = Model(os.getenv("OLLAMA_URL", "http://127.0.0.1:11434"),
                      os.getenv("MODEL", "qwen3.5:9b"))
        tg = Telegram(db, model)
        app.state.db, app.state.model, app.state.tg = db, model, tg
        prepare()
        tg.start()
        tasks["cleanup"] = asyncio.create_task(housekeeping())
        try:
            yield
        finally:
            for task in tasks.values():
                task.cancel()
            await asyncio.gather(*tasks.values(), return_exceptions=True)
            await tg.close()
            await model.http.aclose()
            db.db.close()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")

    @app.middleware("http")
    async def guard(request: Request, call_next):
        host = request.headers.get("host", "")
        path = request.url.path
        if host not in ("127.0.0.1:8765", "localhost:8765"):
            return JSONResponse({"error": "Недоступный адрес"}, 403)
        if request.method != "GET" and (request.headers.get("origin") != "http://" + host
                                        or request.headers.get("x-bot-me") != "1"):
            return JSONResponse({"error": "Откройте локальную панель заново"}, 403)
        if path.startswith("/api/") and path != "/api/login":
            cookie = request.cookies.get("botme_panel", "")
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
        return {"ok": True}

    @app.get("/", response_class=HTMLResponse)
    async def index():
        return templates.get_template("index.html").render(nav=NAV)

    @app.post("/api/login")
    async def login(token: Token):
        if not secrets.compare_digest(token.value.encode(), app.state.key.encode()):
            raise Problem("Неверный ключ панели")
        r = JSONResponse({"ok": True})
        r.set_cookie("botme_panel", app.state.key, httponly=True, samesite="strict", path="/api")
        return r

    @app.post("/api/lock")
    async def lock():
        r = JSONResponse({"ok": True})
        r.delete_cookie("botme_panel", path="/api")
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
                      mode=db.mode(c), rule=c.rule, memory_limit=c.memory_limit, count=len(c.history))
                 for c in sorted(db.chats.values(), key=lambda x: -x.last)]
        return dict(settings=db.settings, model=model.name, status=model.status, ready=model.ready,
                    enabled=tg.enabled, connected=tg.connected, online=tg.online, owner=bool(account.get("owner")),
                    bot=account.get("username"), nonce=account.get("nonce"), chats=chats, log=list(tg.events))

    @app.post("/api/retry")
    async def retry():
        prepare()
        return {"ok": True}

    @app.post("/api/config")
    async def config(settings: Settings):
        db, tg = app.state.db, app.state.tg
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
        app.state.tg.cancel(peer)
        chat.rule = data
        app.state.db.save(chat)
        return {"ok": True}

    @app.post("/api/chats/{peer}/clear")
    async def clear(peer: int):
        chat = chat_of(peer)
        app.state.tg.cancel(peer)
        chat.history.clear()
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
        personal = chat_of(data.peer).rule.prompt if data.peer else ""
        history = [m.model_dump() for m in data.history]
        command = None if data.draft else parse_command(data.text)
        thinking = app.state.db.settings.thinking if data.thinking is None else data.thinking
        if command:
            messages = command.messages(data.prompt, personal, history)
            answer = await command.generate(app.state.model, messages, thinking=thinking)
        else:
            messages = conversation(data.prompt, personal, history, data.text, draft=data.draft)
            answer = await app.state.model.generate(messages, thinking=thinking, draft=data.draft)
        return {"text": answer}

    return app


app = create_app()
