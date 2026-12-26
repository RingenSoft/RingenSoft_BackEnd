"""
Servicio de corrientes oceánicas superficiales — Open-Meteo Marine API.

Provee componentes u (este-oeste) y v (norte-sur) en m/s.
"""
import math
import logging
import httpx
from cache.redis_cache import cache_get, cache_set, make_key, TTL_OCEAN

logger = logging.getLogger(__name__)

MARINE_URL = "https://marine-api.open-meteo.com/v1/marine"


async def obtener_corrientes(puntos: list[tuple[float, float]]) -> dict:
    """
    Corriente superficial de varios puntos en una sola petición.
    Retorna {(lat, lon): {"u": m/s hacia el este, "v": m/s hacia el norte}}.
    Los puntos sin dato se omiten: el optimizador los trata como corriente nula.
    """
    corrientes: dict = {}
    pendientes = []
    for lat, lon in puntos:
        cached = cache_get(make_key("corriente", lat, lon, "open-meteo"))
        if cached:
            corrientes[(lat, lon)] = cached
        else:
            pendientes.append((lat, lon))
    if not pendientes:
        return corrientes

    params = {
        "latitude":  ",".join(str(lat) for lat, _ in pendientes),
        "longitude": ",".join(str(lon) for _, lon in pendientes),
        "current":   "ocean_current_velocity,ocean_current_direction",
    }
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            resp = await client.get(MARINE_URL, params=params)
            resp.raise_for_status()
            data = resp.json()
        # Con un solo punto la API devuelve un objeto en vez de una lista
        zonas = data if isinstance(data, list) else [data]
        for (lat, lon), zona in zip(pendientes, zonas):
            actual = zona.get("current", {})
            vel_kmh   = actual.get("ocean_current_velocity")
            direccion = actual.get("ocean_current_direction")
            if vel_kmh is None or direccion is None:
                continue
            # direccion = hacia dónde fluye la corriente (0° norte, 90° este)
            vel_ms = vel_kmh / 3.6
            rad    = math.radians(direccion)
            corriente = {"u": round(vel_ms * math.sin(rad), 4), "v": round(vel_ms * math.cos(rad), 4)}
            corrientes[(lat, lon)] = corriente
            cache_set(make_key("corriente", lat, lon, "open-meteo"), corriente, TTL_OCEAN)
    except Exception as exc:
        # Las corrientes son opcionales: no bloquean la ruta, pero el fallo queda registrado
        logger.warning("Corrientes no disponibles: %s", exc)
    return corrientes


def ajustar_velocidad_por_corriente(
    vel_kmh: float,
    lat1: float, lon1: float,
    lat2: float, lon2: float,
    u: float, v: float,
) -> float:
    """
    Calcula la velocidad efectiva del barco considerando la corriente marina.
    - Si la corriente va a favor del rumbo, el barco llega más rápido (ahorra combustible).
    - Si va en contra, consume más y tarda más.
    Retorna la velocidad efectiva sobre el fondo (SOG) en km/h.
    """
    # Rumbo del tramo (radianes)
    dlat = lat2 - lat1
    dlon = lon2 - lon1
    bearing = math.atan2(dlon, dlat)  # referencia norte = 0

    # Proyección de la corriente sobre el rumbo del barco
    # u → este-oeste, v → norte-sur
    corriente_proyectada_ms = u * math.sin(bearing) + v * math.cos(bearing)
    corriente_proyectada_kmh = corriente_proyectada_ms * 3.6

    vel_efectiva = vel_kmh + corriente_proyectada_kmh
    return max(1.0, vel_efectiva)   # mínimo 1 km/h
