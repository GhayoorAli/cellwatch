"""Read queries. No query filters by tenant: row security in the database does that."""

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from math import ceil
from typing import Any

from sqlalchemy import case, select, text
from sqlalchemy.orm import Session

from cellwatch.alerts.rules import SiteParams, site_params
from cellwatch.api.cells import RestSample
from cellwatch.db.models import Alert, AlertEvent, Site, Threshold, User

MAX_POINTS = 2000
DELAYED_AFTER = timedelta(minutes=5)
# Further back, a resting pack says little about today's cell, and the search would get slow.
REST_LOOKBACK = timedelta(hours=24)

SITE_SQL = """
SELECT s.id, s.name, s.city, s.commissioned_on, d.id AS device_id, d.mqtt_username,
       d.last_seen_at, d.health, d.counters, latest.*,
       coalesce(a.unresolved, 0) AS unresolved, coalesce(a.critical, 0) AS critical,
       coalesce(a.silent, false) AS silent
FROM sites s
LEFT JOIN devices d ON d.site_id = s.id
LEFT JOIN LATERAL (
  SELECT ts, cell_mv, delta_mv, min_cell, max_cell, current_a, soc, complete, clock_suspect
  FROM cell_samples_v v WHERE v.device_id = d.id ORDER BY ts DESC LIMIT 1
) latest ON true
LEFT JOIN LATERAL (
  SELECT count(*) AS unresolved, count(*) FILTER (WHERE severity = 'critical') AS critical,
         bool_or(rule = 'A6') AS silent
  FROM alerts WHERE site_id = s.id AND state <> 'resolved'
) a ON true
"""


@dataclass(frozen=True)
class SiteView:
    id: int
    name: str
    city: str
    device: str | None
    last_seen_at: datetime | None
    health: dict[str, Any]
    counters: dict[str, Any]
    ts: datetime | None
    cell_mv: list[int | None]
    delta_mv: int | None
    min_cell: int | None
    max_cell: int | None
    current_a: float | None
    soc: int | None
    complete: bool
    clock_suspect: bool
    unresolved: int
    critical: int
    silent: bool
    delayed: bool

    @property
    def status(self) -> str:
        if self.critical:
            return "critical"
        if self.last_seen_at is None:
            return "waiting"
        if self.silent:
            return "silent"
        if self.unresolved:
            return "warning"
        return "delayed" if self.delayed else "ok"

    @property
    def rank(self) -> int:
        return ("critical", "warning", "silent", "delayed", "waiting", "ok").index(self.status)

    @property
    def dropped_frames(self) -> int:
        return sum(self.counters.get("dropped_by_stream", {}).values())


def _site_view(row: Any, now: datetime) -> SiteView:
    return SiteView(
        id=row.id, name=row.name, city=row.city, device=row.mqtt_username,
        last_seen_at=row.last_seen_at, health=row.health or {}, counters=row.counters or {},
        ts=row.ts, cell_mv=row.cell_mv or [], delta_mv=row.delta_mv, min_cell=row.min_cell,
        max_cell=row.max_cell, current_a=row.current_a, soc=row.soc, complete=bool(row.complete),
        clock_suspect=bool(row.clock_suspect), unresolved=row.unresolved, critical=row.critical,
        silent=row.silent, delayed=row.ts is not None and now - row.ts > DELAYED_AFTER,
    )  # fmt: skip


def list_sites(db: Session, now: datetime) -> list[SiteView]:
    views = [_site_view(row, now) for row in db.execute(text(SITE_SQL))]
    return sorted(views, key=lambda s: (s.rank, s.name))


def get_site(db: Session, site_id: int, now: datetime) -> SiteView | None:
    row = db.execute(text(SITE_SQL + "WHERE s.id = :id"), {"id": site_id}).one_or_none()
    return _site_view(row, now) if row else None


REST_SQL = """
SELECT v.ts, v.cell_mv FROM cell_samples_v v
WHERE v.device_id IN (SELECT id FROM devices WHERE site_id = :site)
  AND v.ts <= :until AND v.ts > :since AND v.complete AND abs(v.current_a) < :rest_below
ORDER BY v.ts DESC LIMIT 1
"""


def last_rest(db: Session, site: SiteView, rest_below_a: float) -> RestSample | None:
    """The newest complete sample without current, at most REST_LOOKBACK before the live one."""
    if site.ts is None:
        return None
    values = {"site": site.id, "until": site.ts, "since": site.ts - REST_LOOKBACK,
              "rest_below": rest_below_a}  # fmt: skip
    row = db.execute(text(REST_SQL), values).one_or_none()
    return RestSample(row.ts, row.cell_mv) if row else None


def site_thresholds(db: Session, site_id: int) -> SiteParams:
    rows = db.scalars(select(Threshold).where(Threshold.site_id == site_id))
    return site_params({row.rule: row.params for row in rows})


@dataclass(frozen=True)
class AlertRow:
    alert: Alert
    site_name: str


