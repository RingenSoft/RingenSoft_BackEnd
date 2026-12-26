"""Lógica de negocio sin red ni base de datos."""
import asyncio
import random

import httpx
import pytest

from database import _preparar_url
from services import ocean_service, weather_service
from services.fish_score import _score_clima
from services.route_optimizer import haversine_km, optimizar_ruta
from services.vessel_model import calcular_autonomia_real

PUERTO = {"nombre": "Chimbote", "lat": -9.07, "lon": -78.59}
BARCO = {"velocidad_promedio": 10, "consumo_hora": 20, "autonomia_horas": 60, "capacidad_bodega": 15}


def _cliente(responder):
    class Cliente:
        def __init__(self, *a, **k): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): pass
        async def get(self, url, params=None):
            return httpx.Response(200, json=responder(url), request=httpx.Request("GET", url))
    return Cliente


def _sin_red(url):
    raise httpx.ConnectError("sin red")


@pytest.mark.parametrize("responder", [
    _sin_red,
    lambda url: {"current": {"wave_height": None, "wind_speed_10m": 5}},
])
def test_sin_clima_no_se_declara_seguro(monkeypatch, responder):
    monkeypatch.setattr(weather_service.httpx, "AsyncClient", _cliente(responder))
    clima = asyncio.run(weather_service.obtener_condiciones_mar(-9, -78))
    assert clima["navegacion_segura"] is False
    assert clima["alerta"]["nivel"] == "SIN_DATOS"
    assert _score_clima(clima) == 0


@pytest.mark.parametrize("modo", ["equilibrado", "max_captura", "min_combustible"])
def test_metricas_coinciden_con_la_ruta_final(modo):
    rnd = random.Random(1)
    tanque = calcular_autonomia_real(BARCO, 1)["combustible_total_l"]
    for _ in range(60):
        zonas = [{"lat": -9 - rnd.random() * 3, "lon": -79 - rnd.random() * 2,
                  "fish_score": rnd.randint(20, 95)} for _ in range(7)]
        corrientes = {(z["lat"], z["lon"]): {"u": rnd.uniform(-.6, .6), "v": rnd.uniform(-.6, .6)}
                      for z in zonas}
        r = optimizar_ruta(PUERTO, zonas, BARCO, 1, "ANCHOVETA", modo=modo, corrientes=corrientes)
        nodos = r["ruta"]
        tramos = [haversine_km(a["lat"], a["lon"], b["lat"], b["lon"]) for a, b in zip(nodos, nodos[1:])]
        assert r["distancia_total_km"] == pytest.approx(sum(tramos), abs=.11)
        assert [n["distancia_desde_anterior_km"] for n in nodos[1:-1]] == tramos[:-1]
        assert r["combustible_usado_l"] <= tanque + .2


def test_mapa_satelital_una_descarga_y_relleno_de_huecos(monkeypatch):
    peticiones = []

    def responder(url):
        peticiones.append(url)
        if "last-8" in url:
            return {"table": {"rows": [["2026-01-01T00:00:00Z", 0, -9.0, -79.0, 9.0],
                                       ["2026-01-01T00:00:00Z", 0, -10.0, -80.0, 4.0]]}}
        return {"table": {"rows": [["2026-01-09T00:00:00Z", 0, -9.0, -79.0, 2.0],
                                   ["2026-01-09T00:00:00Z", 0, -10.0, -80.0, None]]}}

    monkeypatch.setattr(ocean_service.httpx, "AsyncClient", _cliente(responder))

    async def prueba():
        mapa = ocean_service._MapaSatelital("x", ["d?v|[(last)]|4", "d?v|[last-8]|4"], "NASA", ["r?v|[(last)]|4"], "NOAA")
        return await asyncio.gather(*[mapa.valor(*p, .2) for p in [(-9, -79), (-10, -80), (-15, -75)]])

    assert asyncio.run(prueba()) == [(2.0, "2026-01-09", "NASA"), (4.0, "2026-01-01", "NASA"), None]
    assert len(peticiones) == 2   # con el principal en pie no se toca el respaldo


