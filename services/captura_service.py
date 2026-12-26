"""
Captura esperada de una salida completa, siempre con su origen.

Orden: viajes del propio usuario → modelo entrenado (si está validado) → descargas reales de 2024
(solo anchoveta industrial). Si nada aplica no se inventa un número: se devuelve SIN_DATOS.
"""
import json
import statistics
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models import BitacoraCapturas, Embarcacion, HistorialRuta, Usuario
from services import ml_service
from services.vedas_service import ARTESANAL_MAX_M3, LAT_NORTE_CENTRO

MIN_VIAJES = 3
_DESCARGAS = json.loads(
    (Path(__file__).parent.parent / "datos" / "descargas_anchoveta_2024.json").read_text(encoding="utf-8")
)

SIN_DATOS = {
    "tm": None, "min": None, "max": None, "origen": "SIN_DATOS",
    "detalle": f"Registra al menos {MIN_VIAJES} regresos con esta especie y la calculamos con tus propios viajes.",
}


def _rango(minimo: float, medio: float, maximo: float, bodega: float, origen: str, detalle: str) -> dict:
    minimo, medio, maximo = (round(min(v, bodega), 1) for v in (minimo, medio, maximo))
    return {"tm": medio, "min": minimo, "max": maximo, "origen": origen, "detalle": detalle}


def desde_viajes(capturas_tm: list[float], bodega: float) -> dict | None:
    if len(capturas_tm) < MIN_VIAJES:
        return None
    p25, p50, p75 = statistics.quantiles(capturas_tm, n=4, method="inclusive")
    return _rango(p25, p50, p75, bodega, "TUS_VIAJES", f"Según tus últimos {len(capturas_tm)} regresos con esta especie.")


def desde_descargas(especie: str, puerto: dict, bodega: float, casco: str | None) -> dict | None:
    """El archivo de PRODUCE es de flota industrial: no sirve para barcos artesanales ni otras especies."""
    if especie != "ANCHOVETA" or bodega <= ARTESANAL_MAX_M3:
        return None
    zona = "NORTE_CENTRO" if puerto["lat"] >= LAT_NORTE_CENTRO else "SUR"
    del_puerto = puerto["id"] in _DESCARGAS
    grupo = _DESCARGAS[puerto["id"] if del_puerto else zona]
    d = grupo.get((casco or "").upper()) or grupo["TODOS"]
    lugar = puerto["nombre"] if del_puerto else ("la zona norte-centro" if zona == "NORTE_CENTRO" else "la zona sur")
    return _rango(d["p25"], d["p50"], d["p75"], bodega, "DESCARGAS_2024",
                  f"Según {d['n']} descargas industriales reales de 2024 en {lugar} (PRODUCE).")


async def _capturas_propias(db: AsyncSession, usuario: Usuario, especie: str) -> list[float]:
    rutas = await db.execute(
        select(HistorialRuta.captura_real_tm).where(
            HistorialRuta.id_usuario == usuario.id_usuario,
            HistorialRuta.especie_objetivo == especie,
            HistorialRuta.captura_real_tm.isnot(None),
        ).order_by(HistorialRuta.fecha_calculo.desc()).limit(20)
    )
    # Las entradas ligadas a una ruta ya están contadas arriba
    sueltas = await db.execute(
        select(BitacoraCapturas.kilos).where(
            BitacoraCapturas.id_usuario == usuario.id_usuario,
            BitacoraCapturas.especie == especie,
            BitacoraCapturas.id_ruta.is_(None),
        ).order_by(BitacoraCapturas.fecha.desc()).limit(20)
    )
    return [*rutas.scalars(), *(kg / 1000 for kg in sueltas.scalars())]


async def estimar_captura(
    db: AsyncSession, usuario: Usuario | None, especie: str, puerto: dict, bodega: float,
    id_embarcacion: str | None = None, rasgos: dict | None = None,
) -> dict:
    if usuario:
        propia = desde_viajes(await _capturas_propias(db, usuario, especie), bodega)
        if propia:
            return propia
    prediccion = ml_service.predecir_captura({**(rasgos or {}), "especie": especie})
    if prediccion is not None:
        return _rango(prediccion, prediccion, prediccion, bodega, "MODELO",
                      "Según el modelo entrenado con los regresos de los usuarios.")
    barco = await db.get(Embarcacion, id_embarcacion) if id_embarcacion else None
    return desde_descargas(especie, puerto, bodega, barco.material_casco if barco else None) or SIN_DATOS
