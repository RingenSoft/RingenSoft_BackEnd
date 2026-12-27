"""Permisos y SOS contra un PostgreSQL real. Se omiten si no hay DATABASE_URL."""
import os
import uuid

import pytest

if not os.getenv("DATABASE_URL"):
    pytest.skip("requiere DATABASE_URL", allow_module_level=True)

from fastapi.testclient import TestClient

import main
from api import routes_v2


@pytest.fixture(scope="module")
def api():
    async def sin_precarga():
        return None
    main.precargar_mapas = sin_precarga

    # Mar en calma y puntajes fijos: las pruebas no dependen de internet
    async def clima(lat, lon):
        return {"navegacion_segura": True, "alerta": {"nivel": "VERDE"},
                "mar": {"altura_olas_m": 1.0}, "viento": {"velocidad_kmh": 10.0}}
    async def puntajes(puntos, especie, lat, lon):
        return [{**p, "fish_score": 80 - p["distancia_km"] / 10, "clorofila": 1.0, "temperatura_c": 20.0} for p in puntos]
    async def sin_corrientes(puntos):
        return {}
    routes_v2.obtener_condiciones_mar = clima
    routes_v2.calcular_scores_zona = puntajes
    routes_v2.obtener_corrientes = sin_corrientes
    routes_v2.limiter.enabled = False
    with TestClient(main.app, base_url="http://test/api/v2") as c:
        yield c


@pytest.fixture(scope="module")
def usuarios(api):
    def crear():
        r = api.post("auth/registro", json={
            "username": uuid.uuid4().hex, "password": "clave-prueba", "nombre_completo": "Prueba"})
        assert r.status_code == 200, r.text
        return {"Authorization": f"Bearer {r.json()['access_token']}"}
    return crear(), crear()


def test_un_usuario_no_accede_a_rutas_ajenas(api, usuarios):
    ana, beto = usuarios
    barco = api.post("embarcaciones", headers=ana, json={"nombre": "B", "capacidad_bodega": 10}).json()["id_embarcacion"]
    assert api.post("ruta-optima", headers=ana, json={
        "id_puerto": "CHIMBOTE", "especie": "PERICO", "fecha": "2026-12-26", "id_embarcacion": barco,
    }).json()["status"] == "OK"
    ruta = api.get("historial", headers=ana).json()["rutas"][0]["id"]
    regreso = {"especie": "PERICO", "kilos": 2000, "id_ruta": ruta}

    assert api.get("historial", headers=beto).json()["total"] == 0
    assert api.get("estadisticas", headers=beto).json()["total"] == 0
    assert api.post("bitacora", headers=beto, json=regreso).status_code == 404
    assert api.post("bitacora", headers=beto, json={**regreso, "id_ruta": None, "id_embarcacion": barco}).status_code == 404

    # Registrar el regreso cierra la ruta, repetirlo lo corrige y borrarlo la deja pendiente otra vez
    assert api.post("bitacora", headers=ana, json={**regreso, "kilos": 1000, "notas": "n"}).status_code == 200
    entrada = api.post("bitacora", headers=ana, json=regreso)
    assert entrada.status_code == 200
    [guardada] = api.get("bitacora", headers=ana).json()["capturas"]
    assert (guardada["kilos"], guardada["notas"], guardada["id_ruta"]) == (2000, "n", ruta)
    assert api.get("historial", headers=ana).json()["rutas"][0]["captura_real"] == 2
    assert api.get("historial/pendientes", headers=ana).json()["total"] == 0
    api.delete(f"bitacora/{entrada.json()['id']}", headers=ana)
    assert api.get("historial/pendientes", headers=ana).json()["total"] == 1


RUTA = {"id_puerto": "CHIMBOTE", "fecha": "2026-12-26"}


@pytest.mark.parametrize("ruta", ["ruta-optima", "rutas-comparadas"])
def test_no_se_calcula_ruta_en_veda(api, ruta):
    r = api.post(ruta, json={**RUTA, "especie": "ANCHOVETA", "capacidad_bodega": 200}).json()
    assert r["status"] == "VEDA" and r["temporada"]["norma"] == "RM 00285-2026-PRODUCE"


