from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession
from sqlalchemy.orm import sessionmaker, declarative_base
from dotenv import load_dotenv
import os
import time
from fastapi.requests import HTTPConnection
from sqlalchemy import event
from sqlalchemy.exc import DisconnectionError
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

engine = create_async_engine(_url, echo=False, connect_args=_connect_args)

# Las consultas GET no necesitan transacción: sin BEGIN ni ROLLBACK son dos viajes menos a la base
engine_lectura = engine.execution_options(isolation_level="AUTOCOMMIT")

SEGUNDOS_SIN_COMPROBAR = 30


# Las bases gratuitas cierran conexiones inactivas. pool_pre_ping lo comprobaría en cada
# petición (tres viajes); aquí solo se comprueba la conexión que lleva un rato sin usarse.
@event.listens_for(engine.sync_engine, "connect")
@event.listens_for(engine.sync_engine, "checkin")
def _anotar_uso(_conexion, registro):
    registro.info["ultimo_uso"] = time.monotonic()


@event.listens_for(engine.sync_engine, "checkout")
def _comprobar_conexion(conexion, registro, _proxy):
    if time.monotonic() - registro.info["ultimo_uso"] < SEGUNDOS_SIN_COMPROBAR:
        return
    try:
        engine.dialect.do_ping(conexion)
    except Exception as exc:
        raise DisconnectionError() from exc   # el pool abre otra y reintenta


AsyncSessionLocal = sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autocommit=False,
    autoflush=False,
)

Base = declarative_base()

async def get_db(peticion: HTTPConnection):
    lectura = peticion.scope.get("method") == "GET"
    async with AsyncSessionLocal(bind=engine_lectura if lectura else engine) as session:
        try:
            yield session
        finally:
            await session.close()