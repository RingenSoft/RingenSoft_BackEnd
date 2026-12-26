import asyncio
import httpx
from datetime import datetime, timedelta, timezone

# Open-Meteo Marine API — sin API key, completamente gratuita
MARINE_URL = "https://marine-api.open-meteo.com/v1/marine"
WEATHER_URL = "https://api.open-meteo.com/v1/forecast"


async def _get(client: httpx.AsyncClient, url: str, params: dict) -> httpx.Response:
    """GET con un reintento: Open-Meteo a veces deja colgada una conexión suelta."""
    try:
        resp = await client.get(url, params=params)
    except httpx.TransportError:
        resp = await client.get(url, params=params)
    resp.raise_for_status()
    return resp


def _condiciones_fallback(lat: float, lon: float, error: str) -> dict:
    """
    Respuesta cuando no hay datos de clima. Sin datos NO se puede afirmar que
    navegar sea seguro, así que se bloquea en vez de asumir mar en calma.
    """
    return {
        "latitud": lat, "longitud": lon,
        "timestamp": datetime.now().isoformat(),
        "mar": {"altura_olas_m": None, "periodo_olas_s": None, "direccion_olas": None},
        "viento": {"velocidad_kmh": None, "rafagas_kmh": None, "direccion_grados": None},
        "alerta": _calcular_alerta(None, None),
        "navegacion_segura": False,
        "datos_disponibles": False,
        "advertencia": f"Clima no disponible ({error}) — no se puede confirmar que sea seguro navegar",
        "_from_cache": False,
    }


async def obtener_condiciones_mar(lat: float, lon: float) -> dict:
    from cache.redis_cache import cache_get, cache_set, make_key, TTL_CLIMA

    key = make_key("clima", lat, lon)
    cached = cache_get(key)
    if cached:
        cached["_from_cache"] = True
        return cached

    params_mar = {
        "latitude": lat, "longitude": lon,
        "current": ["wave_height", "wave_period", "wave_direction", "wind_wave_height"],
        "forecast_days": 1, "timezone": "America/Lima"
    }
    params_viento = {
        "latitude": lat, "longitude": lon,
        "current": ["wind_speed_10m", "wind_direction_10m", "wind_gusts_10m", "weather_code"],
        "forecast_days": 1, "timezone": "America/Lima"
    }

    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp_mar, resp_viento = await asyncio.gather(
                _get(client, MARINE_URL, params_mar),
                _get(client, WEATHER_URL, params_viento),
            )
            datos_mar    = resp_mar.json()
            datos_viento = resp_viento.json()
    except httpx.HTTPStatusError as e:
        return _condiciones_fallback(lat, lon, f"HTTP {e.response.status_code}")
    except (httpx.TimeoutException, httpx.ConnectError) as e:
        return _condiciones_fallback(lat, lon, "timeout/conexión")
    except Exception as e:
        return _condiciones_fallback(lat, lon, str(e)[:60])

    current_mar    = datos_mar.get("current", {})
    current_viento = datos_viento.get("current", {})
    altura_olas    = current_mar.get("wave_height")
    vel_viento     = current_viento.get("wind_speed_10m")
    if altura_olas is None or vel_viento is None:
        return _condiciones_fallback(lat, lon, "datos incompletos")
    rafagas        = current_viento.get("wind_gusts_10m") or 0
    alerta         = _calcular_alerta(altura_olas, vel_viento)

    resultado = {
        "latitud": lat, "longitud": lon,
        "timestamp": datetime.now().isoformat(),
        "mar": {
            "altura_olas_m":  round(altura_olas, 2),
            "periodo_olas_s": round(current_mar.get("wave_period") or 0, 1),
            "direccion_olas": round(current_mar.get("wave_direction") or 0, 0),
        },
        "viento": {
            "velocidad_kmh":    round(vel_viento, 1),
            "rafagas_kmh":      round(rafagas, 1),
            "direccion_grados": round(current_viento.get("wind_direction_10m") or 0, 0),
        },
        "alerta": alerta,
        "navegacion_segura": alerta["nivel"] in ("VERDE", "AMARILLO"),
        "datos_disponibles": True,
        "_from_cache": False,
    }
    cache_set(key, resultado, TTL_CLIMA)
    return resultado