def test_captura_estimada_sale_de_los_viajes_del_usuario(api, usuarios):
    beto = usuarios[1]
    pedir = lambda: api.post("rutas-comparadas", headers=beto, json={**RUTA, "especie": "JUREL"}).json()["rutas"][0]["captura"]
    assert (pedir()["origen"], pedir()["tm"]) == ("SIN_DATOS", None)
    for kilos in (1000, 2000, 3000):
        api.post("bitacora", headers=beto, json={"especie": "JUREL", "kilos": kilos})
    assert (pedir()["origen"], pedir()["tm"]) == ("TUS_VIAJES", 2)


def test_flota_reparte_zonas_sin_repetir_y_respeta_la_veda(api, usuarios):
    ana = usuarios[0]
    ids = [
        api.post("embarcaciones", headers=ana, json={"nombre": n, "capacidad_bodega": b}).json()["id_embarcacion"]
        for n, b in (("Chico", 10), ("Mediano", 20), ("Industrial", 200))
    ]
    r = api.post("flota/optimizar", headers=ana, json={**RUTA, "especie": "ANCHOVETA", "id_embarcaciones": ids}).json()
    por_nombre = {a["nombre"]: a for a in r["asignaciones"]}
    assert por_nombre["Industrial"]["resultado"] is None and por_nombre["Industrial"]["temporada"]["en_veda"]
    zonas = [
        (n["lat"], n["lon"]) for a in ("Chico", "Mediano")
        for n in por_nombre[a]["resultado"]["ruta"] if n["tipo"] == "ZONA_PESCA"
    ]
    assert len(zonas) == len(set(zonas)) == 10


def test_avisos_exigen_telefono(api, usuarios):
    beto = usuarios[1]
    assert api.patch("perfil", headers=beto, json={"avisos_whatsapp": True}).status_code == 422
    datos = {"avisos_whatsapp": True, "telefono": "999888777", "zona_habitual": "ILO"}
    assert api.patch("perfil", headers=beto, json=datos).status_code == 200
    assert api.get("perfil", headers=beto).json()["avisos_whatsapp"] is True


def test_aviso_se_envia_una_vez_al_dia(api, usuarios, monkeypatch):
    from services import avisos_service as av
    intentos, telefono = [], f"9{uuid.uuid4().int % 10**8:08d}"
    api.patch("perfil", headers=usuarios[1], json={"telefono": telefono})

    def enviar(destino, _):   # a este usuario le falla el primer envío
        if destino == telefono:
            intentos.append(destino)
        return destino != telefono or len(intentos) > 1

    async def aviso(_):
        return "Mañana buen mar"
    monkeypatch.setattr(av, "aviso_de_manana", aviso)
    monkeypatch.setattr(av, "enviar_alerta_whatsapp", enviar)
    for _ in range(3):
        api.portal.call(av.enviar_avisos_pendientes)
    assert len(intentos) == 2   # el que falló y el que llegó; después ya no se repite


def test_sos_informa_si_nadie_fue_notificado(api, usuarios):
    r = api.post("sos", headers=usuarios[0], json={"lat": -9, "lon": -79}).json()
    assert (r["whatsapp_enviado"], r["motivo"]) == (False, "SIN_CONTACTO")


def test_foto_con_contenido_falso_se_rechaza(api, usuarios):
    r = api.post("avistamientos/con-foto", headers=usuarios[0],
                 data={"especie": "BONITO", "zona": "z", "descripcion": "d"},
                 files={"foto": ("x.html", b"<script>1</script>", "image/jpeg")})
    assert r.status_code == 400


def test_onboarding_guarda_los_datos_que_envia_la_pantalla(api, usuarios):
    datos = {"zona_habitual": "ILO", "tipo_pescador": "ARTESANAL", "anos_experiencia": 12}
    assert api.post("onboarding/completar", headers=usuarios[0], json=datos).status_code == 200
    perfil = api.get("perfil", headers=usuarios[0]).json()
    assert {k: perfil[k] for k in datos} == datos
    assert api.get("onboarding/estado", headers=usuarios[0]).json()["onboarding_completo"]


