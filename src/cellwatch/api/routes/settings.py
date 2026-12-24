"""Settings for managers: sites, users and the webhook. Thresholds are on the site page."""

from typing import Annotated

from fastapi import APIRouter, Form, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from sqlalchemy import insert, select, update
from sqlalchemy.exc import IntegrityError

from cellwatch.api.auth import MIN_PASSWORD_LENGTH, hash_password
from cellwatch.api.deps import Csrf, ManagerCtx
from cellwatch.api.routes.sites import SITE_ID_MAX
from cellwatch.api.views import templates
from cellwatch.db.models import Site, Tenant, User
from cellwatch.ingest.webhook import WebhookError, parse_url, resolve_public

router = APIRouter(prefix="/settings")
Name = Annotated[str, Form(min_length=1, max_length=120)]


@router.get("")
def settings_page(request: Request, ctx: ManagerCtx) -> Response:
    values = ctx.template(
        users=ctx.db.scalars(select(User).order_by(User.email)).all(),
        sites=ctx.db.scalars(select(Site).order_by(Site.name)).all(),
        min_password=MIN_PASSWORD_LENGTH,
    )
    return templates.TemplateResponse(request, "settings.html", values)


@router.post("/sites", dependencies=[Csrf])
def add_site(ctx: ManagerCtx, name: Name, city: Name) -> Response:
    ctx.db.execute(
        insert(Site).inline().values(tenant_id=ctx.tenant.id, name=name.strip(), city=city.strip())
    )
    return RedirectResponse("/settings", 303)


@router.post("/users", dependencies=[Csrf])
def add_user(
    ctx: ManagerCtx,
    email: Annotated[str, Form(pattern=r"^[^@\s:|]+@[^@\s:|]+$", max_length=320)],
    password: Annotated[str, Form(max_length=1024)],
    role: Annotated[str, Form(pattern="^(technician|manager)$")],
) -> Response:
    if len(password) < MIN_PASSWORD_LENGTH:
        raise HTTPException(422, f"The password needs at least {MIN_PASSWORD_LENGTH} characters.")
    values = {"tenant_id": ctx.tenant.id, "email": email.lower(), "role": role,
              "password_hash": hash_password(password)}  # fmt: skip
    try:
        with ctx.db.begin_nested():
            ctx.db.execute(insert(User).inline().values(values))
    except IntegrityError as error:
        raise HTTPException(409, "This email address cannot be used.") from error
    return RedirectResponse("/settings", 303)


@router.post("/users/{user_id}/active", dependencies=[Csrf])
def set_active(ctx: ManagerCtx, user_id: int, active: Annotated[bool, Form()]) -> Response:
    if user_id == ctx.user.id:
        raise HTTPException(409, "You cannot deactivate yourself.")
    if not 0 < user_id <= SITE_ID_MAX or ctx.db.get(User, user_id) is None:
        raise HTTPException(404, "User not found.")
    ctx.db.execute(update(User).where(User.id == user_id).values(active=active))
    return RedirectResponse("/settings", 303)


@router.post("/webhook", dependencies=[Csrf])
def set_webhook(ctx: ManagerCtx, url: Annotated[str, Form(max_length=2000)] = "") -> Response:
    url = url.strip()
    if url:
        try:
            host, port, _ = parse_url(url)
            resolve_public(host, port)
        except WebhookError as error:
            raise HTTPException(422, f"Webhook: {error}.") from error
    ctx.db.execute(update(Tenant).where(Tenant.id == ctx.tenant.id).values(webhook_url=url or None))
    return RedirectResponse("/settings", 303)
