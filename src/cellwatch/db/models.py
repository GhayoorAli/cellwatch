"""Relational tables. Hypertables, views, roles and policies are SQL, see policies.sql."""

from datetime import date, datetime
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    LargeBinary,
    MetaData,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, TIMESTAMP
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

EMPTY_JSON = text("'{}'::jsonb")


class Base(DeclarativeBase):
    metadata = MetaData(
        naming_convention={
            "ix": "ix_%(table_name)s_%(column_0_name)s",
            "uq": "uq_%(table_name)s_%(column_0_name)s",
            "ck": "ck_%(table_name)s_%(constraint_name)s",
            "fk": "fk_%(table_name)s_%(column_0_name)s",
            "pk": "pk_%(table_name)s",
        }
    )
    type_annotation_map = {  # noqa: RUF012
        str: Text,
        datetime: TIMESTAMP(timezone=True),
        dict[str, Any]: JSONB,
    }


class Tenant(Base):
    __tablename__ = "tenants"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(unique=True)
    webhook_url: Mapped[str | None]


class User(Base):
    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint("role IN ('technician', 'manager')", name="role"),
        CheckConstraint("email = lower(email)", name="email_lower"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id"), index=True)
    email: Mapped[str] = mapped_column(unique=True)
    password_hash: Mapped[str]
    role: Mapped[str]
    active: Mapped[bool] = mapped_column(server_default=text("true"))


class Site(Base):
    __tablename__ = "sites"
    # The composite key lets other tables prove that site and tenant belong together.
    __table_args__ = (UniqueConstraint("id", "tenant_id"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id"), index=True)
    name: Mapped[str]
    city: Mapped[str]
    commissioned_on: Mapped[date | None]


class Device(Base):
    __tablename__ = "devices"
    __table_args__ = (
        ForeignKeyConstraint(["site_id", "tenant_id"], ["sites.id", "sites.tenant_id"]),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[int] = mapped_column(index=True)
    site_id: Mapped[int] = mapped_column(unique=True)
    mqtt_username: Mapped[str] = mapped_column(unique=True)
    last_seen_at: Mapped[datetime | None]
    health: Mapped[dict[str, Any]] = mapped_column(server_default=EMPTY_JSON)
    counters: Mapped[dict[str, Any]] = mapped_column(server_default=EMPTY_JSON)


class Threshold(Base):
    __tablename__ = "thresholds"
    site_id: Mapped[int] = mapped_column(ForeignKey("sites.id"), primary_key=True)
    rule: Mapped[str] = mapped_column(primary_key=True)
    params: Mapped[dict[str, Any]]


class Alert(Base):
    __tablename__ = "alerts"
    __table_args__ = (
        ForeignKeyConstraint(["site_id", "tenant_id"], ["sites.id", "sites.tenant_id"]),
        CheckConstraint("state IN ('open', 'acknowledged', 'resolved')", name="state"),
        CheckConstraint("severity IN ('warning', 'critical')", name="severity"),
        # NULLS NOT DISTINCT: rules without a cell are also limited to one unresolved alert.
        Index(
            "uq_alerts_unresolved", "site_id", "rule", "cell", unique=True,
            postgresql_where=text("state <> 'resolved'"), postgresql_nulls_not_distinct=True,
        ),
        Index("ix_alerts_site_opened", "site_id", "opened_at"),
    )  # fmt: skip
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[int] = mapped_column(index=True)
    site_id: Mapped[int]
    rule: Mapped[str]
    cell: Mapped[int | None]
    severity: Mapped[str]
    state: Mapped[str] = mapped_column(server_default=text("'open'"))
    opened_at: Mapped[datetime]
    cleared_at: Mapped[datetime | None]
    peak_mv: Mapped[int | None]
    params: Mapped[dict[str, Any]]


class AlertEvent(Base):
    __tablename__ = "alert_events"
    id: Mapped[int] = mapped_column(primary_key=True)
    alert_id: Mapped[int] = mapped_column(ForeignKey("alerts.id"), index=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    old_state: Mapped[str | None]
    new_state: Mapped[str]
    comment: Mapped[str] = mapped_column(server_default=text("''"))
    at: Mapped[datetime] = mapped_column(server_default=func.now())


class RejectedBatch(Base):
    __tablename__ = "rejected_batches"
    id: Mapped[int] = mapped_column(primary_key=True)
    device_id: Mapped[int] = mapped_column(ForeignKey("devices.id"), index=True)
    received_at: Mapped[datetime] = mapped_column(server_default=func.now())
    reason: Mapped[str]
    payload: Mapped[bytes] = mapped_column(LargeBinary)


class AlertState(Base):
    """Timers of the alert engine, saved with the frames they were computed from."""

    __tablename__ = "alert_state"
    device_id: Mapped[int] = mapped_column(ForeignKey("devices.id"), primary_key=True)
    state: Mapped[dict[str, Any]]
