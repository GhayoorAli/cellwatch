"""Alert list, alert page and lifecycle."""

from datetime import timedelta
from typing import Annotated

from fastapi import APIRouter, Form, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from sqlalchemy import select

from cellwatch.api import queries
from cellwatch.api.deps import Csrf, Ctx
from cellwatch.api.routes.sites import SITE_ID_MAX
from cellwatch.api.views import templates
from cellwatch.db.models import Alert, AlertEvent, Site

router = APIRouter()

CHART_MARGIN = timedelta(minutes=45)
ALLOWED_FROM = {"acknowledged": ("open",), "resolved": ("open", "acknowledged")}


def load_alert(ctx: Ctx, alert_id: int, *, lock: bool = False) -> Alert:
    query = select(Alert).where(Alert.id == alert_id)
    if lock:
        query = query.with_for_update()
    alert = ctx.db.scalar(query) if 0 < alert_id <= SITE_ID_MAX else None
    if alert is None:
        raise HTTPException(404, "Alert not found.")
    return alert


@router.get("/alerts")
def alert_list(request: Request, ctx: Ctx, show: str = "unresolved") -> Response:
    rows = queries.list_alerts(ctx.db, unresolved_only=show != "all")
    return templates.TemplateResponse(
        request, "alerts.html", ctx.template(alerts=rows, show_all=show == "all")
    )


@router.get("/alerts/{alert_id}")
def alert_page(request: Request, ctx: Ctx, alert_id: int) -> Response:
    alert = load_alert(ctx, alert_id)
    end = max(alert.opened_at, alert.cleared_at or alert.opened_at)
    values = ctx.template(
        alert=alert,
        site=ctx.db.get_one(Site, alert.site_id),
        history=queries.alert_history(ctx.db, alert_id),
        chart_from=(alert.opened_at - CHART_MARGIN).isoformat(),
        chart_to=(min(end, alert.opened_at + timedelta(hours=24)) + CHART_MARGIN).isoformat(),
        opened_epoch=int(alert.opened_at.timestamp()),
    )
    return templates.TemplateResponse(request, "alert.html", values)


def _change_state(ctx: Ctx, alert_id: int, new_state: str, comment: str) -> Response:
    alert = load_alert(ctx, alert_id, lock=True)
    if alert.state not in ALLOWED_FROM[new_state]:
        raise HTTPException(409, f"This alert is already {alert.state}.")
    ctx.db.add(
        AlertEvent(alert_id=alert.id, user_id=ctx.user.id, old_state=alert.state,
                   new_state=new_state, comment=comment.strip())
    )  # fmt: skip
    alert.state = new_state
    return RedirectResponse(f"/alerts/{alert_id}", 303)


Comment = Annotated[str, Form(max_length=2000)]


@router.post("/alerts/{alert_id}/acknowledge", dependencies=[Csrf])
def acknowledge(ctx: Ctx, alert_id: int, comment: Comment = "") -> Response:
    return _change_state(ctx, alert_id, "acknowledged", comment)


@router.post("/alerts/{alert_id}/resolve", dependencies=[Csrf])
def resolve(ctx: Ctx, alert_id: int, comment: Comment = "") -> Response:
    return _change_state(ctx, alert_id, "resolved", comment)
