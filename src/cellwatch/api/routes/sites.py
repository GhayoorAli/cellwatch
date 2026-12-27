"""Site list, site page, chart data and thresholds."""

from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import AwareDatetime, ValidationError
from sqlalchemy.dialects.postgresql import insert

from cellwatch.alerts.rules import RULES, SiteParams
from cellwatch.api import cells as cell_summary
from cellwatch.api import queries
from cellwatch.api.deps import Csrf, Ctx, ManagerCtx
from cellwatch.api.views import templates
from cellwatch.db.models import Threshold

router = APIRouter()

SITE_ID_MAX = 2**31 - 1
MAX_RANGE = timedelta(days=366)


def load_site(ctx: Ctx, site_id: int) -> queries.SiteView:
    """404 for a missing site and for another tenant's site: the answer must not differ."""
    if not 0 < site_id <= SITE_ID_MAX:
        raise HTTPException(404, "Site not found.")
    site = queries.get_site(ctx.db, site_id, datetime.now(UTC))
    if site is None:
        raise HTTPException(404, "Site not found.")
    return site


@router.get("/sites")
def site_list(request: Request, ctx: Ctx) -> Response:
    sites = queries.list_sites(ctx.db, datetime.now(UTC))
    return templates.TemplateResponse(request, "sites.html", ctx.template(sites=sites))


def summarise_cells(
    ctx: Ctx, site: queries.SiteView, params: SiteParams
) -> cell_summary.CellSummary | None:
    """The last rest is only read when it can change the sentence: one cell is out, under load."""
    rest = None
    if cell_summary.find_outlier(site.cell_mv) and cell_summary.under_load(site.current_a, params):
        rest = queries.last_rest(ctx.db, site, params.a1.max_current_a)
    return cell_summary.summarise(site.cell_mv, site.current_a, params, rest)


@router.get("/sites/{site_id}")
def site_page(request: Request, ctx: Ctx, site_id: int) -> Response:
    site = load_site(ctx, site_id)
    thresholds = queries.site_thresholds(ctx.db, site_id)
    values = ctx.template(
        site=site,
        thresholds=thresholds,
        summary=summarise_cells(ctx, site, thresholds),
        temperature=queries.latest_temperature(ctx.db, site_id),
        alerts=queries.list_alerts(ctx.db, site_id=site_id, limit=50),
    )
    return templates.TemplateResponse(request, "site.html", values)


@router.get("/api/sites/{site_id}/cells")
def cells(
    ctx: Ctx,
    site_id: int,
    start: Annotated[AwareDatetime | None, Query(alias="from")] = None,
    end: Annotated[AwareDatetime | None, Query(alias="to")] = None,
) -> dict[str, Any]:
    load_site(ctx, site_id)
    end = end or datetime.now(UTC)
    start = start or end - timedelta(hours=24)
    if not timedelta(0) < end - start <= MAX_RANGE:
        raise HTTPException(422, "'from' must be before 'to', at most 366 days apart.")
    params = queries.site_thresholds(ctx.db, site_id)
    return {
        "from": int(start.timestamp()),
        "to": int(end.timestamp()),
        "limit_mv": params.a1.limit_mv,
        # For the sentences of the hover card: what counts as far apart, and as resting.
        "strong_mv": params.a2.limit_mv,
        "rest_a": params.a1.max_current_a,
        "temp_limit_c": params.a4.limit_c,
        **asdict(queries.chart(ctx.db, site_id, start, end)),
    }


def _parse_thresholds(form: dict[str, str]) -> dict[str, dict[str, Any]]:
    """Fields are named ``A1.limit_mv``. Every rule is checked by its own model."""
    raw: dict[str, dict[str, str]] = {}
    for name, value in form.items():
        code, dot, key = name.partition(".")
        if not dot:
            continue
        if code not in RULES:
            raise HTTPException(422, f"Unknown rule {code}.")
        raw.setdefault(code, {})[key] = value
    try:
        return {c: RULES[c].model.model_validate(values).model_dump() for c, values in raw.items()}
    except ValidationError as error:
        first = error.errors()[0]
        where = ".".join(map(str, first["loc"]))
        raise HTTPException(422, f"{where or 'Threshold'}: {first['msg']}") from error


@router.put("/sites/{site_id}/thresholds", dependencies=[Csrf])
async def put_thresholds(request: Request, ctx: ManagerCtx, site_id: int) -> Response:
    load_site(ctx, site_id)
    form = {k: v for k, v in (await request.form()).items() if isinstance(v, str)}
    values = _parse_thresholds(form)
    if not values:
        raise HTTPException(422, "No threshold was sent.")
    for code, params in values.items():
        statement = insert(Threshold).values(site_id=site_id, rule=code, params=params)
        ctx.db.execute(
            statement.on_conflict_do_update(
                index_elements=["site_id", "rule"], set_={"params": params}
            )
        )
    message = {"message": "Thresholds saved. They apply to new data."}
    return templates.TemplateResponse(request, "_saved.html", message)
