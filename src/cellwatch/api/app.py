"""The web application. It connects as cw_api, which can only see the current tenant."""

import logging
import os
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import sessionmaker
from starlette.exceptions import HTTPException as StarletteHTTPException

from cellwatch.api.auth import LoginThrottle, SessionSigner
from cellwatch.api.deps import LoginRequired
from cellwatch.api.routes import alerts, session, settings, sites
from cellwatch.api.views import templates
from cellwatch.db.admin import sqlalchemy_url
from cellwatch.logs import setup_logging

logger = logging.getLogger("api")

SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'; form-action 'self'; "
    "base-uri 'none'; object-src 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
}


@dataclass(frozen=True)
class Settings:
    database_url: str
    session_secret: str
    cookie_secure: bool = True

    @classmethod
    def from_environment(cls) -> "Settings":
        secret = os.environ["CW_SESSION_SECRET"]
        if len(secret) < 32:
            raise SystemExit("CW_SESSION_SECRET needs at least 32 characters")
        return cls(
            database_url=os.environ["CW_API_DATABASE_URL"],
            session_secret=secret,
            cookie_secure=os.environ.get("CW_COOKIE_SECURE", "true").lower() != "false",
        )


def _error_response(request: Request, status: int, message: str) -> Response:
    if request.url.path.startswith("/api/"):
        return JSONResponse({"detail": message}, status)
    if request.headers.get("HX-Request"):
        return templates.TemplateResponse(
            request, "_error.html", {"message": message}, status_code=status
        )
    return templates.TemplateResponse(
        request, "error.html", {"status": status, "message": message}, status_code=status
    )


def _add_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(LoginRequired)
    async def login_required(request: Request, _: LoginRequired) -> Response:
        if request.url.path.startswith("/api/"):
            return JSONResponse({"detail": "Login required."}, 401)
        if request.headers.get("HX-Request"):
            return Response(status_code=401, headers={"HX-Redirect": "/login?expired=1"})
        return RedirectResponse("/login?expired=1", 303)

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, error: HTTPException) -> Response:
        return _error_response(request, error.status_code, str(error.detail))

    @app.exception_handler(RequestValidationError)
    async def invalid(request: Request, error: RequestValidationError) -> Response:
        first = error.errors()[0]
        # An ID that is not a number names no object.
        if first["loc"][0] == "path":
            return _error_response(request, 404, "Not found.")
        return _error_response(request, 422, f"{first['loc'][-1]}: {first['msg']}")


def _add_health(app: FastAPI) -> None:
    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz")
    def readyz() -> Response:
        try:
            with app.state.sessions.begin() as db:
                db.execute(text("SELECT 1"))
        except SQLAlchemyError:
            return JSONResponse({"status": "database unavailable"}, 503)
        return JSONResponse({"status": "ready"})

    @app.get("/")
    def root() -> Response:
        return RedirectResponse("/sites", 303)


def create_app(settings_: Settings | None = None) -> FastAPI:
    config = settings_ or Settings.from_environment()
    engine = create_engine(sqlalchemy_url(config.database_url), pool_pre_ping=True)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        setup_logging(os.environ.get("CW_LOG_LEVEL", "INFO"))
        yield
        engine.dispose()

    # The interactive API documentation would load scripts from a CDN. It is not needed here.
    app = FastAPI(title="CellWatch", docs_url=None, redoc_url=None, openapi_url=None,
                  lifespan=lifespan)  # fmt: skip
    app.state.settings = config
    app.state.sessions = sessionmaker(engine, expire_on_commit=False)
    app.state.signer = SessionSigner(config.session_secret)
    app.state.throttle = LoginThrottle()
    app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static")
    for module in (session, sites, alerts, settings):
        app.include_router(module.router)
    _add_error_handlers(app)
    _add_health(app)

    @app.middleware("http")
    async def headers(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        response = await call_next(request)
        response.headers.update(SECURITY_HEADERS)
        if not request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    return app
