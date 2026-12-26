from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession
from sqlalchemy.orm import sessionmaker, declarative_base
from dotenv import load_dotenv
import os
from sqlalchemy.engine import make_url

load_dotenv()

DATABASE_URL = os.getenv(
    "DATABASE_URL",
    "postgresql+asyncpg://postgres:root@localhost:5432/fishroute_db"
)


def _preparar_url(url: str):
    """
    Acepta la URL como la entregan Render o Neon (postgres://...?sslmode=require):
    pone el driver asyncpg y pasa el SSL como argumento, que es como asyncpg lo admite.
    """
    u = make_url(url)
    if u.drivername in ("postgres", "postgresql"):
        u = u.set(drivername="postgresql+asyncpg")
    ssl = u.query.get("sslmode") or u.query.get("ssl")
    u = u.difference_update_query(["sslmode", "ssl", "channel_binding"])
    return u, ({"ssl": ssl} if ssl else {})


_url, _connect_args = _preparar_url(DATABASE_URL)

# pool_pre_ping: las bases gratuitas cierran conexiones inactivas
engine = create_async_engine(_url, echo=False, pool_pre_ping=True, connect_args=_connect_args)

AsyncSessionLocal = sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autocommit=False,
    autoflush=False,
)

Base = declarative_base()

async def get_db():
    async with AsyncSessionLocal() as session:
        try:
            yield session
        finally:
            await session.close()