import hashlib
import json
import logging
import os
import time

import redis

logger = logging.getLogger(__name__)

_client = None
_redis_unavailable = False  # evita reconectar en cada llamada cuando Redis no está disponible

# Respaldo en memoria cuando no hay Redis (se pierde al reiniciar): clave -> (vence, json)
_memoria: dict[str, tuple[float, str]] = {}
_MEMORIA_MAX = 2000


def get_redis():
    """Cliente Redis según REDIS_URL, o None si no está configurado o no responde."""
    global _client, _redis_unavailable
    if _redis_unavailable:
        return None
    if _client is None:
        url = os.getenv("REDIS_URL", "").strip()
        if not url:
            _redis_unavailable = True
            return None
        try:
            cliente = redis.Redis.from_url(
                url, decode_responses=True, socket_connect_timeout=1, socket_timeout=2
            )
            cliente.ping()
            _client = cliente
        except Exception as exc:
            logger.warning("Redis no disponible (%s): se usa caché en memoria", type(exc).__name__)
            _redis_unavailable = True  # no volver a intentar hasta restart
    return _client


def cache_get(key: str):
    """Obtiene valor del cache. Retorna None si no existe o venció."""
    r = get_redis()
    if r is None:
        vence, val = _memoria.get(key, (0.0, None))
        return json.loads(val) if val and vence > time.monotonic() else None
    try:
        val = r.get(key)
        return json.loads(val) if val else None
    except Exception:
        return None


def cache_set(key: str, value: dict, ttl_segundos: int = 1800):
    """Guarda valor en cache con tiempo de expiración."""
    r = get_redis()
    try:
        if r is not None:
            r.setex(key, ttl_segundos, json.dumps(value))
            return
        ahora = time.monotonic()
        if len(_memoria) >= _MEMORIA_MAX:
            for k in [k for k, (vence, _) in _memoria.items() if vence <= ahora]:
                del _memoria[k]
            if len(_memoria) >= _MEMORIA_MAX:
                _memoria.clear()
        _memoria[key] = (ahora + ttl_segundos, json.dumps(value))
    except Exception:
        pass


def make_key(prefijo: str, lat: float, lon: float, extra: str = "") -> str:
    """Genera clave de cache basada en coordenadas redondeadas a 0.5 grados."""
    lat_r = round(lat * 2) / 2
    lon_r = round(lon * 2) / 2
    raw = f"{prefijo}:{lat_r}:{lon_r}:{extra}"
    return hashlib.md5(raw.encode()).hexdigest()[:16]


# TTLs por tipo de dato
TTL_CLIMA   = 60 * 60       # 1 hora  — clima cambia lento
TTL_OCEAN   = 60 * 30       # 30 min  — SST y clorofila
TTL_SCORE   = 60 * 30       # 30 min  — FishScore
