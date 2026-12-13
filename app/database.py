import os
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import declarative_base
from sqlalchemy.pool import NullPool

from .config import settings


def _normalize_async_database_url(raw_url: str) -> str:
    """Ensure Postgres URLs (e.g., Neon defaults) work cleanly with asyncpg."""
    url = raw_url.strip()
    if url.startswith("postgres://"):
        url = "postgresql+asyncpg://" + url[len("postgres://") :]
    elif url.startswith("postgresql://"):
        url = "postgresql+asyncpg://" + url[len("postgresql://") :]

    if url.startswith("postgresql+asyncpg://"):
        parts = urlsplit(url)
        query_items = parse_qsl(parts.query, keep_blank_values=True)
        has_ssl = any(k == "ssl" for k, _ in query_items)
        filtered: list[tuple[str, str]] = []
        for k, v in query_items:
            if k == "channel_binding":
                continue
            if k == "sslmode":
                if not has_ssl:
                    ssl_val = "disable" if v == "disable" else "require"
                    filtered.append(("ssl", ssl_val))
                    has_ssl = True
                continue
            filtered.append((k, v))
        url = urlunsplit(parts._replace(query=urlencode(filtered)))
    return url


_database_url = _normalize_async_database_url(settings.DATABASE_URL)
_engine_kwargs: dict = {"echo": False}
if os.getenv("VERCEL") and not _database_url.startswith("sqlite"):
    _engine_kwargs["poolclass"] = NullPool
else:
    _engine_kwargs["pool_pre_ping"] = True
    _engine_kwargs["pool_recycle"] = 300

engine = create_async_engine(_database_url, **_engine_kwargs)
AsyncSessionLocal = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

Base = declarative_base()

async def get_db():
    async with AsyncSessionLocal() as session:
        yield session