def list_alerts(
    db: Session, *, site_id: int | None = None, unresolved_only: bool = False, limit: int = 200
) -> list[AlertRow]:
    query = select(Alert, Site.name).join(Site, Site.id == Alert.site_id)
    if site_id is not None:
        query = query.where(Alert.site_id == site_id)
    if unresolved_only:
        query = query.where(Alert.state != "resolved")
    query = query.order_by(
        case((Alert.state == "resolved", 1), else_=0),
        case((Alert.severity == "critical", 0), else_=1),
        Alert.opened_at.desc(),
    ).limit(limit)
    return [AlertRow(alert, name) for alert, name in db.execute(query)]


def alert_history(db: Session, alert_id: int) -> list[tuple[AlertEvent, str | None]]:
    query = (
        select(AlertEvent, User.email)
        .outerjoin(User, User.id == AlertEvent.user_id)
        .where(AlertEvent.alert_id == alert_id)
        .order_by(AlertEvent.at, AlertEvent.id)
    )
    return [(event, email) for event, email in db.execute(query)]


@dataclass
class Chart:
    bucket_s: int
    t: list[int] = field(default_factory=list)
    delta_max: list[float | None] = field(default_factory=list)
    delta_avg: list[float | None] = field(default_factory=list)
    current: list[float | None] = field(default_factory=list)
    soc: list[float | None] = field(default_factory=list)
    temp: list[float | None] = field(default_factory=list)


def bucket_seconds(start: datetime, end: datetime) -> int:
    """The smallest bucket that keeps the chart within MAX_POINTS."""
    # One bucket less, because a range can touch a partial bucket at both ends.
    seconds = max(1, ceil((end - start).total_seconds() / (MAX_POINTS - 1)))
    return seconds if seconds < 60 else ceil(seconds / 60) * 60


SAMPLES_CHART_SQL = """
SELECT extract(epoch FROM time_bucket(make_interval(secs => :bucket), v.ts))::bigint AS epoch,
       max(v.delta_mv) FILTER (WHERE v.complete) AS delta_max,
       avg(v.delta_mv) FILTER (WHERE v.complete) AS delta_avg,
       avg(v.current_a) AS current, avg(v.soc) AS soc
FROM cell_samples_v v JOIN devices d ON d.id = v.device_id
WHERE d.site_id = :site AND v.ts >= :start AND v.ts < :end AND NOT v.clock_suspect
GROUP BY 1 ORDER BY 1
"""

# The average of averages is weighted equally per minute. That is exact enough for a chart.
# Data that arrives late is missing here until the next refresh, about a minute (decision 19).
MINUTES_CHART_SQL = """
SELECT extract(epoch FROM time_bucket(make_interval(secs => :bucket), v.minute))::bigint AS epoch,
       max(v.delta_max) AS delta_max, avg(v.delta_avg) AS delta_avg,
       avg(v.current_avg) AS current, avg(v.soc_avg) AS soc
FROM pack_minutes_v v JOIN devices d ON d.id = v.device_id
WHERE d.site_id = :site AND v.minute >= :start AND v.minute < :end
GROUP BY 1 ORDER BY 1
"""


# Temperature has no minute aggregate. A sensor reports every 5 s, so even 30 days of one site
# are few enough rows to group directly.
TEMP_CHART_SQL = """
SELECT extract(epoch FROM time_bucket(make_interval(secs => :bucket), v.ts))::bigint AS epoch,
       max(v.max_c) AS temp
FROM temp_samples_v v JOIN devices d ON d.id = v.device_id
WHERE d.site_id = :site AND v.ts >= :start AND v.ts < :end AND NOT v.clock_suspect
GROUP BY 1 ORDER BY 1
"""

LATEST_TEMP_SQL = """
SELECT v.ts, v.max_c, v.hottest, v.celsius FROM temp_samples_v v
WHERE v.device_id IN (SELECT id FROM devices WHERE site_id = :site) AND NOT v.clock_suspect
ORDER BY v.ts DESC LIMIT 1
"""


@dataclass(frozen=True)
class Temperature:
    ts: datetime
    max_c: float
    hottest: int  # sensor number, from 1
    celsius: list[float]


def latest_temperature(db: Session, site_id: int) -> Temperature | None:
    row = db.execute(text(LATEST_TEMP_SQL), {"site": site_id}).one_or_none()
    return Temperature(row.ts, row.max_c, row.hottest, list(row.celsius)) if row else None


def _rounded(value: Any) -> float | None:
    return None if value is None else round(float(value), 2)


def chart(db: Session, site_id: int, start: datetime, end: datetime) -> Chart:
    bucket_s = bucket_seconds(start, end)
    sql = SAMPLES_CHART_SQL if bucket_s < 60 else MINUTES_CHART_SQL
    values = {"bucket": bucket_s, "site": site_id, "start": start, "end": end}
    cells = {row.epoch: row for row in db.execute(text(sql), values)}
    temps = {row.epoch: row.temp for row in db.execute(text(TEMP_CHART_SQL), values)}
    result = Chart(bucket_s)
    # Both use the same buckets. A bucket can hold only one of the two kinds of measurement.
    for epoch in sorted(cells.keys() | temps.keys()):
        row = cells.get(epoch)
        result.t.append(epoch)
        result.delta_max.append(_rounded(row.delta_max) if row else None)
        result.delta_avg.append(_rounded(row.delta_avg) if row else None)
        result.current.append(_rounded(row.current) if row else None)
        result.soc.append(_rounded(row.soc) if row else None)
        result.temp.append(_rounded(temps.get(epoch)))
    return result