def test_un_voto_por_usuario(api, usuarios):
    ana, beto = usuarios
    aviso = api.post("avistamientos", headers=ana, json={"especie": "BONITO", "zona": "z", "descripcion": "d"}).json()["id"]
    codigos = [api.patch(f"avistamientos/{aviso}/votar", headers=u).status_code for u in (ana, beto, beto)]
    assert codigos == [400, 200, 400]


def test_datos_invalidos_se_rechazan(api, usuarios):
    ana, _ = usuarios
    plan = {"nombre_viaje": "v", "puerto_id": "ILO", "especie": "BONITO", "fecha_salida": "2020-01-01"}
    assert api.post("planes", headers=ana, json=plan).status_code == 422
    assert api.patch("perfil", headers=ana, json={"contacto_emergencia": "abc"}).status_code == 422
    assert api.patch("perfil", headers=ana, json={"contacto_emergencia": "+51 911 222 333"}).status_code == 200
    assert api.post("bitacora", headers=ana, json={"especie": "BONITO", "kilos": -3}).status_code == 422
    assert api.post("bitacora", headers=ana, json={"especie": "BALLENA", "kilos": 3}).status_code == 400


def test_solo_el_dueno_borra_su_bitacora(api, usuarios):
    ana, beto = usuarios
    entrada = api.post("bitacora", headers=ana, json={"especie": "BONITO", "kilos": 5}).json()["id"]
    assert api.delete(f"bitacora/{entrada}", headers=beto).status_code == 404
    assert api.delete(f"bitacora/{entrada}", headers=ana).status_code == 200


def test_salud_consulta_la_base(api):
    r = api.get("http://test/salud")
    assert r.status_code == 200
    assert r.json() == {"base_de_datos": "ok"}


BARCO = {"nombre": "B", "capacidad_bodega": 10}


def test_borrar_un_barco_conserva_rutas_y_capturas(api, usuarios):
    ana, _ = usuarios
    barco = api.post("embarcaciones", headers=ana, json=BARCO).json()["id_embarcacion"]
    api.post("ruta-optima", headers=ana, json={**RUTA, "especie": "PERICO", "id_embarcacion": barco})
    ruta = api.get("historial", headers=ana).json()["rutas"][0]["id"]
    api.post("bitacora", headers=ana, json={"especie": "PERICO", "kilos": 700, "id_ruta": ruta})
    mant = {"id_embarcacion": barco, "fecha": "2026-12-26", "descripcion": "Aceite", "proxima_revision": ""}
    assert api.post("mantenimientos", headers=ana, json=mant).status_code == 200

    assert api.delete(f"embarcaciones/{barco}", headers=ana).status_code == 200
    assert barco not in [m["id_embarcacion"] for m in api.get("mantenimientos", headers=ana).json()]
    guardada = next(r for r in api.get("historial", headers=ana).json()["rutas"] if r["id"] == ruta)
    assert (guardada["captura_real"], guardada["id_embarcacion"]) == (0.7, None)
    assert any(c["id_ruta"] == ruta for c in api.get("bitacora", headers=ana).json()["capturas"])


def test_no_se_registran_datos_en_barcos_ajenos(api, usuarios):
    ana, beto = usuarios
    barco = api.post("embarcaciones", headers=ana, json=BARCO).json()["id_embarcacion"]
    mant = {"id_embarcacion": barco, "fecha": "2026-12-26", "descripcion": "x"}
    plan = {"nombre_viaje": "v", "puerto_id": "ILO", "especie": "BONITO", "fecha_salida": "2099-01-01", "id_embarcacion": barco}
    assert api.post("mantenimientos", headers=beto, json=mant).status_code == 404
    assert api.post("planes", headers=beto, json=plan).status_code == 404
    assert api.post("planes", headers=ana, json=plan).status_code == 200


@pytest.mark.parametrize("ruta,datos", [
    ("embarcaciones", {**BARCO, "nombre": "x" * 101}),
    ("embarcaciones", {**BARCO, "nombre": "  "}),
    ("embarcaciones", {**BARCO, "nombre": "a\u0000b"}),
    ("embarcaciones", {**BARCO, "velocidad_promedio": 45}),   # con más de 40 nudos no se podría calcular su ruta
    ("mensajes", {"texto": "   "}),
    ("mensajes", {"texto": "hola", "tipo": "x" * 30}),
    ("avistamientos", {"especie": "BONITO", "zona": "z" * 101, "descripcion": "d"}),
    ("bitacora", {"especie": "BONITO", "kilos": 3, "notas": "n" * 501}),
    ("bitacora", {"especie": "BONITO", "kilos": 3, "id_ruta": 10**12}),
    ("sos", {"lat": 200, "lon": 0}),
])
def test_datos_fuera_de_limite_dan_422(api, usuarios, ruta, datos):
    assert api.post(ruta, headers=usuarios[0], json=datos).status_code == 422