def test_si_falla_el_satelite_principal_se_usa_el_respaldo(monkeypatch):
    def responder(url):
        if url.startswith(ocean_service.ERDDAP_BASE):
            raise ocean_service.httpx.ConnectError("caído")
        assert "(277.5)" in url and "(290.0)" in url   # este servidor usa longitudes 0-360
        return {"table": {"rows": [["2026-01-09T00:00:00Z", -9.0, 281.0, 293.15]]}}   # kelvin

    monkeypatch.setattr(ocean_service.httpx, "AsyncClient", _cliente(responder))
    mapa = ocean_service._MapaSatelital("x", ["d?v|[(last)]|4"], "NASA", ["r?v|[(last)]|4"], "NOAA",
                                        ocean_service.ERDDAP_OCEANWATCH)
    valor, fecha, fuente = asyncio.run(mapa.valor(-9, -79, .2))
    assert (round(valor, 2), fecha, fuente) == (20.0, "2026-01-09", "NOAA")


def test_el_puntaje_distingue_especies_en_agua_calida():
    puntos = {e: ocean_service.calcular_score_temperatura(27.0, e) for e in ocean_service.ESPECIES_VALIDAS}
    assert puntos["PERICO"] > 50 > puntos["BONITO"] > puntos["ANCHOVETA"] == 0
    assert ocean_service.calcular_score_temperatura(26.0, "PERICO") == 100


def test_cada_modo_cumple_lo_que_promete():
    import random
    azar = random.Random(7)
    for _ in range(15):
        zonas = [{"lat": -9 - azar.random() * 1.5, "lon": -80 + azar.random(), "fish_score": azar.uniform(30, 90)}
                 for _ in range(30)]
        r = {m: optimizar_ruta(PUERTO, zonas, BARCO, 1, "PERICO", modo=m)
             for m in ("equilibrado", "max_captura", "min_combustible")}
        completas = [x for x in r.values() if x["zonas_visitadas"] == max(y["zonas_visitadas"] for y in r.values())]
        assert r["min_combustible"]["combustible_usado_l"] == min(x["combustible_usado_l"] for x in completas)
        assert r["max_captura"]["fish_score_promedio"] == max(x["fish_score_promedio"] for x in completas)


def test_url_de_neon_y_render():
    url, args = _preparar_url("postgres://u:p@h/db?sslmode=require&channel_binding=require")
    assert url.render_as_string(hide_password=False) == "postgresql+asyncpg://u:p@h/db"
    assert args == {"ssl": "require"}


def test_clima_reintenta_una_conexion_colgada():
    import asyncio
    import httpx
    from services.weather_service import _get
    intentos = []

    def responder(req):
        intentos.append(req)
        if len(intentos) == 1:
            raise httpx.ConnectTimeout("colgada")
        return httpx.Response(200, json={})

    async def probar():
        async with httpx.AsyncClient(transport=httpx.MockTransport(responder)) as c:
            return await _get(c, "http://clima", {})

    assert asyncio.run(probar()).status_code == 200
    assert len(intentos) == 2


def test_la_ruta_no_se_cruza():
    from itertools import permutations
    from services.route_optimizer import _distancia_ruta, _or_opt
    puerto = {"lat": 0.0, "lon": 0.0}
    # Cuadrado visitado en zigzag: el óptimo es recorrer su contorno
    zonas = [{"lat": a, "lon": b} for a, b in [(1, 1), (2, 2), (1, 2), (2, 1), (3, 1), (3, 2)]]
    optima = min(_distancia_ruta(list(p), puerto) for p in permutations(zonas))
    assert _distancia_ruta(_or_opt(zonas, puerto), puerto) <= optima * 1.05
