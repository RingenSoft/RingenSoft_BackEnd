"""Temporadas, captura esperada, avisos y AIS: no necesitan base de datos ni internet."""
import asyncio
import json
import time
from datetime import date, timedelta

import pytest

from services import ais_service, avisos_service, captura_service, vedas_service
from services.fish_grid import get_puerto
from services.whatsapp_service import normalizar_numero

DIC = date(2026, 12, 26)
CHIMBOTE, ILO = -9.07, -17.64


@pytest.mark.parametrize("especie, fecha, lat, bodega, estado", [
    ("ANCHOVETA", DIC, CHIMBOTE, 200, "CERRADA"),              # industrial norte-centro
    ("ANCHOVETA", date(2027, 6, 1), CHIMBOTE, 200, "CERRADA"),  # hasta nueva resolución
    ("ANCHOVETA", DIC, ILO, 200, "CUOTA"),                     # industrial sur
    ("ANCHOVETA", DIC, CHIMBOTE, 15, "CUOTA"),                 # artesanal, consumo humano directo
    ("ANCHOVETA", DIC, CHIMBOTE, 32.6, "CUOTA"),
    ("ANCHOVETA", date(2027, 1, 5), CHIMBOTE, 15, "SIN_CONFIRMAR"),
    ("BONITO", date(2026, 11, 15), CHIMBOTE, 15, "CERRADA"),
    ("BONITO", DIC, CHIMBOTE, 15, "EXPLORATORIA"),
    ("POTA", DIC, CHIMBOTE, 8, "CUOTA"),
    ("POTA", DIC, CHIMBOTE, 20, "EXPLORATORIA"),
    ("POTA", date(2026, 10, 15), CHIMBOTE, 20, "CERRADA"),
    ("PERICO", date(2027, 6, 1), CHIMBOTE, 10, "CERRADA"),
    ("JUREL", DIC, CHIMBOTE, 200, "SIN_CONFIRMAR"),            # la norma es solo hasta 32.6 m³
])
def test_estado_depende_de_especie_fecha_zona_y_barco(especie, fecha, lat, bodega, estado):
    r = vedas_service.estado_pesca(especie, fecha, lat, bodega)
    assert (r["estado"], r["en_veda"]) == (estado, estado == "CERRADA")
    assert r["url"].startswith("https://")


def test_solo_se_quitan_las_zonas_cerradas():
    puntos = [{"lat": -15.9, "lon": -75}, {"lat": -16.1, "lon": -75}]
    assert vedas_service.zonas_permitidas(puntos, "ANCHOVETA", DIC, 200) == puntos[1:]
    assert vedas_service.zonas_permitidas(puntos, "ANCHOVETA", DIC, 15) == puntos


def test_descargas_industriales_no_se_aplican_a_barcos_chicos():
    puerto = get_puerto("CHIMBOTE")
    assert captura_service.desde_descargas("ANCHOVETA", puerto, 15, None) is None
    assert captura_service.desde_descargas("JUREL", puerto, 200, None) is None
    madera = captura_service.desde_descargas("ANCHOVETA", puerto, 500, "MADERA")
    acero = captura_service.desde_descargas("ANCHOVETA", puerto, 500, "ACERO")
    assert 0 < madera["min"] < madera["tm"] < madera["max"] and madera["tm"] < acero["tm"]
    assert captura_service.desde_descargas("ANCHOVETA", puerto, 40, "ACERO")["max"] <= 40   # tope: la bodega


def _horas(dia, niveles):
    return [{"hora": f"{dia}T{h:02d}:00", "nivel": n, "olas_m": 1.2, "viento_kmh": 14.0} for h, n in enumerate(niveles)]


def test_texto_del_aviso():
    dia = date(2026, 12, 27)
    texto = lambda niveles: avisos_service.redactar("Chimbote", dia, _horas(dia, niveles))
    A, V, R = "AMARILLO", "VERDE", "ROJO"
    assert "buen mar de 4 a. m. a 10 a. m. Olas" in texto([A] * 4 + [V] * 6 + [A] * 14)
    assert "buen mar todo el día" in texto([V] * 24)
    assert "de 9 p. m. a 12 a. m." in texto([A] * 21 + [V] * 3)
    assert "no salgas" in texto([R] * 24)
    assert "precaución" in texto([A] * 22 + [V] * 2)   # menos de 3 h no es ventana
    assert texto([V] * 23 + ["SIN_DATOS"]) is None
    assert avisos_service.redactar("Chimbote", dia + timedelta(days=1), _horas(dia, [V] * 24)) is None


def test_numero_peruano_sin_codigo():
    assert normalizar_numero("999 888 777") == "+51999888777"
    assert normalizar_numero("+51 999 888 777") == normalizar_numero("51999888777") == "+51999888777"


def _posicion(mmsi, lat, lon, **datos):
    return {"MessageType": "PositionReport", "MetaData": {"MMSI": mmsi, "ShipName": "DON LUCHO   "},
            "Message": {"PositionReport": {"Latitude": lat, "Longitude": lon, "Sog": 7.5, "Cog": 180.0, "TrueHeading": 511, **datos}}}


def test_ais_recibe_barcos_y_olvida_los_viejos(monkeypatch):
    import websockets
    recibido = {}

    async def servidor(ws):
        recibido.update(json.loads(await ws.recv()))
        await ws.send("esto no es json")
        await ws.send(json.dumps(_posicion(1, -9.1, -78.7)).encode())
        await ws.send(json.dumps(_posicion(2, -12.1, -77.2)))
        await ws.wait_closed()

    async def prueba():
        async with websockets.serve(servidor, "127.0.0.1", 0) as s:
            monkeypatch.setattr(ais_service, "URL", f"ws://127.0.0.1:{s.sockets[0].getsockname()[1]}")
            monkeypatch.setattr(ais_service, "_CLAVE", "prueba")
            tarea = asyncio.create_task(ais_service.bucle_ais())
            for _ in range(100):
                if len(ais_service._barcos) == 2:
                    break
                await asyncio.sleep(0.02)
            tarea.cancel()

    ais_service._barcos.clear()
    asyncio.run(prueba())
    assert recibido["APIKey"] == "prueba" and recibido["BoundingBoxes"]
    [barco] = ais_service.cercanos(CHIMBOTE, -78.59, 50)
    assert (barco["nombre"], barco["rumbo"], barco["velocidad"]) == ("DON LUCHO", 180.0, 7.5)
    assert ais_service.cobertura()["por_puerto"]["CALLAO"] == 1
    ais_service._barcos[1]["visto"] = time.time() - 3600
    assert ais_service.cercanos(CHIMBOTE, -78.59, 50) == []