def test_las_dos_rutas_validan_la_embarcacion(api):
    for ruta in ("ruta-optima", "rutas-comparadas"):
        assert api.post(ruta, json={**RUTA, "especie": "PERICO", "velocidad_nudos": 900}).status_code == 422


def test_id_enorme_no_es_un_error_del_servidor(api):
    assert api.get("avistamientos/99999999999999/foto").status_code == 422


def test_la_foto_se_guarda_en_la_base_y_se_borra_con_el_avistamiento(api, usuarios):
    ana, beto = usuarios
    imagen = b"\x89PNG\r\n\x1a\n" + b"0" * 50
    a = api.post("avistamientos/con-foto", headers=ana, files={"foto": ("f.png", imagen, "image/png")},
                 data={"especie": "BONITO", "zona": "ILO", "descripcion": "d"}).json()
    foto = api.get("http://test" + a["foto_url"])
    assert (foto.content, foto.headers["content-type"]) == (imagen, "image/png")
    api.patch(f"avistamientos/{a['id']}/votar", headers=beto)
    assert api.delete(f"avistamientos/{a['id']}", headers=beto).status_code == 404
    assert api.delete(f"avistamientos/{a['id']}", headers=ana).status_code == 200
    assert api.get("http://test" + a["foto_url"]).status_code == 404


def test_chat_en_vivo_no_retiene_conexiones(api, usuarios):
    from database import engine
    ana, beto = usuarios
    with api.websocket_connect("/api/v2/ws/chat") as ws:
        assert ws.receive_json()["type"] == "history"
        assert engine.pool.checkedout() == 0
        m = api.post("mensajes", headers=ana, json={"texto": " hola "}).json()
        assert (ws.receive_json()["texto"], m["texto"]) == ("hola", "hola")
        assert api.delete(f"mensajes/{m['id']}", headers=beto).status_code == 404
        api.delete(f"mensajes/{m['id']}", headers=ana)
        assert ws.receive_json() == {"type": "borrado", "id": m["id"]}


def test_ranking_suma_por_usuario(api, usuarios):
    nombre = uuid.uuid4().hex
    alta = {"username": nombre, "password": "clave-prueba", "nombre_completo": nombre, "telefono": "+51 999 888 777"}
    r = api.post("auth/registro", json=alta).json()
    yo = {"Authorization": f"Bearer {r['access_token']}"}
    assert api.get("perfil", headers=yo).json()["telefono"] == "+51 999 888 777"
    for kilos in (400_000, 600_000):
        api.post("ruta-optima", headers=yo, json={**RUTA, "especie": "PERICO"})
        ruta = api.get("historial/pendientes", headers=yo).json()["rutas"][0]["id"]
        api.post("bitacora", headers=yo, json={"especie": "PERICO", "kilos": kilos, "id_ruta": ruta})
    api.post("ruta-optima", headers=yo, json={**RUTA, "especie": "JUREL"})
    est = api.get("estadisticas", headers=yo).json()
    assert (est["total"], est["capturas_reales"], est["captura_total_tm"]) == (3, 2, 1000)
    assert {e["especie"]: e["rutas"] for e in est["por_especie"]} == {"PERICO": 2, "JUREL": 1}
    fila = next(f for f in api.get("rankings").json()["ranking"] if f["nombre"] == nombre)
    assert (fila["total_capturas"], fila["total_rutas"], fila["mejor_captura"]) == (1000, 2, 600)
    assert api.post("auth/registro", json=alta).status_code == 400
    assert api.post("auth/login", json={"username": nombre + " ", "password": "clave-prueba"}).status_code == 200


