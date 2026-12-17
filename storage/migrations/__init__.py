"""Tiny migration runner: ordered steps recorded in schema_migrations. Step 1 creates all tables;
later steps add columns with `ALTER TABLE ... ADD COLUMN IF NOT EXISTS`."""
from sqlalchemy import text

from storage.models import Base


def _m001(engine):
    Base.metadata.create_all(engine)


MIGRATIONS = [(1, "create all tables", _m001), (2, "llm_failures table", _m001), (3, "feedback table", _m001)]  # create_all only adds missing tables


def migrate(engine):
    with engine.begin() as c:
        c.execute(text("CREATE TABLE IF NOT EXISTS schema_migrations (version INTEGER PRIMARY KEY, name TEXT)"))
        done = {r[0] for r in c.execute(text("SELECT version FROM schema_migrations"))}
    for version, name, fn in MIGRATIONS:
        if version in done:
            continue
        fn(engine)
        with engine.begin() as c:
            c.execute(text("INSERT INTO schema_migrations (version, name) VALUES (:v, :n)"), {"v": version, "n": name})