async def obtener_pronostico_48h(lat: float, lon: float) -> dict:
    """
    Pronóstico horario de olas y viento para las próximas 48 horas.
    Incluye recomendación de mejor ventana para salir al mar.
    """
    from cache.redis_cache import cache_get, cache_set, make_key
    TTL_PRONOSTICO = 3600  # 1 hora

    key = make_key("pronostico48h", lat, lon)
    cached = cache_get(key)
    if cached:
        return cached

    params_mar = {
        "latitude": lat, "longitude": lon,
        "hourly": ["wave_height", "wave_period"],
        "forecast_days": 2, "timezone": "America/Lima"
    }
    params_viento = {
        "latitude": lat, "longitude": lon,
        "hourly": ["wind_speed_10m", "wind_gusts_10m"],
        "forecast_days": 2, "timezone": "America/Lima"
    }

    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp_mar, resp_viento = await asyncio.gather(
                _get(client, MARINE_URL, params_mar),
                _get(client, WEATHER_URL, params_viento),
            )
            d_mar    = resp_mar.json().get("hourly", {})
            d_viento = resp_viento.json().get("hourly", {})
    except (httpx.HTTPStatusError, httpx.TimeoutException, httpx.ConnectError, Exception):
        return {
            "lat": lat, "lon": lon,
            "horas": [],
            "mejor_ventana_salida": None,
            "resumen": "Pronóstico no disponible — API Open-Meteo sin respuesta",
            "datos_disponibles": False,
        }

    tiempos  = d_mar.get("time", [])
    olas     = d_mar.get("wave_height", [])
    periodo  = d_mar.get("wave_period", [])
    viento   = d_viento.get("wind_speed_10m", [])
    rafagas  = d_viento.get("wind_gusts_10m", [])

    horas = []
    mejor_ventana = None
    # Hora de Lima (UTC-5 todo el año): no recomendar salidas que ya pasaron
    ahora = (datetime.now(timezone.utc) - timedelta(hours=5)).strftime("%Y-%m-%dT%H:00")

    for i, t in enumerate(tiempos[:48]):
        h_olas   = olas[i]   if i < len(olas)    else None
        h_viento = viento[i] if i < len(viento)  else None
        h_rafaga = rafagas[i] if i < len(rafagas) else None
        h_periodo = periodo[i] if i < len(periodo) else None
        alerta   = _calcular_alerta(h_olas, h_viento)

        horas.append({
            "hora":       t,
            "olas_m":     _redondear(h_olas, 2),
            "periodo_s":  _redondear(h_periodo, 1),
            "viento_kmh": _redondear(h_viento, 1),
            "rafagas_kmh": _redondear(h_rafaga, 1),
            "nivel":      alerta["nivel"],
            "color":      alerta["color"],
        })

        # Detectar primera ventana VERDE de al menos 6h consecutivas
        if mejor_ventana is None and t >= ahora and alerta["nivel"] == "VERDE":
            ventana_verde = sum(
                1 for j in range(i, min(i + 6, len(tiempos)))
                if _calcular_alerta(
                    olas[j] if j < len(olas) else None,
                    viento[j] if j < len(viento) else None
                )["nivel"] == "VERDE"
            )
            if ventana_verde >= 6:
                mejor_ventana = t

    resultado = {
        "lat": lat, "lon": lon,
        "horas": horas,
        "mejor_ventana_salida": mejor_ventana,
        "resumen": (
            f"Mejor momento para salir: {mejor_ventana}"
            if mejor_ventana else "Sin ventana favorable en las próximas 48h"
        )
    }
    cache_set(key, resultado, TTL_PRONOSTICO)
    return resultado


def _redondear(valor: float | None, decimales: int) -> float | None:
    return None if valor is None else round(valor, decimales)


def _calcular_alerta(altura_olas: float | None, vel_viento: float | None) -> dict:
    """Semáforo de seguridad para navegación."""
    if altura_olas is None or vel_viento is None:
        return {
            "nivel": "SIN_DATOS",
            "mensaje": "Sin datos de clima — no se puede confirmar que sea seguro salir",
            "color": "#6B7280"
        }
    if altura_olas >= 3.0 or vel_viento >= 60:
        return {
            "nivel": "ROJO",
            "mensaje": "Condiciones peligrosas — no salir al mar",
            "color": "#E24B4A"
        }
    elif altura_olas >= 1.5 or vel_viento >= 40:
        return {
            "nivel": "AMARILLO",
            "mensaje": "Condiciones moderadas — navegar con precaución",
            "color": "#EF9F27"
        }
    else:
        return {
            "nivel": "VERDE",
            "mensaje": "Condiciones favorables para la pesca",
            "color": "#1D9E75"
        }
