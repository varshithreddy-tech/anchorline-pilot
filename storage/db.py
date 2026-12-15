import os
from contextlib import contextmanager
from pathlib import Path

from core import config as _config  # noqa: F401  (loads .env for local runs)
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

_engine = None
_Session = None


def _url() -> str:
    url = os.environ.get("DATABASE_URL", "").strip()
    if not url:
        return "sqlite:///" + str(Path(__file__).resolve().parent.parent / "local_dev.db")
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://"):]
    if url.startswith("postgresql://"):
        url = "postgresql+psycopg2://" + url[len("postgresql://"):]
    return url


def engine():
    global _engine, _Session
    if _engine is None:
        url = _url()
        kw = {"poolclass": NullPool} if url.startswith("postgresql") else {}  # serverless: no pooling
        _engine = create_engine(url, future=True, **kw)
        _Session = sessionmaker(_engine, expire_on_commit=False, future=True)
    return _engine


def reset_engine():
    global _engine, _Session
    if _engine is not None:
        _engine.dispose()
    _engine = None
    _Session = None


def init_db():
    from storage.migrations import migrate
    migrate(engine())


@contextmanager
def session():
    engine()
    s = _Session()
    try:
        yield s
        s.commit()
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()


def kv_get(s, key, default=None):
    from storage.models import KV
    row = s.get(KV, key)
    return row.value if row else default


def kv_set(s, key, value):
    from storage.models import KV, now
    row = s.get(KV, key)
    if row:
        row.value = value
        row.updated_at = now()
    else:
        s.add(KV(key=key, value=value))
    s.flush()
