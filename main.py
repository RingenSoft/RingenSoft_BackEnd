import asyncio
import os
import logging
from contextlib import asynccontextmanager
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from api.routes_v2 import limiter, router as router_v2
from database import engine, Base
from services.ais_service import bucle_ais
from services.avisos_service import bucle_avisos
from services.ocean_service import precargar_mapas
import models
import sqlalchemy

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s — %(message)s",
)

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup y shutdown de la aplicación."""
    # — Startup —
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        # Migraciones inline: columnas/índices nuevos (idempotentes con IF NOT EXISTS)
        migraciones = [
            "ALTER TABLE usuarios ADD COLUMN IF NOT EXISTS zona_habitual VARCHAR(20)",
            "ALTER TABLE usuarios ADD COLUMN IF NOT EXISTS tipo_pescador VARCHAR(50)",
            "ALTER TABLE usuarios ADD COLUMN IF NOT EXISTS anos_experiencia INTEGER",
            "ALTER TABLE usuarios ADD COLUMN IF NOT EXISTS licencia_pesca VARCHAR(100)",
            "ALTER TABLE usuarios ADD COLUMN IF NOT EXISTS telefono VARCHAR(20)",
            "ALTER TABLE usuarios ADD COLUMN IF NOT EXISTS onboarding_completo BOOLEAN DEFAULT FALSE",
            "ALTER TABLE avistamientos ADD COLUMN IF NOT EXISTS foto_url VARCHAR(500)",
            "ALTER TABLE bitacora_capturas ADD COLUMN IF NOT EXISTS notas VARCHAR(500)",
            "ALTER TABLE usuarios ADD COLUMN IF NOT EXISTS contacto_emergencia VARCHAR(20)",
            "ALTER TABLE historial_rutas ADD COLUMN IF NOT EXISTS id_usuario INTEGER REFERENCES usuarios(id_usuario)",
            "ALTER TABLE usuarios ADD COLUMN IF NOT EXISTS avisos_whatsapp BOOLEAN DEFAULT FALSE",
            "ALTER TABLE usuarios ADD COLUMN IF NOT EXISTS ultimo_aviso DATE",
            "ALTER TABLE bitacora_capturas ADD COLUMN IF NOT EXISTS id_ruta INTEGER "
            "REFERENCES historial_rutas(id_ruta) ON DELETE SET NULL",
            "CREATE UNIQUE INDEX IF NOT EXISTS ux_bitacora_ruta ON bitacora_capturas (id_ruta)",
            # Rutas antiguas: el dueño es el de la embarcación
            "UPDATE historial_rutas h SET id_usuario = e.owner_id FROM embarcaciones e "
            "WHERE h.id_usuario IS NULL AND h.id_embarcacion = e.id_embarcacion",
            # Índices para queries frecuentes
            "CREATE INDEX IF NOT EXISTS ix_historial_rutas_id_usuario ON historial_rutas (id_usuario)",
            "CREATE INDEX IF NOT EXISTS idx_historial_usuario ON historial_rutas (id_embarcacion)",
            "CREATE INDEX IF NOT EXISTS idx_historial_fecha ON historial_rutas (fecha_calculo DESC)",
            "CREATE INDEX IF NOT EXISTS idx_avistamientos_fecha ON avistamientos (fecha DESC)",
            "CREATE INDEX IF NOT EXISTS idx_mensajes_fecha ON mensajes_comunidad (fecha DESC)",
            "CREATE INDEX IF NOT EXISTS idx_bitacora_usuario ON bitacora_capturas (id_usuario)",
            "CREATE INDEX IF NOT EXISTS idx_bitacora_fecha ON bitacora_capturas (fecha DESC)",
        ]
        for sql in migraciones:
            try:
                await conn.execute(sqlalchemy.text(sql))
            except Exception:
                pass  # Columna/índice ya existe — continuar
    logger.info("FishRoute Pro API iniciada correctamente")
    # En segundo plano: no retrasan el arranque
    tareas = [asyncio.create_task(t()) for t in (precargar_mapas, bucle_avisos, bucle_ais)]
    yield
    # — Shutdown —
    for tarea in tareas:
        tarea.cancel()
    await engine.dispose()
    logger.info("FishRoute Pro API detenida")


app = FastAPI(title="FishRoute Pro API", version="2.0.0", lifespan=lifespan)
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)


@app.exception_handler(sqlalchemy.exc.DBAPIError)
async def error_de_base(request: Request, exc: sqlalchemy.exc.DBAPIError):
    """Un dato que la base no admite (número enorme, carácter nulo) es un 422, no un fallo del servidor."""
    estado = getattr(exc.orig, "sqlstate", None) or ""
    if estado.startswith("22") or "DataError" in str(exc.orig):
        return JSONResponse({"detail": "Hay datos no válidos"}, status_code=422)
    logger.error("Error de base de datos en %s %s", request.method, request.url.path, exc_info=exc)
    return JSONResponse({"detail": "Error interno del servidor"}, status_code=500)


# CORS dinámico — en producción usa solo el dominio de Vercel
_raw_origins = os.getenv("ALLOWED_ORIGINS", "http://localhost:4200")
allowed_origins = [o.strip() for o in _raw_origins.split(",") if o.strip()]

app.add_middleware(GZipMiddleware, minimum_size=500)
app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
)

app.include_router(router_v2)

@app.get("/")
async def root():
    return {"status": "FishRoute Pro API v2 funcionando"}


@app.get("/salud")
async def salud():
    """Consulta mínima a la base: confirma que responde y evita que Supabase la pause por falta de uso."""
    try:
        async with engine.connect() as conn:
            await conn.execute(sqlalchemy.text("SELECT 1"))
    except Exception:
        logger.exception("La base de datos no responde")
        raise HTTPException(status_code=503, detail="La base de datos no responde")
    return {"base_de_datos": "ok"}