def test_el_limite_de_peticiones_es_por_usuario_y_no_por_proxy(monkeypatch):
    from starlette.requests import Request
    peticion = Request({"type": "http", "headers": [(b"cf-connecting-ip", b"1.2.3.4")], "client": ("10.0.0.1", 1)})
    assert routes_v2._ip_cliente(peticion) == "10.0.0.1"   # fuera de Render la cabecera se puede falsificar
    monkeypatch.setenv("RENDER", "true")
    assert routes_v2._ip_cliente(peticion) == "1.2.3.4"


def test_conexion_cerrada_por_la_base_se_repone(api, monkeypatch):
    import database
    monkeypatch.setattr(database, "SEGUNDOS_SIN_COMPROBAR", 0)

    async def cortar():
        async with database.engine.connect() as c:
            await (await c.get_raw_connection()).driver_connection.close()
    api.portal.call(cortar)
    assert api.get("mensajes").status_code == 200


def test_solicitudes_de_contacto_solo_las_ve_el_admin(api, usuarios, monkeypatch):
    nombre = uuid.uuid4().hex
    datos = {"nombre": nombre, "telefono": "+51 999 888 777", "correo": "", "embarcaciones": 3, "acepta": True}
    assert api.post("contacto", json=datos).status_code == 200
    assert api.post("contacto", json={**datos, "sitio_web": "http://spam"}).status_code == 200   # robot: no se guarda
    for mal in ({"telefono": "abc"}, {"telefono": ""}, {"correo": "x"}, {"acepta": False}, {"nombre": " "}):
        assert api.post("contacto", json={**datos, **mal}).status_code == 422

    beto = usuarios[1]
    assert api.get("solicitudes").status_code == 403
    assert api.get("solicitudes", headers=beto).status_code == 403
    monkeypatch.setenv("ADMIN_USUARIOS", "otro, " + api.get("perfil", headers=beto).json()["username"])
    assert api.get("perfil", headers=beto).json()["rol"] == "ADMIN"
    assert api.get("solicitudes", headers=usuarios[0]).status_code == 403
    [s] = [x for x in api.get("solicitudes", headers=beto).json() if x["nombre"] == nombre]
    assert (s["estado"], s["correo"]) == ("NUEVA", None)
    assert api.patch(f"solicitudes/{s['id']}", headers=beto, json={"estado": "CONTACTADA"}).status_code == 200
    assert api.delete(f"solicitudes/{s['id']}", headers=beto).status_code == 200
    assert api.delete(f"solicitudes/{s['id']}", headers=beto).status_code == 404


def test_el_formulario_abre_una_demostracion_propia(api):
    datos = {"nombre": "Ana", "telefono": "999888777", "puerto": "ILO", "acepta": True}
    una, otra = (api.post("contacto", json=datos).json()["demo"] for _ in range(2))
    assert una["id_usuario"] != otra["id_usuario"] and una["zona_habitual"] == "ILO"
    yo = {"Authorization": f"Bearer {una['access_token']}"}
    barcos = api.get("embarcaciones", headers=yo).json()
    assert len(barcos) == 2
    r = api.post("ruta-optima", headers=yo, json={
        **RUTA, "especie": "PERICO", "capacidad_bodega": 12, "id_embarcacion": barcos[0]["id_embarcacion"]}).json()
    assert r["resultado"]["captura"]["origen"] == "TUS_VIAJES"

    # No escribe en la comunidad ni aparece en el ranking
    assert api.post("mensajes", headers=yo, json={"texto": "hola"}).status_code == 403
    aviso = {"especie": "BONITO", "zona": "ILO", "descripcion": "d"}
    assert api.post("avistamientos", headers=yo, json=aviso).status_code == 403
    assert api.post("avistamientos/con-foto", headers=yo, data=aviso).status_code == 403
    ruta = api.get("historial/pendientes", headers=yo).json()["rutas"][0]["id"]
    api.post("bitacora", headers=yo, json={"especie": "PERICO", "kilos": 900_000, "id_ruta": ruta})
    assert una["id_usuario"] not in [f["id_usuario"] for f in api.get("rankings").json()["ranking"]]
    assert api.get("solicitudes", headers=yo).status_code == 403
    assert api.post("contacto", json={**datos, "sitio_web": "x"}).json()["demo"] is None
