"""Single-process web adapter for the shared shop session."""

import asyncio
import json
import re
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from secrets import compare_digest, token_urlsafe
from time import monotonic

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from jinja2 import Environment, FileSystemLoader, select_autoescape
from starlette.concurrency import run_in_threadpool
from starlette.templating import Jinja2Templates

from pizza_knowledge.session import Session

_WEB = Path(__file__).resolve().parent
_COOKIE = "pizza_session"
_SESSION_LIMIT = 128
_SESSION_TTL = 30 * 60
_BODY_LIMIT = 16 * 1024
_DOCS = {"rules.md", "courses.md"}
_LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}


@dataclass
class _BrowserSession:
    core: Session
    csrf: str = field(default_factory=lambda: token_urlsafe(32))
    last_seen: float = field(default_factory=monotonic)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


async def _read_object(request: Request) -> dict:
    if request.headers.get("content-type", "").partition(";")[0].strip().lower() != "application/json":
        raise HTTPException(415, "Ожидается запрос в формате JSON.")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > _BODY_LIMIT:
            raise HTTPException(413, "Запрос слишком длинный.")
        body.extend(chunk)
    try:
        value = json.loads(body)
    except (ValueError, RecursionError):
        raise HTTPException(400, "Не удалось прочитать запрос.") from None
    if not isinstance(value, dict):
        raise HTTPException(400, "Ожидается объект JSON.")
    return value


def _text_field(body: dict, name: str, max_length: int) -> str:
    value = body.get(name)
    if body.keys() != {name} or not isinstance(value, str) or not value.strip() or len(value) > max_length:
        raise HTTPException(422, "Заполните поле и проверьте его длину.")
    if any(0xD800 <= ord(char) <= 0xDFFF for char in value):
        raise HTTPException(422, "Поле содержит недопустимые символы.")
    return value.strip()


def _result(status: str, text: str) -> dict:
    return {"status": status, "text": text, "sources": []}


async def _call(handler, *args) -> dict:
    try:
        return await run_in_threadpool(handler, *args)
    except Exception:
        return _result(
            "backend_error", "Не удалось получить ответ сервиса. Если вы подтверждали действие, проверьте статус заказа перед повтором."
        )


def _set_session_cookie(response, session_id: str, request: Request) -> None:
    response.set_cookie(_COOKIE, session_id, httponly=True, samesite="strict", secure=request.url.scheme == "https")


def _course_date(value) -> str:
    try:
        return date.fromisoformat(str(value)).strftime("%d.%m.%Y")
    except ValueError:
        return str(value)


def _price(value) -> str:
    return f"{value:,}".replace(",", "\u202f") if isinstance(value, int) else str(value)


