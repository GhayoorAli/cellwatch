"""Alembic environment. The connection is passed in by cellwatch.db.admin.migrate()."""

from alembic import context

from cellwatch.db.models import Base

connection = context.config.attributes["connection"]
context.configure(connection=connection, target_metadata=Base.metadata)
with context.begin_transaction():
    context.run_migrations()
