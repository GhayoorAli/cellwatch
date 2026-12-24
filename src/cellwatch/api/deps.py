"""Request dependencies: session, CSRF check, and a database transaction bound to one tenant."""

from collections.abc import Iterator
from dataclasses import dataclass
from typing import Annotated, Any

from fastapi import Depends, Form, Header, HTTPException, Request
from sqlalchemy import text
from sqlalchemy.orm import Session as DbSession

from cellwatch.api.auth import SESSION_COOKIE, Session, csrf_matches, password_tag
from cellwatch.db.models import Tenant, User


class LoginRequired(Exception):
    pass


def get_session(request: Request) -> Session | None:
    session: Session | None = request.app.state.signer.load(request.cookies.get(SESSION_COOKIE))
    return session


@dataclass(frozen=True)
class Context:
    db: DbSession
    user: User
    tenant: Tenant
    csrf: str

    @property
    def is_manager(self) -> bool:
        return self.user.role == "manager"

    def template(self, **values: Any) -> dict[str, Any]:
        return {"user": self.user, "tenant": self.tenant, "csrf": self.csrf,
                "is_manager": self.is_manager, **values}  # fmt: skip


def tenant_context(
    request: Request, session: Annotated[Session | None, Depends(get_session)]
) -> Iterator[Context]:
    """One transaction per request. The tenant setting is local to it, so a pooled connection
    can never carry a tenant into the next request."""
    if session is None or session.user_id is None:
        raise LoginRequired
    with request.app.state.sessions.begin() as db:
        db.execute(
            text("SELECT set_config('app.tenant_id', :id, true)"), {"id": str(session.tenant_id)}
        )
        user = db.get(User, session.user_id)
        tenant = db.get(Tenant, session.tenant_id)
        if (
            user is None
            or tenant is None
            or not user.active
            or password_tag(user.password_hash) != session.tag
        ):
            raise LoginRequired
        yield Context(db, user, tenant, session.csrf)


Ctx = Annotated[Context, Depends(tenant_context, scope="function")]


def manager_context(ctx: Ctx) -> Context:
    if not ctx.is_manager:
        raise HTTPException(403, "Only managers can change settings.")
    return ctx


ManagerCtx = Annotated[Context, Depends(manager_context, scope="function")]


def check_csrf(
    session: Annotated[Session | None, Depends(get_session)],
    x_csrf_token: Annotated[str | None, Header()] = None,
    csrf_token: Annotated[str | None, Form()] = None,
) -> None:
    if session is None:
        raise LoginRequired
    if not csrf_matches(session, x_csrf_token or csrf_token):
        raise HTTPException(403, "The form has expired. Reload the page and try again.")


Csrf = Depends(check_csrf)