def create_app(service, client, retriever, trace_dir=None) -> FastAPI:
    """Build the local app. Run it on loopback with a single Uvicorn worker."""
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.state.docs_dir = next((path for path in (Path.cwd(), _WEB.parents[2])
                               if all((path / name).is_file() for name in _DOCS)), Path.cwd())
    env = Environment(loader=FileSystemLoader(_WEB / "templates"), autoescape=select_autoescape())
    env.filters.update(course_date=_course_date, price=_price)
    templates = Jinja2Templates(env=env)
    app.mount("/static", StaticFiles(directory=_WEB / "static"), name="static")
    sessions: dict[str, _BrowserSession] = {}

    @app.middleware("http")
    async def local_only(request: Request, call_next):
        try:
            hostname = request.url.hostname
        except ValueError:
            hostname = None
        if hostname not in _LOCAL_HOSTS:
            return JSONResponse(_result("request_error", "Интерфейс доступен только локально."), status_code=400)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; connect-src 'self'; "
            "base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
        )
        return response

    @app.exception_handler(HTTPException)
    async def request_error(request: Request, exc: HTTPException):
        return JSONResponse(_result("request_error", exc.detail), status_code=exc.status_code)

    def expire_sessions() -> None:
        cutoff = monotonic() - _SESSION_TTL
        for session_id, entry in list(sessions.items()):
            if not entry.lock.locked() and entry.last_seen < cutoff:
                del sessions[session_id]

    def new_session(replace: str | None = None) -> tuple[str, _BrowserSession]:
        if replace is None and len(sessions) >= _SESSION_LIMIT:
            raise HTTPException(503, "Все кассы заняты. Попробуйте позже.")
        session_id = token_urlsafe(32)
        entry = _BrowserSession(Session(service, client, retriever, trace_dir=trace_dir, casual_chat=True))
        if replace is not None:
            del sessions[replace]
        sessions[session_id] = entry
        return session_id, entry

    @asynccontextmanager
    async def authorized(request: Request):
        origin = f"{request.url.scheme}://{request.url.netloc}"
        if request.headers.getlist("origin") != [origin]:
            raise HTTPException(403, "Запрос должен быть отправлен с этой страницы.")
        expire_sessions()
        session_id = request.cookies.get(_COOKIE, "")
        entry = sessions.get(session_id)
        csrf = request.headers.getlist("x-csrf-token")
        if entry is None or len(csrf) != 1 or not compare_digest(entry.csrf.encode(), csrf[0].encode()):
            raise HTTPException(403, "Сессия изменилась или истекла. Обновите страницу.")
        body = await _read_object(request)
        async with entry.lock:
            if sessions.get(session_id) is not entry or monotonic() - entry.last_seen > _SESSION_TTL:
                raise HTTPException(403, "Сессия изменилась или истекла. Обновите страницу.")
            try:
                yield session_id, entry, body
            finally:
                entry.last_seen = monotonic()

    def rotated(request: Request, session_id: str, entry: _BrowserSession, result: dict):
        response = JSONResponse({**result, "csrf": entry.csrf, "session_changed": True})
        _set_session_cookie(response, session_id, request)
        return response

    @app.get("/", name="home")
    async def home(request: Request):
        try:
            courses = await run_in_threadpool(service.catalog)
            catalog_unavailable = False
        except Exception:
            courses = []
            catalog_unavailable = True
        expire_sessions()
        session_id = request.cookies.get(_COOKIE, "")
        entry = sessions.get(session_id)
        created = entry is None
        if created:
            session_id, entry = new_session()
        entry.last_seen = monotonic()
        response = templates.TemplateResponse(request=request, name="index.html", context={
            "csrf": entry.csrf, "courses": courses, "catalog_unavailable": catalog_unavailable,
        })
        if created:
            _set_session_cookie(response, session_id, request)
        return response

    @app.get("/sources/{document}", name="source")
    def source(request: Request, document: str, section: str = ""):
        if document not in _DOCS:
            raise HTTPException(404, "Документ не найден.")
        try:
            markdown = (Path(app.state.docs_dir) / document).read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            raise HTTPException(404, "Документ недоступен.") from None
        parts = re.split(r"(?m)^#{1,6} ([^\n]+)\n", markdown)
        sections = list(zip(parts[1::2], parts[2::2]))
        if section:
            def slug(title):
                return "-".join(re.findall(r"[^\W_]+", title.casefold().replace("ё", "е")))

            chosen = [(title, text) for title, text in sections if section == slug(title)]
            sections = chosen or sections
        return templates.TemplateResponse(request=request, name="source.html", context={
            "document": document, "sections": sections,
        })

    @app.post("/session/identify")
    async def identify(request: Request):
        async with authorized(request) as (old_id, _, body):
            email = _text_field(body, "email", 254)
            session_id, entry = new_session(replace=old_id)
            result = await _call(entry.core.identify, email)
            return rotated(request, session_id, entry, result)

    @app.post("/session/reset")
    async def reset(request: Request):
        async with authorized(request) as (old_id, _, body):
            if body:
                raise HTTPException(422, "Ожидается пустой объект JSON.")
            session_id, entry = new_session(replace=old_id)
            return rotated(request, session_id, entry, _result("reset", "Покупатель и история сброшены."))

    @app.post("/chat")
    async def chat(request: Request):
        async with authorized(request) as (_, entry, body):
            return await _call(entry.core.chat, _text_field(body, "text", 2000))

    @app.post("/approvals/{approval_id}")
    async def decide(request: Request, approval_id: str):
        async with authorized(request) as (_, entry, body):
            decision = _text_field(body, "decision", 7)
            if decision not in {"confirm", "reject"} or not 1 <= len(approval_id) <= 128:
                raise HTTPException(422, "Выберите подтверждение или отказ.")
            return await _call(entry.core.decide, approval_id, decision)

    return app
