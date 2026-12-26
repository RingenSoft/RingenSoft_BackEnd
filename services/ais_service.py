"""
Barcos cercanos en vivo con aisstream.io (gratis, en beta, sin garantía de servicio).
Se activa con AISSTREAM_API_KEY; la clave nunca sale del servidor.
"""
import asyncio
import json
import logging
import os
import time

import websockets

from services.fish_grid import PUERTOS_PERU, filtrar_por_radio

logger = logging.getLogger(__name__)

URL = os.getenv("AISSTREAM_URL", "wss://stream.aisstream.io/v0/stream")
_CLAVE = os.getenv("AISSTREAM_API_KEY", "")
MAR_PERUANO = [[-19.0, -85.0], [-3.0, -70.0]]
VIGENCIA_S = 30 * 60
TIPOS = ("PositionReport", "StandardClassBPositionReport")

_barcos: dict[int, dict] = {}
_estado = {"conectado": False, "mensajes": 0, "desde": None}


def ais_disponible() -> bool:
    return bool(_CLAVE)


def procesar(mensaje: dict) -> None:
    tipo = mensaje.get("MessageType")
    if tipo not in TIPOS:
        return
    meta, datos = mensaje.get("MetaData", {}), mensaje["Message"][tipo]
    lat, lon, mmsi = datos.get("Latitude"), datos.get("Longitude"), meta.get("MMSI")
    if mmsi is None or lat is None or lon is None:
        return
    rumbo, velocidad = datos.get("TrueHeading"), datos.get("Sog")
    if rumbo is None or rumbo >= 360:   # 511 = no disponible
        rumbo = datos.get("Cog")
    _estado["mensajes"] += 1
    _barcos[mmsi] = {
        "mmsi": mmsi, "nombre": (meta.get("ShipName") or "").strip() or f"MMSI {mmsi}",
        "lat": lat, "lon": lon, "visto": time.time(),
        "velocidad": velocidad if velocidad is not None and velocidad < 102 else None,
        "rumbo": rumbo if rumbo is not None and rumbo < 360 else None,
    }


def _vigentes() -> list[dict]:
    limite = time.time() - VIGENCIA_S
    for mmsi in [m for m, b in _barcos.items() if b["visto"] < limite]:
        del _barcos[mmsi]
    return list(_barcos.values())


def cercanos(lat: float, lon: float, radio_km: float) -> list[dict]:
    ahora = time.time()
    return [
        {**{k: v for k, v in b.items() if k != "visto"}, "hace_min": round((ahora - b["visto"]) / 60)}
        for b in filtrar_por_radio(_vigentes(), lat, lon, radio_km)
    ]


def cobertura() -> dict:
    """Cuántos barcos se reciben cerca de cada puerto: sirve para medir si aisstream cubre el Perú."""
    barcos = _vigentes()
    return {
        "disponible": ais_disponible(), **_estado, "barcos": len(barcos),
        "por_puerto": {p["id"]: len(filtrar_por_radio(barcos, p["lat"], p["lon"], 80)) for p in PUERTOS_PERU},
    }


async def bucle_ais() -> None:
    espera = 5
    while ais_disponible():
        try:
            async with websockets.connect(URL, open_timeout=15) as ws:
                await ws.send(json.dumps({
                    "APIKey": _CLAVE, "BoundingBoxes": [MAR_PERUANO], "FilterMessageTypes": list(TIPOS),
                }))
                _estado.update(conectado=True, desde=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
                async for crudo in ws:
                    try:
                        mensaje = json.loads(crudo)
                        if "error" in mensaje:
                            logger.warning("aisstream rechazó la conexión: %s", str(mensaje["error"])[:100])
                            espera = 600   # clave inválida: no insistir
                            break
                        procesar(mensaje)
                        espera = 5
                    except (ValueError, KeyError, TypeError):
                        logger.debug("Mensaje AIS ilegible")
        except (OSError, websockets.WebSocketException, asyncio.TimeoutError) as exc:
            logger.warning("AIS desconectado: %s", type(exc).__name__)
        _estado["conectado"] = False
        await asyncio.sleep(espera)
        espera = min(espera * 2, 600)
