"""Initial schema: tables, hypertables, roles and tenant isolation."""

from pathlib import Path

from alembic import op

from cellwatch.db.models import Base

revision = "0001"
down_revision = None

SQL_DIR = Path(__file__).parents[2]


def _run(name: str) -> None:
    # The driver connection, so that SQL text with colons and percent signs stays untouched.
    connection = op.get_bind().connection.driver_connection
    assert connection is not None
    connection.execute((SQL_DIR / name).read_text())


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS timescaledb")
    Base.metadata.create_all(op.get_bind())
    _run("telemetry.sql")
    _run("policies.sql")


def downgrade() -> None:
    raise NotImplementedError("restore a backup instead of downgrading the first schema")
