"""Login and logout."""

import logging
from typing import Annotated

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import text

from cellwatch.api.auth import (
    SESSION_COOKIE,
    SESSION_SECONDS,
    Session,
    new_csrf,
    password_tag,
    verify_password,
)
from cellwatch.api.deps import Csrf, get_session
from cellwatch.api.views import templates
from cellwatch.logs import log

router = APIRouter()
logger = logging.getLogger("api.session")


def set_session(request: Request, response: Response, session: Session) -> None:
    response.set_cookie(
        SESSION_COOKIE, request.app.state.signer.dump(session), max_age=SESSION_SECONDS,
        httponly=True, samesite="lax", secure=request.app.state.settings.cookie_secure,
    )  # fmt: skip


def _login_page(request: Request, error: str = "", status: int = 200) -> Response:
    # The login form also needs a CSRF token, or an attacker could log a victim into
    # the attacker's account.
    session = Session(csrf=new_csrf())
    response = templates.TemplateResponse(
        request, "login.html", {"csrf": session.csrf, "error": error}, status_code=status
    )
    set_session(request, response, session)
    return response


@router.get("/login")
def login_form(
    request: Request, session: Annotated[Session | None, Depends(get_session)]
) -> Response:
    if session and session.user_id is not None and "expired" not in request.query_params:
        return RedirectResponse("/sites", 303)
    return _login_page(request)


@router.post("/login", dependencies=[Csrf])
def login(
    request: Request,
    email: Annotated[str, Form(max_length=320)],
    password: Annotated[str, Form(max_length=1024)],
) -> Response:
    email = email.strip().lower()
    throttle = request.app.state.throttle
    key = f"{request.client.host if request.client else ''}|{email}"
    if throttle.blocked(key):
        return _login_page(request, "Too many attempts. Wait five minutes and try again.", 429)
    with request.app.state.sessions.begin() as db:
        row = db.execute(text("SELECT * FROM auth_lookup(:email)"), {"email": email}).one_or_none()
    if not verify_password(row.password_hash if row else None, password) or row is None:
        throttle.failed(key)
        log(logger, logging.WARNING, "login_failed")
        return _login_page(request, "The email address or password is not correct.", 401)
    throttle.succeeded(key)
    response = RedirectResponse("/sites", 303)
    # A new CSRF token, so that nothing from before the login stays valid.
    session = Session(new_csrf(), row.id, row.tenant_id, password_tag(row.password_hash))
    set_session(request, response, session)
    return response


@router.post("/logout", dependencies=[Csrf])
def logout(request: Request) -> Response:
    response = RedirectResponse("/login", 303)
    response.delete_cookie(SESSION_COOKIE)
    return response
