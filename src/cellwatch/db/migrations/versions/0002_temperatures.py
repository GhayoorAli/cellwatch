"""Temperature as chart data: one row per temperature frame."""

from pathlib import Path

from alembic import op

from cellwatch.ingest.temperatures import backfill

revision = "0002"
down_revision = "0001"

SQL_DIR = Path(__file__).parents[2]


def upgrade() -> None:
    # The driver connection, so that SQL text with colons and percent signs stays untouched.
    connection = op.get_bind().connection.driver_connection
    assert connection is not None
    connection.execute((SQL_DIR / "temperatures.sql").read_text())
    backfill(connection)


def downgrade() -> None:
    op.execute("DROP VIEW temp_samples_v")
    op.execute("DROP TABLE temp_samples")
